# main/admin.py
from __future__ import annotations

import csv
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from django import forms
from django.apps import apps
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin import SimpleListFilter
from django.contrib.admin.sites import NotRegistered, AlreadyRegistered
from django.contrib.auth.admin import UserAdmin
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.http import HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

# ---- Models from your project ----
from .models import (
    CustomUser,
    FortuneCardRule, FortuneCardGrant,
    Wallet, WalletTxn,
    Country, Hotel, Favorite,
    PayoutAddress, WithdrawalRequest, WithdrawalStatus,
    DepositAddress, DepositRequest,
    InfoPage, Announcement,
    tasksettngs as TaskSettings,  # singleton
    InvitationLink,
    UserTaskTemplate,            # used for explicit registration below
    ForcedTaskDirective,         # direct import (no circular issues reported)
)

# Late-bound models (avoid import-order surprises where helpful)
APP_LABEL = "main"
UserTask = apps.get_model(APP_LABEL, "UserTask")
UserTaskProgress = apps.get_model(APP_LABEL, "UserTaskProgress")

# Site branding
admin.site.site_header = "Orbitpedia Administration"
admin.site.site_title = "Orbitpedia Admin"
admin.site.index_title = "Welcome to Orbitpedia Administration"

# ======================
# Small money helpers
# ======================
def _eur_to_cents(value: Decimal | None) -> int:
    if value is None:
        return 0
    return int((value * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

def _cents_to_eur(cents: int | None) -> Decimal:
    cents = cents or 0
    return (Decimal(cents) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

# ======================
# Invitation Links
# ======================
@admin.register(InvitationLink)
class InvitationLinkAdmin(admin.ModelAdmin):
    list_display = ("code", "owner", "is_active", "expires_at", "claimed", "used_by", "used_at", "created_at")
    list_filter = ("is_active", "claimed", "expires_at", "created_at")
    search_fields = ("code", "owner__email", "label")
    actions = ["activate_links", "suspend_links"]

    @admin.action(description="Activate selected invitations")
    def activate_links(self, request, queryset):
        queryset.update(is_active=True)

    @admin.action(description="Suspend selected invitations")
    def suspend_links(self, request, queryset):
        queryset.update(is_active=False)

    def save_model(self, request, obj, form, change):
        if not obj.code:
            obj.code = InvitationLink.generate_code()
        obj.code = (obj.code or "").upper()
        super().save_model(request, obj, form, change)

# ======================
# Fortune Cards
# ======================
@admin.register(FortuneCardRule)
class FortuneCardRuleAdmin(admin.ModelAdmin):
    list_display = ("kind", "cycle_number", "order_index", "reward_amount_cents", "golden_template", "active", "created_at")
    list_filter = ("kind", "active")
    search_fields = ("cycle_number", "order_index")

@admin.register(FortuneCardGrant)
class FortuneCardGrantAdmin(admin.ModelAdmin):
    list_display = ("user", "kind", "cycle_number", "order_index", "status", "amount_cents", "user_task", "created_at")
    list_filter = ("status", "kind")
    search_fields = ("user__phone",)

# ===========================
# ForcedTaskDirective Admin
# ===========================
@admin.register(ForcedTaskDirective)
class ForcedTaskDirectiveAdmin(admin.ModelAdmin):
    list_display = (
        "user", "applies_on_cycle", "target_order", "template", "status",
        "expires_at", "reason", "batch_id", "created_by", "created_at"
    )
    list_filter = ("status", "applies_on_cycle", "expires_at", "created_at")
    search_fields = ("user__phone", "user__nickname",
        "reason", "batch_id", "template__hotel_name", "template__slug", "template__task_id"
    )
    autocomplete_fields = ("user", "template", "created_by")
    ordering = ("applies_on_cycle", "target_order", "-created_at")
    list_per_page = 50
    readonly_fields = ("created_at", "updated_at", "consumed_at", "canceled_at", "expired_at", "skipped_at")

    actions = ["mark_pending", "cancel_selected", "expire_selected_now"]

    # Only allow admin-task templates in the form
    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        try:
            form.base_fields["template"].queryset = UserTaskTemplate.objects.filter(is_admin_task=True)
        except Exception:
            pass
        return form

    # Extra safety for non-autocomplete FK widgets
    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "template":
            kwargs["queryset"] = UserTaskTemplate.objects.filter(is_admin_task=True)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.action(description="Mark selected as PENDING (re-enable)")
    def mark_pending(self, request, queryset):
        now = timezone.now()
        updated = queryset.update(status="PENDING", updated_at=now)
        self.message_user(request, f"Re-enabled {updated} directive(s).", level=messages.SUCCESS)

    @admin.action(description="Cancel selected directives")
    def cancel_selected(self, request, queryset):
        now = timezone.now()
        updated = queryset.exclude(status="CANCELED").update(status="CANCELED", canceled_at=now, updated_at=now)
        self.message_user(request, f"Canceled {updated} directive(s).", level=messages.SUCCESS)

    @admin.action(description="Expire selected directives (now)")
    def expire_selected_now(self, request, queryset):
        now = timezone.now()
        updated = queryset.exclude(status="EXPIRED").update(status="EXPIRED", expired_at=now, updated_at=now)
        self.message_user(request, f"Expired {updated} directive(s).", level=messages.SUCCESS)

# ======================
# UserTask Admin
# ======================
@admin.register(UserTask)
class UserTaskAdmin(admin.ModelAdmin):
    list_display = (
        "id", "user", "template",
        "task_kind", "cycle_number", "order_shown",
        "status", "price_used", "commission_used",
        "created_at",
    )
    list_filter = ("status", "task_kind", "cycle_number", "created_at")
    search_fields = ("user__phone", "user__nickname",
        "template__hotel_name", "template__slug", "template__task_id",
    )
    autocomplete_fields = ("user", "template")
    readonly_fields = ("created_at", "started_at", "submitted_at", "decided_at")
    ordering = ("-created_at",)
    list_per_page = 50

    fieldsets = (
        ("Links", {"fields": ("user", "template")}),
        ("Cycle & Order", {"fields": ("cycle_number", "order_shown", "task_kind", "status")}),
        ("Economics (snapshotted)", {"fields": ("price_used", "commission_used")}),
        ("Proof", {"fields": ("proof_text", "proof_link")}),
        ("Timestamps", {
            "fields": ("created_at", "started_at", "submitted_at", "decided_at"),
            "classes": ("collapse",),
        }),
    )

    actions = ["approve_admin_submitted", "reject_selected", "cancel_selected"]

    @admin.action(description="Approve SUBMITTED admin tasks (wallet debit+credit, update dashboard)")
    def approve_admin_submitted(self, request, queryset):
        ok = skipped = failed = 0
        qs = queryset.filter(status=UserTask.Status.SUBMITTED, task_kind=UserTask.Kind.ADMIN)
        for ut in qs.select_related("user"):
            try:
                ut.approve_admin(approved_by=request.user)
                ok += 1
            except ValidationError as e:
                failed += 1
                self.message_user(request, f"Task #{ut.pk}: {e}", level=messages.ERROR)
            except Exception as e:
                failed += 1
                self.message_user(request, f"Task #{ut.pk}: {e}", level=messages.ERROR)
        skipped = queryset.count() - ok - failed
        if ok:
            self.message_user(request, f"Approved {ok} admin task(s).", level=messages.SUCCESS)
        if skipped:
            self.message_user(request, f"Skipped {skipped} non-eligible task(s).", level=messages.INFO)
        if failed:
            self.message_user(request, f"Failed {failed} task(s). Check errors above.", level=messages.ERROR)

    # Guard manual ADMIN SUBMITTED -> APPROVED: route through model logic
    def save_model(self, request, obj, form, change):
        if change:
            try:
                old = UserTask.objects.only("status", "task_kind").get(pk=obj.pk)
            except UserTask.DoesNotExist:
                old = None
            if (
                old
                and old.task_kind == UserTask.Kind.ADMIN
                and old.status == UserTask.Status.SUBMITTED
                and obj.status == UserTask.Status.APPROVED
            ):
                obj.status = old.status
                obj.save(update_fields=["status"])
                try:
                    obj.approve_admin(approved_by=getattr(request, "user", None))
                    self.message_user(request, f"Task #{obj.pk} approved via model flow.", level=messages.SUCCESS)
                except Exception as e:
                    self.message_user(request, f"Approve failed: {e}", level=messages.ERROR)
                return
        super().save_model(request, obj, form, change)

    @admin.action(description="Reject selected tasks (set REJECTED)")
    def reject_selected(self, request, queryset):
        now = timezone.now()
        updated = 0
        for ut in queryset:
            if ut.status in (UserTask.Status.SUBMITTED, UserTask.Status.IN_PROGRESS, UserTask.Status.PENDING):
                ut.status = UserTask.Status.REJECTED
                ut.submitted_at = ut.submitted_at or now
                ut.decided_at = now
                ut.save(update_fields=["status", "submitted_at", "decided_at", "updated_at"])
                updated += 1
        if updated:
            self.message_user(request, f"Rejected {updated} task(s).", level=messages.SUCCESS)
        else:
            self.message_user(request, "No tasks were eligible to reject.", level=messages.INFO)

    @admin.action(description="Cancel selected tasks (set CANCELED)")
    def cancel_selected(self, request, queryset):
        now = timezone.now()
        updated = 0
        for ut in queryset:
            if ut.status not in (UserTask.Status.APPROVED, UserTask.Status.CANCELED):
                ut.status = UserTask.Status.CANCELED
                ut.decided_at = now
                ut.save(update_fields=["status", "decided_at", "updated_at"])
                updated += 1
        if updated:
            self.message_user(request, f"Canceled {updated} task(s).", level=messages.SUCCESS)
        else:
            self.message_user(request, "No tasks were eligible to cancel.", level=messages.INFO)

# ======================
# Task Settings (singleton)
# ======================
class TaskSettingsAdmin(admin.ModelAdmin):
    """Show core fields and optionally cycles_between_withdrawals if it exists."""
    readonly_fields = ("created_at", "updated_at")

    def has_add_permission(self, request):
        return not TaskSettings.objects.exists()

    def changelist_view(self, request, extra_context=None):
        obj = TaskSettings.load()
        url = reverse(f"admin:{TaskSettings._meta.app_label}_{TaskSettings._meta.model_name}_change", args=[obj.pk])
        return HttpResponseRedirect(url)

    def get_fieldsets(self, request, obj=None):
        base = [
            ("Task cycle", {"fields": ("task_limit_per_cycle", "block_on_reaching_limit", "block_message")}),
            ("Per-task amounts", {"fields": ("task_price", "task_commission")}),
            ("Trial bonus behavior", {"fields": ("clear_trial_bonus_at_limit",)}),
            ("Timestamps", {"fields": ("created_at", "updated_at"), "classes": ("collapse",)}),
        ]
        # Add cycles_between_withdrawals if your model has it
        try:
            TaskSettings._meta.get_field("cycles_between_withdrawals")
            base[0]["fields"] = base[0]["fields"] + ("cycles_between_withdrawals",)
        except Exception:
            pass
        return tuple(base)

admin.site.register(TaskSettings, TaskSettingsAdmin)

# ======================
# UserTaskTemplate admin (single definition + safe (un)register)
# ======================
class UserTaskTemplateAdmin(admin.ModelAdmin):
    list_display = (
        "hotel_name", "city", "country",
        "status", "is_admin_task",
        "task_date", "task_price", "task_commission",
        "task_label", "task_score",
        "task_id", "cover_thumb",
    )
    list_filter = ("status", "is_admin_task", "task_label", "country", "city", "task_date")
    search_fields = ("hotel_name", "slug", "task_id", "country", "city")
    readonly_fields = ("task_id", "created_at", "updated_at")
    prepopulated_fields = {"slug": ("hotel_name",)}
    ordering = ("-updated_at", "-created_at")
    list_per_page = 50

    fieldsets = (
        ("Basic Info", {"fields": ("hotel_name", "slug", "status", "is_admin_task")}),
        ("Location", {"fields": ("country", "city")}),
        ("Media", {"fields": ("cover_image_url", "cover_image")}),
        ("Money", {"fields": ("task_price", "task_commission")}),
        ("Labels & Scores", {"fields": ("task_label", "task_score", "task_date")}),
        ("Audit", {
            "fields": ("created_by", "task_id", "created_at", "updated_at"),
            "classes": ("collapse",),
        }),
    )

    def cover_thumb(self, obj):
        url = obj.cover_image_url or (obj.cover_image.url if obj.cover_image else "")
        if not url:
            return "-"
        return format_html('<img src="{}" style="height:40px;border-radius:6px;" />', url)
    cover_thumb.short_description = "Cover"

    def save_model(self, request, obj, form, change):
        if not obj.pk and not obj.created_by_id and request.user.is_authenticated:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    actions = ["mark_active", "mark_paused", "mark_archived"]

    @admin.action(description="Mark selected as ACTIVE")
    def mark_active(self, request, queryset):
        queryset.update(status="ACTIVE")

    @admin.action(description="Mark selected as PAUSED")
    def mark_paused(self, request, queryset):
        queryset.update(status="PAUSED")

    @admin.action(description="Mark selected as ARCHIVED")
    def mark_archived(self, request, queryset):
        queryset.update(status="ARCHIVED")

    # When the autocomplete endpoint is used by ForcedTaskDirective.template,
    # restrict results to admin-task templates only.
    def get_search_results(self, request, queryset, search_term):
        app_label = (request.GET.get("app_label") or "").lower()
        model_name = (request.GET.get("model_name") or "").lower()
        field_name = (request.GET.get("field_name") or "").lower()
        if app_label == "main" and model_name == "forcedtaskdirective" and field_name == "template":
            queryset = queryset.filter(is_admin_task=True)
        return super().get_search_results(request, queryset, search_term)

# Replace any previous registration safely
try:
    admin.site.unregister(UserTaskTemplate)
except NotRegistered:
    pass
admin.site.register(UserTaskTemplate, UserTaskTemplateAdmin)

# ======================
# UserTaskProgress admin
# ======================
@admin.register(UserTaskProgress)
class UserTaskProgressAdmin(admin.ModelAdmin):
    list_display = ("user", "cycles_completed", "current_task_index", "limit_snapshot", "is_blocked", "updated_at")
    list_filter = ("is_blocked",)
    search_fields = ("user__phone", "user__nickname")
    autocomplete_fields = ("user",)
    readonly_fields = ("created_at", "updated_at", "last_reset_at")
    ordering = ("-updated_at",)
    list_per_page = 50

    actions = ["start_new_cycle_action"]

    @admin.action(description="Start new cycle (unblock & refresh snapshots)")
    def start_new_cycle_action(self, request, queryset):
        ok = failed = 0
        for prog in queryset.select_related("user"):
            try:
                prog.unblock()
                ok += 1
            except Exception:
                failed += 1
        if ok:
            self.message_user(request, f"Started new cycle for {ok} user(s).", level=messages.SUCCESS)
        if failed:
            self.message_user(request, f"Failed on {failed} user(s). Check logs.", level=messages.ERROR)

# ======================
# CustomUser admin
# ======================
class CustomUserChangeForm(forms.ModelForm):
    clear_tx_pin = forms.BooleanField(
        label=_("Clear withdrawal PIN"),
        required=False,
        help_text=_("Tick to remove any existing withdrawal PIN so the user must set a new one.")
    )
    new_tx_pin = forms.CharField(
        label=_("Set new withdrawal PIN"),
        required=False,
        widget=forms.PasswordInput(attrs={
            "autocomplete": "new-password",
            "inputmode": "numeric",
            "pattern": r"\d{6}",
            "placeholder": "••••••",
        }),
        help_text=_("Optional. Enter exactly 6 digits to set/reset the PIN.")
    )

    class Meta:
        model = CustomUser
        fields = (
            "phone", "nickname", "avatar", "avatar_url",
            "is_active", "is_staff", "is_superuser", "groups", "user_permissions",
        )

    def clean_new_tx_pin(self) -> Optional[str]:
        pin = (self.cleaned_data.get("new_tx_pin") or "").strip()
        if pin and (not pin.isdigit() or len(pin) != 6):
            raise forms.ValidationError(_("PIN must be exactly 6 digits."))
        return pin or None

    def save(self, commit: bool = True):
        user = super().save(commit=False)

        if self.cleaned_data.get("clear_tx_pin"):
            if hasattr(user, "clear_tx_pin") and callable(user.clear_tx_pin):
                user.clear_tx_pin()
            else:
                user.tx_pin_hash = ""

        pin = self.cleaned_data.get("new_tx_pin")
        if pin:
            if hasattr(user, "set_tx_pin") and callable(user.set_tx_pin):
                user.set_tx_pin(pin)
            else:
                from django.contrib.auth.hashers import make_password
                user.tx_pin_hash = make_password(pin)

        if commit:
            user.save()
            self.save_m2m()
        return user

@admin.register(CustomUser)
class CustomUserAdmin(UserAdmin):
    add_form = forms.ModelForm
    form = CustomUserChangeForm
    model = CustomUser

    @admin.display(description="Avatar")
    def avatar_preview(self, obj):
        url = getattr(obj, "display_avatar", None)
        if not url:
            return "—"
        return format_html(
            '<img src="{}" style="width:32px;height:32px;border-radius:50%;object-fit:cover;display:block;" alt="avatar" />',
            url,
        )

    list_display = (
        "id", "avatar_preview", "phone", "nickname",
        "signup_ip", "signup_country", "last_login_ip", "last_login_country",
        "invitation_code",
        "is_active", "is_staff", "date_joined",
    )
    list_display_links = ("id", "phone")
    list_filter = ("is_active", "is_staff", "is_superuser", "groups")
    search_fields = (
        "phone", "nickname",
        "invitation_code",
        "signup_ip", "signup_country", "last_login_ip", "last_login_country",
    )
    ordering = ("-date_joined",)

    fieldsets = (
        (None, {"fields": ("phone", "password")}),
        ("Profile", {"fields": ("nickname", "avatar", "avatar_url", "avatar_preview")}),
        ("Permissions", {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")}),
        ("Important dates", {"fields": ("last_login", "date_joined")}),
        ("Extras", {"fields": ("invitation_code", "signup_ip", "signup_country", "last_login_ip", "last_login_country")}),
        (_("Withdrawal security"), {"fields": ("clear_tx_pin", "new_tx_pin")}),
    )

    add_fieldsets = (
        (None, {
            "classes": ("wide",),
            "fields": ("phone", "is_active", "is_staff", "is_superuser", "groups", "password"),
        }),
    )

    readonly_fields = (
        "date_joined", "last_login",
        "signup_ip", "signup_country", "last_login_ip", "last_login_country",
        "avatar_preview",
    )

    def save_model(self, request, obj, form, change):
        if not change:
            raw = form.cleaned_data.get("password")
            if raw:
                obj.set_password(raw)
        super().save_model(request, obj, form, change)

    @admin.action(description="Impersonate selected user")
    def impersonate_selected(self, request, queryset):
        if queryset.count() != 1:
            messages.error(request, "Select exactly ONE user.")
            return
        user = queryset.first()
        return HttpResponseRedirect(reverse("impersonate", args=[user.pk]))

    actions = ["impersonate_selected"]

# ======================
# Country / Hotel / Favorite
# ======================
@admin.register(Country)
class CountryAdmin(admin.ModelAdmin):
    list_display = ("name", "iso", "flag")
    search_fields = ("name", "iso")
    ordering = ("name",)

class HotelAdminForm(forms.ModelForm):
    class Meta:
        model = Hotel
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "slug" in self.fields:
            self.fields["slug"].disabled = True
            self.fields["slug"].required = False

@admin.register(Hotel)
class HotelAdmin(admin.ModelAdmin):
    form = HotelAdminForm
    list_display = (
        "name", "country", "city", "score", "label",
        "is_recommended", "popularity", "is_published",
        "created_at", "favorites_count",
    )
    list_filter = ("label", "is_recommended", "is_published", "country")
    search_fields = ("name", "city", "description_short", "slug")
    readonly_fields = ("created_at", "favorites_count")
    ordering = ("-created_at",)
    autocomplete_fields = ("country",)
    prepopulated_fields = {"slug": ("name",)}

    def save_model(self, request, obj, form, change):
        from .models import unique_slugify
        if not change:
            obj.slug = unique_slugify(obj, obj.name)
        elif "name" in form.changed_data:
            obj.slug = unique_slugify(obj, obj.name)
        super().save_model(request, obj, form, change)

@admin.register(Favorite)
class FavoriteAdmin(admin.ModelAdmin):
    list_display = ("user", "hotel", "created_at")
    search_fields = ("user__phone", "hotel__name")
    list_filter = ("created_at",)
    autocomplete_fields = ("user", "hotel")

# ======================
# Wallet & Ledger
# ======================
class HasTrialBonusFilter(SimpleListFilter):
    title = "Has trial bonus?"
    parameter_name = "has_bonus"
    def lookups(self, request, model_admin):
        return (("yes", "Yes"), ("no", "No"))
    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(trial_bonus_at__isnull=False)
        if self.value() == "no":
            return queryset.filter(trial_bonus_at__isnull=True)
        return queryset

@admin.action(description="Grant €300 trial bonus to selected (only if not already granted)")
def grant_trial_bonus(modeladmin, request, queryset):
    bonus_eur = int(getattr(settings, "TRIAL_BONUS_EUR", 300))
    if not getattr(settings, "TRIAL_BONUS_ENABLED", True) or bonus_eur <= 0:
        messages.error(request, "Trial bonus is disabled in settings.")
        return
    bonus_cents = bonus_eur * 100
    qs = queryset.filter(trial_bonus_at__isnull=True)
    granted = 0
    for w in qs.select_for_update():
        with transaction.atomic():
            updated = Wallet.objects.filter(pk=w.pk, trial_bonus_at__isnull=True).update(
                bonus_cents=F("bonus_cents") + bonus_cents,
                trial_bonus_at=timezone.now(),
            )
            if not updated:
                continue
            granted += 1
            try:
                WalletTxn.objects.create(
                    wallet=w,
                    amount_cents=bonus_cents,
                    kind="BONUS",
                    bucket="BONUS",
                    memo="Admin: signup trial bonus",
                    created_by=getattr(request, "user", None),
                )
            except Exception:
                pass
    if granted:
        messages.success(request, f"Granted €{bonus_eur} trial bonus to {granted} wallet(s).")
    else:
        messages.info(request, "No wallets updated (maybe all selected already have the bonus).")

@admin.action(description="Export selected wallets to CSV")
def export_wallets_csv(modeladmin, request, queryset):
    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = 'attachment; filename="wallets.csv"'
    writer = csv.writer(resp)
    writer.writerow([
        "user_id", "email", "phone",
        "cash_eur", "bonus_eur", "total_eur", "pending_eur",
        "trial_bonus_at",
    ])
    for w in queryset.select_related("user"):
        u = w.user
        writer.writerow([
            getattr(u, "id", ""),
            getattr(u, "username", ""),
            getattr(u, "email", ""),
            getattr(u, "phone", ""),
            f"{(w.balance_cents or 0)/100:.2f}",
            f"{(w.bonus_cents or 0)/100:.2f}",
            f"{((w.balance_cents or 0) + (w.bonus_cents or 0))/100:.2f}",
            f"{(w.pending_cents or 0)/100:.2f}",
            w.trial_bonus_at.isoformat() if w.trial_bonus_at else "",
        ])
    return resp

@admin.register(Wallet)
class WalletAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "cash_eur_col",
        "bonus_eur_col",
        "total_eur_col",
        "pending_eur_col",
        "trial_bonus_at",
    )
    list_display_links = ("user",)
    list_filter = (HasTrialBonusFilter,)
    search_fields = ("user__phone", "user__id")
    autocomplete_fields = ("user",)
    ordering = ("-balance_cents",)
    list_select_related = ("user",)
    readonly_fields = ("trial_bonus_at",)
    actions = [grant_trial_bonus, export_wallets_csv]
    empty_value_display = "—"

    @admin.display(description="Cash (€)", ordering="balance_cents")
    def cash_eur_col(self, obj):
        return f"€{(obj.balance_cents or 0)/100:,.2f}"

    @admin.display(description="Bonus (€)", ordering="bonus_cents")
    def bonus_eur_col(self, obj):
        return f"€{(getattr(obj, 'bonus_cents', 0) or 0)/100:,.2f}"

    @admin.display(description="Total (€)")
    def total_eur_col(self, obj):
        cents = (obj.balance_cents or 0) + (getattr(obj, "bonus_cents", 0) or 0)
        return f"€{cents/100:,.2f}"

    @admin.display(description="Pending (€)", ordering="pending_cents")
    def pending_eur_col(self, obj):
        return f"€{(obj.pending_cents or 0)/100:,.2f}"

# ======================
# Withdrawals (all transitions go through services)
# ======================
from .services import set_withdraw_status, confirm_deposit  # confirm_deposit reused below

@admin.action(description="Mark selected withdrawals as CONFIRMED (settle + ledger + cycle)")
def mark_withdrawals_confirm(modeladmin, request, queryset):
    ok = skipped = err = 0
    for wd in queryset.select_related("user"):
        try:
            if wd.status == WithdrawalStatus.CONFIRMED:
                skipped += 1
                continue
            with transaction.atomic():
                set_withdraw_status(wd, "confirmed", note="Admin confirm")
            ok += 1
        except Exception as e:
            err += 1
            modeladmin.message_user(request, f"#{wd.id}: {e}", level=messages.ERROR)
    if ok:
        modeladmin.message_user(request, f"{ok} withdrawal(s) confirmed.", level=messages.SUCCESS)
    if skipped:
        modeladmin.message_user(request, f"{skipped} already confirmed.", level=messages.INFO)
    if err:
        modeladmin.message_user(request, f"{err} failed to confirm.", level=messages.WARNING)

@admin.action(description="Mark selected withdrawals as FAILED (refund wallet)")
def mark_withdrawals_fail(modeladmin, request, queryset):
    ok = skipped = err = 0
    for wd in queryset.select_related("user"):
        try:
            if wd.status == WithdrawalStatus.FAILED:
                skipped += 1
                continue
            with transaction.atomic():
                set_withdraw_status(wd, "failed", note="Admin fail/refund")
            ok += 1
        except Exception as e:
            err += 1
            modeladmin.message_user(request, f"#{wd.id}: {e}", level=messages.ERROR)
    if ok:
        modeladmin.message_user(request, f"{ok} withdrawal(s) failed and refunded.", level=messages.SUCCESS)
    if skipped:
        modeladmin.message_user(request, f"{skipped} already failed.", level=messages.INFO)
    if err:
        modeladmin.message_user(request, f"{err} could not be failed.", level=messages.WARNING)

@admin.register(WithdrawalRequest)
class WithdrawalRequestAdmin(admin.ModelAdmin):
    list_display = (
        "id", "user", "amount_display", "currency",
        "status_badge", "address", "created_at",
        "processed_at_display", "txid_short",
    )
    list_filter = ("status", "currency", "created_at")
    search_fields = ("id", "user__phone", "address__address")
    actions = [mark_withdrawals_confirm, mark_withdrawals_fail]
    readonly_fields = ("created_at", "processed_at_display")
    list_per_page = 50

    # Route manual status flips through the service (keeps wallet & cycle correct)
    def save_model(self, request, obj, form, change):
        if change:
            old = type(obj).objects.only("status").get(pk=obj.pk)
            old_status = (old.status or "").lower()
            new_status = (obj.status or "").lower()
            if old_status != new_status:
                obj.status = old_status
                obj.save(update_fields=["status"])
                try:
                    set_withdraw_status(old, new_status, note=f"Admin form: {request.user}")
                    self.message_user(request, f"Withdrawal #{obj.pk} set to {new_status}.", level=messages.SUCCESS)
                except Exception as e:
                    self.message_user(request, f"Error: {e}", level=messages.ERROR)
                return
        super().save_model(request, obj, form, change)

    # --- Display helpers ---
    def amount_display(self, obj):
        try:
            return f"{obj.amount:.2f}"
        except Exception:
            return f"{(obj.amount_cents or 0)/100:.2f}"
    amount_display.short_description = "Amount"
    amount_display.admin_order_field = "amount_cents"

    def status_badge(self, obj):
        colors = {"pending": "#f59e0b", "confirmed": "#10b981", "failed": "#ef4444"}
        label = getattr(obj, "get_status_display", lambda: str(obj.status).title())()
        c = colors.get(obj.status, "#6b7280")
        return format_html(
            '<span style="padding:2px 8px;border-radius:9999px;background:{}20;color:{};font-weight:600;">{}</span>',
            c, c, label
        )
    status_badge.short_description = "Status"

    def txid_short(self, obj):
        txid = getattr(obj, "txid", "") or ""
        return (txid[:10] + "…") if txid else ""
    txid_short.short_description = "Tx"

    def processed_at_display(self, obj):
        # prefer confirmed_at; fall back to processed_at; else blank
        return getattr(obj, "confirmed_at", None) or getattr(obj, "processed_at", None) or ""
    processed_at_display.short_description = "Processed at"

# ======================
# Deposit Addresses / Requests
# ======================
@admin.register(PayoutAddress)
class PayoutAddressAdmin(admin.ModelAdmin):
    list_display = ("user", "address_type", "address", "is_verified", "created_at")
    list_filter = ("address_type", "is_verified")
    search_fields = ("user__phone", "address")
    autocomplete_fields = ("user",)

@admin.register(DepositAddress)
class DepositAddressAdmin(admin.ModelAdmin):
    list_display = ("network", "address", "active", "updated_at")
    list_filter = ("network", "active")
    search_fields = ("address",)

@admin.action(description="Confirm & credit selected deposits")
def admin_confirm_deposits(modeladmin, request, queryset):
    ok = failed = 0
    for dep in queryset.select_related("user"):
        try:
            with transaction.atomic():
                # Safe, idempotent
                if confirm_deposit(dep):
                    ok += 1
        except Exception:
            failed += 1
    if ok:
        messages.success(request, f"Confirmed & credited {ok} deposit(s).")
    if failed:
        messages.error(request, f"Failed {failed} deposit(s). Check logs.")

@admin.register(DepositRequest)
class DepositRequestAdmin(admin.ModelAdmin):
    list_display = ("user", "reference", "amount_cents", "currency", "network", "status", "created_at")
    list_filter = ("status", "currency", "network")
    search_fields = ("reference", "user__phone")
    autocomplete_fields = ("user",)
    actions = [admin_confirm_deposits]

# ======================
# Info / Announcement
# ======================
@admin.register(InfoPage)
class InfoPageAdmin(admin.ModelAdmin):
    list_display = ("key", "title", "is_published", "updated_at")
    list_filter = ("is_published", "key")
    search_fields = ("title", "body")

@admin.register(Announcement)
class AnnouncementAdmin(admin.ModelAdmin):
    list_display = ("title", "pinned", "is_published", "starts_at", "ends_at", "created_at")
    list_filter = ("pinned", "is_published")
    search_fields = ("title", "body")
