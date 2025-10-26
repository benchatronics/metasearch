# main/services.py
from __future__ import annotations
from django.db import transaction
from django.utils import timezone
from django.core.exceptions import FieldDoesNotExist

from .models import DepositRequest, Wallet
from .models import Wallet, WalletTxn, WithdrawalRequest
from .models import ensure_task_progress


# ---------- small utilities ----------

def _existing_fields(obj, names):
    """
    Return only real, concrete, non-M2M field names present on `obj`.
    Prevents update_fields errors if some timestamp columns don't exist.
    """
    concrete = {
        f.name for f in obj._meta.get_fields()
        if getattr(f, "concrete", False) and not getattr(f, "many_to_many", False)
    }
    return [n for n in names if n in concrete]


def _model_has_field(model, name: str) -> bool:
    try:
        model._meta.get_field(name)
        return True
    except FieldDoesNotExist:
        return False


def _choices_for(model, field_name: str) -> set[str]:
    try:
        field = model._meta.get_field(field_name)
        choices = getattr(field, "choices", None) or []
        return {c[0] for c in choices}
    except FieldDoesNotExist:
        return set()


def _best_refund_kind() -> str:
    """
    Pick the most semantically appropriate WalletTxn.kind for reversals,
    based on your model choices. Falls back safely if not present.
    Preference order:
        WITHDRAW_REVERSAL -> REVERSAL -> REFUND -> ADJUST
    """
    choices = _choices_for(WalletTxn, "kind")
    for cand in ("WITHDRAW_REVERSAL", "REVERSAL", "REFUND", "ADJUST"):
        if cand in choices:
            return cand
    # if kind has no choices enforced, use a sensible default
    return "REVERSAL"


def _create_txn(wallet: Wallet, *, amount_cents: int, kind: str, bucket: str, external_ref: str, memo: str | None, created_by=None):
    """
    Create a WalletTxn with optional memo/created_by if those fields exist.
    """
    data = dict(wallet=wallet, amount_cents=amount_cents, kind=kind, bucket=bucket, external_ref=external_ref)
    if memo and _model_has_field(WalletTxn, "memo"):
        data["memo"] = memo
    if created_by is not None and _model_has_field(WalletTxn, "created_by"):
        data["created_by"] = created_by
    return WalletTxn.objects.create(**data)


# ---------- deposits ----------

@transaction.atomic
def confirm_deposit(dep: DepositRequest) -> bool:
    """
    Idempotently confirm a deposit and credit the user's wallet.
    """
    dep = DepositRequest.objects.select_for_update().select_related("user").get(pk=dep.pk)

    if dep.status in ("confirmed", "failed"):
        return False
    if dep.status not in ("draft", "awaiting_payment", "awaiting_review"):
        return False

    wallet, _ = Wallet.objects.select_for_update().get_or_create(user=dep.user)

    wallet.balance_cents = (wallet.balance_cents or 0) + (dep.amount_cents or 0)
    wallet.save(update_fields=["balance_cents"])

    now = timezone.now()

    # Set timestamps if those fields exist on your model
    if hasattr(dep, "verified_at") and not getattr(dep, "verified_at", None):
        dep.verified_at = now
    if hasattr(dep, "confirmed_at"):
        dep.confirmed_at = now

    dep.status = "confirmed"
    dep.save(update_fields=_existing_fields(dep, ["status", "verified_at", "confirmed_at"]) or None)

    return True


# ---------- withdrawals ----------

def set_withdraw_status(wr: WithdrawalRequest, new_status: str, *, note: str = "") -> bool:
    """
    Idempotent status changer for withdrawals (field-safe).

    Effects:
      - CONFIRMED: post a WITHDRAW ledger txn once (external_ref="wd:{id}") with memo "Withdrawal #{id}",
                   settle pending (pending_cents -= min(pending, amount)),
                   set confirmed timestamps (if present),
                   mark cycle done (ensure_task_progress(...).mark_withdraw_done()).
      - FAILED:    refund any still-pending amount,
                   post a reversal txn once with kind best-matched (e.g. WITHDRAW_REVERSAL/REVERSAL/REFUND/ADJUST)
                   and memo "Reversal of withdrawal #{id}",
                   set failed timestamps (if present).

    Returns True if a change was applied, False if already in that state.
    Raises ValueError on illegal terminal transitions (confirmed<->failed).
    """
    target = (new_status or "").lower()

    with transaction.atomic():
        wr = WithdrawalRequest.objects.select_for_update().get(pk=wr.pk)
        wallet = Wallet.objects.select_for_update().get(user=wr.user)

        current = (wr.status or "").lower()
        if current == target:
            return False

        # Disallow crossing terminal states
        if current == "confirmed" and target == "failed":
            raise ValueError("Cannot mark a confirmed withdrawal as failed.")
        if current == "failed" and target == "confirmed":
            raise ValueError("Cannot confirm a withdrawal that is already failed.")

        amt = int(wr.amount_cents)
        pending_before = int(wallet.pending_cents or 0)
        now = timezone.now()

        if target == "confirmed":
            # 1) Ensure ledger debit exists (idempotent) with a clear memo
            ext_ref = f"wd:{wr.id}"
            if not WalletTxn.objects.filter(wallet=wallet, external_ref=ext_ref).exists():
                debit_memo = f"Withdrawal #{wr.id}"
                _create_txn(
                    wallet,
                    amount_cents=-amt,
                    kind="WITHDRAW",
                    bucket="CASH",
                    external_ref=ext_ref,
                    memo=debit_memo,
                    created_by=None,  # you can pass a user if you want (e.g., admin actor)
                )

            # 2) Settle pending up to the amount (never below zero)
            settle = min(pending_before, amt) if pending_before > 0 else 0
            if settle:
                wallet.pending_cents = pending_before - settle
                wallet.save(update_fields=["pending_cents"])

            # 3) Mark cycle complete at real payout time
            try:
                prog = ensure_task_progress(wr.user)
                prog.mark_withdraw_done()
            except Exception:
                pass

            # 4) Status + timestamps (only if fields exist)
            wr.status = "confirmed"
            if hasattr(wr, "confirmed_at") and not getattr(wr, "confirmed_at", None):
                wr.confirmed_at = now
            if hasattr(wr, "processed_at") and not getattr(wr, "processed_at", None):
                wr.processed_at = now
            if hasattr(wr, "note") and note:
                wr.note = (wr.note or "") + f"\n[system] {note}"

            wr.save(update_fields=_existing_fields(wr, ["status", "note", "processed_at", "confirmed_at"]) or None)
            return True

        if target == "failed":
            # 1) Refund any still-pending amount
            refund = min(pending_before, amt) if pending_before > 0 else 0
            did_refund = False
            if refund:
                wallet.pending_cents = pending_before - refund
                wallet.balance_cents = (wallet.balance_cents or 0) + refund
                wallet.save(update_fields=["pending_cents", "balance_cents"])
                did_refund = True

            # 2) Record visible reversal line once (with semantic kind + memo)
            ext_ref = f"wd-refund:{wr.id}"
            if did_refund and not WalletTxn.objects.filter(wallet=wallet, external_ref=ext_ref).exists():
                reversal_kind = _best_refund_kind()
                reversal_memo = f"Reversal of withdrawal #{wr.id}"
                _create_txn(
                    wallet,
                    amount_cents=refund,
                    kind=reversal_kind,
                    bucket="CASH",
                    external_ref=ext_ref,
                    memo=reversal_memo,
                    created_by=None,
                )

            # 3) Status + timestamps (only if fields exist)
            wr.status = "failed"
            if hasattr(wr, "failed_at") and not getattr(wr, "failed_at", None):
                wr.failed_at = now
            if hasattr(wr, "processed_at") and not getattr(wr, "processed_at", None):
                wr.processed_at = now
            if hasattr(wr, "note") and note:
                wr.note = (wr.note or "") + f"\n[system] {note}"

            wr.save(update_fields=_existing_fields(wr, ["status", "note", "processed_at", "failed_at"]) or None)
            return True

        # Non-terminal transitions (e.g., -> pending) — no wallet side-effects
        wr.status = target
        if hasattr(wr, "note") and note:
            wr.note = (wr.note or "") + f"\n[system] {note}"
            wr.save(update_fields=_existing_fields(wr, ["status", "note"]) or None)
        else:
            wr.save(update_fields=_existing_fields(wr, ["status"]) or None)
        return True
