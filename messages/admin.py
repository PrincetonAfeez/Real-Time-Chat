"""Admin views.

Message rows are part of an ordered, sequence-numbered log. Editing one by hand
would desynchronise every delivery cursor pointing at it, so the admin is
read-only for the derived fields and never allows creating rows out of band -
moderation goes through `messages.services`.
"""

from django.contrib import admin

from messages.models import DeliveryCursor, LastRead, Message, MessageEdit, MessageReaction


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ("room", "commit_seq", "sender", "status", "created_at")
    list_filter = ("status", "workspace")
    list_select_related = ("room", "sender", "workspace")
    search_fields = ("body", "sender__username", "room__name")
    raw_id_fields = ("workspace", "room", "sender")
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    readonly_fields = (
        "workspace",
        "room",
        "sender",
        "client_message_id",
        "commit_seq",
        "room_state_seq",
        "created_at",
        "updated_at",
        "edited_at",
    )

    def has_add_permission(self, request):
        return False


@admin.register(MessageEdit)
class MessageEditAdmin(ReadOnlyAdmin):
    list_display = ("message", "actor", "created_at")
    list_select_related = ("message", "actor")
    raw_id_fields = ("message", "actor")
    search_fields = ("message__id", "actor__username")
    date_hierarchy = "created_at"


@admin.register(MessageReaction)
class MessageReactionAdmin(ReadOnlyAdmin):
    list_display = ("message", "user", "emoji", "created_at")
    list_select_related = ("message", "user")
    list_filter = ("emoji",)
    raw_id_fields = ("message", "user")


@admin.register(DeliveryCursor)
class DeliveryCursorAdmin(ReadOnlyAdmin):
    list_display = (
        "room",
        "user",
        "session_key",
        "last_delivered_seq",
        "last_acked_seq",
        "last_state_seq",
        "updated_at",
    )
    list_select_related = ("room", "user")
    raw_id_fields = ("room", "user")
    search_fields = ("user__username", "room__name", "session_key")


@admin.register(LastRead)
class LastReadAdmin(ReadOnlyAdmin):
    list_display = ("room", "user", "last_read_seq", "updated_at")
    list_select_related = ("room", "user")
    raw_id_fields = ("room", "user")
    search_fields = ("user__username", "room__name")
