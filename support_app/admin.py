from django.contrib import admin
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.urls import reverse
from django.http import HttpResponse
from django.db.models import Count, Q, BooleanField, Case, When, IntegerField
from django.db.models.functions import Length
import csv, json

from .models import Agent, Tag, ChatSession, Message, Attachment, Event


# =======================
# Inlines (for Session)
# =======================

class AttachmentInline(admin.TabularInline):
    model = Attachment
    extra = 0
    fields = ("created_at", "name", "mime", "size_kb", "preview")
    readonly_fields = ("created_at", "name", "mime", "size_kb", "preview")

    @admin.display(description="Size")
    def size_kb(self, obj):
        try:
            return f"{int((obj.size or 0)/1024)} KB"
        except Exception:
            return "-"

    @admin.display(description="Preview")
    def preview(self, obj):
        url = getattr(obj, "url", "") or ""
        if (obj.mime or "").startswith("image/") and url:
            return format_html(
                '<a href="{}" target="_blank"><img src="{}" style="max-height:60px" /></a>',
                url, url
            )
        if url:
            return format_html('<a href="{}" target="_blank">Download</a>', url)
        return "-"


class MessageInline(admin.TabularInline):
    model = Message
    extra = 0
    fields = ("created_at", "sender_type", "author", "short_body", "visibility", "client_nonce")
    readonly_fields = ("created_at", "sender_type", "author", "short_body", "visibility", "client_nonce")
    show_change_link = True

    @admin.display(description="Body")
    def short_body(self, obj):
        txt = (obj.body or "")[:140]
        return txt + ("…" if obj.body and len(obj.body) > 140 else "")


class EventInline(admin.TabularInline):
    model = Event
    extra = 0
    fields = ("created_at", "kind", "pretty_payload")
    readonly_fields = ("created_at", "kind", "pretty_payload")

    @admin.display(description="Payload")
    def pretty_payload(self, obj):
        try:
            return mark_safe(
                "<pre style='white-space:pre-wrap'>{}</pre>".format(
                    json.dumps(obj.payload, indent=2, ensure_ascii=False)
                )
            )
        except Exception:
            return str(obj.payload)


# =======================
# ModelAdmins
# =======================

@admin.register(ChatSession)
class ChatSessionAdmin(admin.ModelAdmin):
    date_hierarchy = "created_at"
    list_display = (
        "id", "status", "channel",
        "visitor_id", "user_ref",
        "agent_display",
        "message_count", "attachment_count",
        "created_at", "updated_at",
    )
    list_filter = ("status", "channel", "priority", "created_at", "updated_at", "agent")
    search_fields = ("id", "visitor_id", "user_ref", "agent__user__username", "agent__user__email")
    readonly_fields = (
        "id", "created_at", "updated_at",
        "visitor_id", "user_ref", "user",
        "message_count", "attachment_count",
    )
    inlines = (MessageInline, EventInline)
    filter_horizontal = ("tags",)
    raw_id_fields = ("user", "agent")
    list_select_related = ("agent", "user")
    list_per_page = 50
    ordering = ("-created_at",)

    actions = ("mark_closed", "mark_resolved", "export_sessions_csv")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        # rely on related_name="messages"/"attachments" on the models.
        return (
            qs.select_related("agent", "user")
              .prefetch_related("tags")
              .annotate(
                  _msg_count=Count("messages"),
                  _att_count=Count("attachments"),
              )
        )

    @admin.display(description="Messages")
    def message_count(self, obj):
        return getattr(obj, "_msg_count", obj.messages.count())

    @admin.display(description="Attachments")
    def attachment_count(self, obj):
        return getattr(obj, "_att_count", obj.attachments.count())

    @admin.display(description="Agent")
    def agent_display(self, obj):
        if obj.agent:
            return obj.agent.display_nickname or f"Agent #{obj.agent_id}"
        return "-"

    @admin.action(description="Mark selected sessions as CLOSED")
    def mark_closed(self, request, queryset):
        updated = queryset.update(status="closed")
        self.message_user(request, f"Marked {updated} session(s) as CLOSED.")

    @admin.action(description="Mark selected sessions as RESOLVED")
    def mark_resolved(self, request, queryset):
        updated = queryset.update(status="resolved")
        self.message_user(request, f"Marked {updated} session(s) as RESOLVED.")

    @admin.action(description="Export selected sessions to CSV")
    def export_sessions_csv(self, request, queryset):
        # UTF-8 BOM for Excel; newline='' to avoid blank lines on Windows
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="chat_sessions.csv"'
        resp.write("\ufeff")  # BOM
        w = csv.writer(resp, lineterminator="\n")
        w.writerow(["id","status","channel","visitor_id","user_ref","agent_id","created_at","updated_at"])
        for s in queryset:
            w.writerow([
                s.id, s.status, s.channel, s.visitor_id, s.user_ref,
                getattr(s.agent, "id", None), s.created_at, s.updated_at
            ])
        return resp


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    date_hierarchy = "created_at"
    list_display = ("id", "session_link", "sender_type", "author", "short_body", "visibility", "has_attachments", "created_at")
    list_filter  = ("sender_type", "visibility", "created_at")
    search_fields = ("id", "author", "body", "session__visitor_id", "session__user_ref")
    readonly_fields = ("id", "created_at")
    fields = ("session", "sender_type", "author", "body", "visibility", "client_nonce", "created_at")
    inlines = (AttachmentInline,)
    list_select_related = ("session",)
    raw_id_fields = ("session",)
    list_per_page = 50
    ordering = ("-created_at",)
    actions = ("export_messages_csv", "delete_user_messages")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        # Annotate attachment count to avoid per-row EXISTS queries.
        return qs.select_related("session").annotate(_att_count=Count("attachments"))

    @admin.display(description="Session")
    def session_link(self, obj):
        # future-proof admin URL name
        url = reverse(f"admin:{obj.session._meta.app_label}_{obj.session._meta.model_name}_change", args=[obj.session_id])
        return format_html('<a href="{}">#{} (open)</a>', url, obj.session_id)

    @admin.display(description="Body")
    def short_body(self, obj):
        txt = (obj.body or "")[:120]
        return txt + ("…" if obj.body and len(obj.body) > 120 else "")

    @admin.display(boolean=True, description="Has att.")
    def has_attachments(self, obj):
        return (getattr(obj, "_att_count", 0) or 0) > 0

    @admin.action(description="Export selected messages to CSV")
    def export_messages_csv(self, request, queryset):
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="messages.csv"'
        resp.write("\ufeff")
        w = csv.writer(resp, lineterminator="\n")
        w.writerow(["id","session_id","sender_type","author","visibility","client_nonce","body","created_at"])
        for m in queryset:
            # keep it single-line without nuking non-ASCII
            body = (m.body or "").replace("\r", " ").replace("\n", " ").strip()
            w.writerow([m.id, m.session_id, m.sender_type, m.author, m.visibility, m.client_nonce or "", body, m.created_at])
        return resp

    @admin.action(description="Delete selected (user messages only)")
    def delete_user_messages(self, request, queryset):
        qs = queryset.filter(sender_type="user")
        count = qs.count()
        qs.delete()
        self.message_user(request, f"Deleted {count} user-authored message(s).")


@admin.register(Attachment)
class AttachmentAdmin(admin.ModelAdmin):
    date_hierarchy = "created_at"
    list_display = ("id", "message_link", "name", "mime", "size_kb", "preview", "created_at")
    list_filter  = ("mime", "created_at")
    search_fields = ("id", "name", "mime", "message__author", "message__body")
    readonly_fields = ("created_at", "preview")
    fields = ("session", "message", "file", "name", "mime", "size", "created_at", "preview")
    list_select_related = ("message", "session")
    raw_id_fields = ("session", "message")
    list_per_page = 50
    ordering = ("-created_at",)

    @admin.display(description="Message")
    def message_link(self, obj):
        # Use model_name to avoid hard-coding
        url = reverse(f"admin:{obj.message._meta.app_label}_{obj.message._meta.model_name}_change", args=[obj.message_id])
        return format_html('<a href="{}">msg #{}</a>', url, obj.message_id)

    @admin.display(description="Size")
    def size_kb(self, obj):
        try:
            return f"{int((obj.size or 0)/1024)} KB"
        except Exception:
            return "-"

    @admin.display(description="Preview")
    def preview(self, obj):
        url = getattr(obj, "url", "") or ""
        if (obj.mime or "").startswith("image/") and url:
            return format_html('<a href="{}" target="_blank"><img src="{}" style="max-height:50px" /></a>', url, url)
        if url:
            return format_html('<a href="{}" target="_blank">Download</a>', url)
        return "-"


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    date_hierarchy = "created_at"
    list_display = ("id", "session_link", "kind", "created_at")
    list_filter  = ("kind", "created_at")
    search_fields = ("id", "session__visitor_id", "session__user_ref", "kind")
    readonly_fields = ("session", "kind", "pretty_payload", "created_at", "payload")  # payload read-only
    fields = ("session", "kind", "payload", "pretty_payload", "created_at")
    list_select_related = ("session",)
    raw_id_fields = ("session",)
    list_per_page = 50
    ordering = ("-created_at",)

    @admin.display(description="Session")
    def session_link(self, obj):
        url = reverse(f"admin:{obj.session._meta.app_label}_{obj.session._meta.model_name}_change", args=[obj.session_id])
        return format_html('<a href="{}">#{} (open)</a>', url, obj.session_id)

    @admin.display(description="Payload")
    def pretty_payload(self, obj):
        try:
            return mark_safe(
                "<pre style='white-space:pre-wrap'>{}</pre>".format(
                    json.dumps(obj.payload, indent=2, ensure_ascii=False)
                )
            )
        except Exception:
            return str(obj.payload)


@admin.register(Agent)
class AgentAdmin(admin.ModelAdmin):
    list_display  = ("id", "user_display", "display_nickname", "status", "max_concurrent")
    list_filter   = ("status",)
    search_fields = ("id", "user__username", "user__email")
    raw_id_fields = ("user",)
    list_per_page = 50
    ordering = ("id",)

    @admin.display(description="User")
    def user_display(self, obj):
        u = obj.user
        if not u:
            return "-"
        return f"{getattr(u,'username','')} / {getattr(u,'email','')}"


@admin.register(Tag)
class TagAdmin(admin.ModelAdmin):
    list_display  = ("id", "name")
    search_fields = ("name",)
    ordering = ("name",)
    list_per_page = 50
