# views_public.py
from __future__ import annotations

import json
from django.http import JsonResponse, HttpResponseBadRequest
from django.views.decorators.http import require_http_methods
from django.views.decorators.csrf import csrf_exempt
from django.utils.timezone import now
from django.db import models
from .models import Agent
from .models import ChatSession, Message, Event
from . import bot
from .notifications import notify_waiting_agent
from django.core.files.uploadedfile import UploadedFile
from .models import Attachment
from django.views.decorators.http import require_POST
from django.db import IntegrityError, transaction
from django.db.utils import IntegrityError

def _payload_session(s: ChatSession) -> dict:
    return {
        "id": s.id,
        "status": s.status,
        "agent": s.agent.display_nickname if s.agent else None,
        "topic": s.topic,
        "priority": s.priority,
    }


#delete single messages for users not admin
# --- add below this line (new public delete endpoint) ---
@csrf_exempt
@require_http_methods(["POST"])
def delete_message(request):
    """
    Allow end-users to delete ONLY their own messages.
    Requires JSON: { "session": <id>, "message_id": <id>, "visitor_id": <string> }
      - Must match the session.visitor_id
      - Message must have sender_type='user'
    """
    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return HttpResponseBadRequest("invalid JSON")

    session_id = data.get("session")
    message_id = data.get("message_id")
    visitor_id = (data.get("visitor_id") or "").strip()

    if not session_id or not message_id or not visitor_id:
        return HttpResponseBadRequest("missing fields")

    try:
        sess = ChatSession.objects.get(id=session_id)
    except ChatSession.DoesNotExist:
        return HttpResponseBadRequest("invalid session")

    # AuthZ: only the browser (visitor_id) that owns this session can delete
    if sess.visitor_id != visitor_id:
        return HttpResponseBadRequest("unauthorized")

    try:
        # Only delete user-authored messages in this session
        msg = Message.objects.get(id=message_id, session=sess, sender_type="user")
    except Message.DoesNotExist:
        return HttpResponseBadRequest("cannot delete this message")

    # Deleting the message will cascade attachments via FK
    msg.delete()

    # Optional: timeline/audit (use a distinct payload key so you can filter later)
    Event.objects.create(session=sess, kind="resolved", payload={"user_deleted_message_id": message_id})

    return JsonResponse({"ok": True})
# --- end add ---


@csrf_exempt
@require_http_methods(["POST"])
def start(request):
    """
    Start (or resume) a chat session.

    Reuse priority:
      1) Authenticated request.user's active session
      2) Active session with the same user_ref (string you pass from the widget)
      3) Active session with the same visitor_id (browser-local id)

    Active statuses: open / waiting_agent / agent_joined
    """
    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return HttpResponseBadRequest("invalid JSON")

    # Safely coerce all inputs to strings (user_ref may be numeric from templates)
    def _s(val) -> str:
        if val is None:
            return ""
        try:
            return str(val).strip()
        except Exception:
            return ""

    visitor_id = _s(data.get("visitor_id"))
    topic      = _s(data.get("topic"))
    user_ref   = _s(data.get("user_ref"))

    if not visitor_id:
        return HttpResponseBadRequest("missing visitor_id")

    active_statuses = ("open", "waiting_agent", "agent_joined")

    # 1) If authenticated, prefer a session bound to this user
    sess = None
    if request.user.is_authenticated:
        sess = (
            ChatSession.objects
            .filter(user=request.user, status__in=active_statuses)
            .order_by("-updated_at")
            .first()
        )

    # 2) Else, reuse by user_ref (if provided)
    if not sess and user_ref:
        sess = (
            ChatSession.objects
            .filter(status__in=active_statuses)
            .filter(models.Q(metadata__user_ref=user_ref))
            .order_by("-updated_at")
            .first()
        )

    # 3) Else, reuse by visitor_id (legacy, browser-local)
    if not sess:
        sess = (
            ChatSession.objects
            .filter(visitor_id=visitor_id, status__in=active_statuses)
            .order_by("-updated_at")
            .first()
        )

    # Create a new session if none found
    if not sess:
        sess = ChatSession.objects.create(visitor_id=visitor_id, topic=topic)

        changed = False
        if request.user.is_authenticated and not sess.user_id:
            sess.user = request.user
            changed = True

        if user_ref:
            md = dict(sess.metadata or {})
            md["user_ref"] = user_ref
            sess.metadata = md
            changed = True

        if changed:
            sess.save(update_fields=["user", "metadata", "updated_at"])

        if bot.BOT_ENABLED:
            Message.objects.create(
                session=sess,
                sender_type="bot",
                author=bot.BOT_NAME,
                body=bot.initial_greeting(),
            )
    else:
        # If we reused a session, ensure user/user_ref are attached if missing/outdated
        changed = False

        if request.user.is_authenticated and not sess.user_id:
            sess.user = request.user
            changed = True

        current_ref = (sess.metadata or {}).get("user_ref")
        if user_ref and current_ref != user_ref:
            md = dict(sess.metadata or {})
            md["user_ref"] = user_ref
            sess.metadata = md
            changed = True

        if changed:
            sess.save(update_fields=["user", "metadata", "updated_at"])

    return JsonResponse({"session": _payload_session(sess)})


from django.views.decorators.http import require_http_methods


@csrf_exempt
@require_POST
def upload(request):
    """
    Public upload: multipart/form-data with fields:
      - session (id)                     [required]
      - client_nonce (string, optional)  [idempotency]
      - author (string, optional)        [defaults to "Guest"]
      - body (string, optional)          [optional caption]
      - file (binary)                    [one or many]
    Creates (or reuses by nonce) a *public* user message and attaches file(s).
    """
    session_id   = request.POST.get("session")
    client_nonce = (request.POST.get("client_nonce") or "").strip()[:64]
    author       = (request.POST.get("author") or "Guest").strip()[:80]
    body         = (request.POST.get("body") or "").strip()

    # Support multiple files via getlist; still works if only one was posted
    files = request.FILES.getlist("file")

    if not session_id or not files:
        return HttpResponseBadRequest("missing session or file")

    try:
        sess = ChatSession.objects.get(id=session_id)
    except ChatSession.DoesNotExist:
        return HttpResponseBadRequest("invalid session")

    # Simple per-file max size (25 MB)
    MAX_BYTES = 25 * 1024 * 1024
    for f in files:
        if getattr(f, "size", 0) and f.size > MAX_BYTES:
            return HttpResponseBadRequest("file too large")

    with transaction.atomic():
        # Create or reuse a *public* message keyed by client_nonce
        if client_nonce:
            try:
                msg = Message.objects.create(
                    session=sess,
                    sender_type="user",
                    author=author,
                    body=body,
                    visibility="public",
                    client_nonce=client_nonce,
                )
            except IntegrityError:
                # Same (session, client_nonce) already exists — reuse it
                msg = Message.objects.filter(session=sess, client_nonce=client_nonce).first()
                if msg is None:
                    return HttpResponseBadRequest("could not upsert")
        else:
            msg = Message.objects.create(
                session=sess,
                sender_type="user",
                author=author,
                body=body,
                visibility="public",
            )

        # Attach all files
        created_payload = []
        for f in files:
            uf: UploadedFile = f  # type: ignore
            att = Attachment.objects.create(
                session=sess,
                message=msg,
                file=uf,
                name=getattr(uf, "name", "") or "",
                mime=getattr(uf, "content_type", "") or "",
                size=int(getattr(uf, "size", 0) or 0),
            )
            created_payload.append({
                "name": att.name,
                "mime": att.mime,
                "size": att.size,
                "url": att.url,
            })

    # Optionally include the *full* message attachment set (covers retry cases)
    try:
        all_payload = [{
            "name": a.name,
            "mime": a.mime,
            "size": a.size,
            "url": a.url,
        } for a in msg.attachments.all()]
    except Exception:
        all_payload = created_payload  # fallback to just created ones

    return JsonResponse({
        "ok": True,
        "message": {
            "id": msg.id,
            "sender_type": msg.sender_type,
            "author": msg.author,
            "body": msg.body,
            "created_at": msg.created_at.isoformat(),
            "client_nonce": client_nonce or None,
            "attachments": all_payload,
        }
    })


@require_http_methods(["GET"])
def messages(request):
    session_id = request.GET.get("session")

    # after_id (safe int)
    try:
        after_id = int(request.GET.get("after_id") or 0)
    except (TypeError, ValueError):
        after_id = 0

    # optional limit (cap to avoid huge payloads)
    try:
        limit = int(request.GET.get("limit") or 200)
    except (TypeError, ValueError):
        limit = 200
    limit = max(1, min(limit, 500))  # 1..500

    if not session_id:
        return HttpResponseBadRequest("missing session")

    try:
        sess = ChatSession.objects.select_related("agent__user").get(id=session_id)
    except ChatSession.DoesNotExist:
        return HttpResponseBadRequest("invalid session")

    # Public API: only public messages; strictly after the cursor; oldest-first
    qs = (
        sess.messages
        .filter(visibility="public", id__gt=after_id)
        .order_by("id")
        .prefetch_related("attachments")  # <-- fetch related attachments efficiently
    )[:limit]

    data = []
    for m in qs:
        # Build attachments payload (safe against missing .url property)
        atts = []
        for a in m.attachments.all():
            url = getattr(a, "url", None)
            if not url:
                try:
                    url = a.file.url
                except Exception:
                    url = ""
            atts.append({
                "name": getattr(a, "name", "") or "",
                "mime": getattr(a, "mime", "") or "",
                "size": int(getattr(a, "size", 0) or 0),
                "url": url,
            })

        data.append({
            "id": m.id,
            "sender_type": m.sender_type,
            "author": m.author,
            "body": m.body,
            "created_at": m.created_at.isoformat(),
            "client_nonce": getattr(m, "client_nonce", None),
            "attachments": atts,  # <-- included
        })

    # Agent profile + presence for UI
    agent_profile = None
    agent_nickname = None
    agent_joined = (sess.status == "agent_joined")

    agent_status = None  # normalized: "online" | "away" | "offline" | None
    if sess.agent:
        au = getattr(sess.agent, "user", None)
        avatar = getattr(au, "display_avatar", None) if au is not None else None
        agent_profile = {
            "id": sess.agent.id,
            "nickname": sess.agent.display_nickname,
            "email": sess.agent.email,
            "avatar": avatar,
        }
        agent_nickname = sess.agent.display_nickname
        raw_status = getattr(sess.agent, "status", None)
        if isinstance(raw_status, str):
            rs = raw_status.lower().strip()
            agent_status = rs if rs in {"online", "away", "offline"} else None

    # Team-wide presence
    online_count  = Agent.objects.filter(status="online").count()
    away_count    = Agent.objects.filter(status="away").count()
    offline_count = Agent.objects.filter(status="offline").count()

    support_presence = {
        "online_count": online_count,
        "away_count": away_count,
        "offline_count": offline_count,
        "any_online": online_count > 0,
        "any_away": away_count > 0,
    }

    # Effective presence
    if agent_status:
        effective_presence = agent_status
    else:
        effective_presence = "online" if online_count > 0 else ("away" if away_count > 0 else "offline")

    payload = {
        "messages": data,
        "status": sess.status,
        "agent": agent_nickname,
        "agent_joined": agent_joined,
        "agent_profile": agent_profile,
        # Presence helpers for the public widget:
        "support_presence": support_presence,      # team signal
        "agent_status": agent_status,              # specific agent if joined
        "effective_presence": effective_presence,  # single normalized value (server-preferred)
        "can_request_human": sess.status not in ("waiting_agent", "agent_joined", "resolved", "closed"),
    }

    resp = JsonResponse(payload)
    resp["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp["Pragma"] = "no-cache"
    return resp


@csrf_exempt
@require_http_methods(["POST"])
def send(request):
    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return HttpResponseBadRequest("invalid JSON")

    session_id   = data.get("session")
    author       = (str(data.get("author") or "Guest")).strip()[:80]
    body         = (str(data.get("body") or "")).strip()
    client_nonce = (str(data.get("client_nonce") or "")).strip()[:64]  # NEW

    if not session_id or not body:
        return HttpResponseBadRequest("missing fields")

    try:
        sess = ChatSession.objects.get(id=session_id)
    except ChatSession.DoesNotExist:
        return HttpResponseBadRequest("invalid session")

    # Dedupe: if this nonce already stored for this session, do not create a second row
    if client_nonce:
        exists = Message.objects.filter(session=sess, client_nonce=client_nonce).exists()
        if exists:
            return JsonResponse({"ok": True, "dedup": True})

    # Create the user's message (default to public visibility)
    msg = Message.objects.create(
        session=sess,
        sender_type="user",
        author=author,
        body=body,
        visibility="public",
        client_nonce=client_nonce or None,  # NEW
    )

    # If a human is requested or joined, suppress bot
    if sess.status in ("waiting_agent", "agent_joined"):
        return JsonResponse({"ok": True, "id": msg.id})

    if bot.BOT_ENABLED:
        reply, solved = bot.answer(body, context={"topic": sess.topic})
        Message.objects.create(session=sess, sender_type="bot", author=bot.BOT_NAME, body=reply, visibility="public")
        if not solved:
            Message.objects.create(
                session=sess,
                sender_type="bot",
                author=bot.BOT_NAME,
                body='If you’d like to talk to a human, click “Talk to a human”.',
                visibility="public",
            )

    return JsonResponse({"ok": True, "id": msg.id})


@csrf_exempt
@require_http_methods(["POST"])
def agent_request(request):
    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return HttpResponseBadRequest("invalid JSON")

    session_id = data.get("session")
    if not session_id:
        return HttpResponseBadRequest("missing session")

    try:
        sess = ChatSession.objects.get(id=session_id)
    except ChatSession.DoesNotExist:
        return HttpResponseBadRequest("invalid session")

    if sess.status != "agent_joined":
        sess.status = "waiting_agent"
        sess.save(update_fields=["status", "updated_at"])

        Event.objects.create(session=sess, kind="agent_requested", payload={})

        last = sess.messages.order_by("-id").first()
        preview = (last.body[:180] + "…") if last and last.body else ""
        notify_waiting_agent(sess, preview_msg=preview)

    return JsonResponse({"status": sess.status})


@csrf_exempt
@require_http_methods(["POST"])
def end(request):
    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return HttpResponseBadRequest("invalid JSON")

    session_id = data.get("session")
    if not session_id:
        return HttpResponseBadRequest("missing session")

    try:
        sess = ChatSession.objects.get(id=session_id)
    except ChatSession.DoesNotExist:
        return HttpResponseBadRequest("invalid session")

    sess.status = "closed"
    sess.save(update_fields=["status", "updated_at"])

    Message.objects.create(
        session=sess,
        sender_type="system",
        author="System",
        body="User ended the chat.",
    )
    return JsonResponse({"ok": True})


@csrf_exempt
@require_http_methods(["POST"])
def heartbeat(request):
    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return HttpResponseBadRequest("invalid JSON")

    session_id = data.get("session")
    if not session_id:
        return HttpResponseBadRequest("missing session")

    try:
        sess = ChatSession.objects.get(id=session_id)
    except ChatSession.DoesNotExist:
        return HttpResponseBadRequest("invalid session")

    sess.last_user_heartbeat = now()
    sess.save(update_fields=["last_user_heartbeat", "updated_at"])
    return JsonResponse({"ok": True})
