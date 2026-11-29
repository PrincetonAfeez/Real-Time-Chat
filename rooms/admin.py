from django.contrib import admin

from rooms.models import Room, RoomMembership


class RoomMembershipInline(admin.TabularInline):
    model = RoomMembership
    extra = 0
    raw_id_fields = ("user",)
    fields = ("user", "role", "muted_until", "pinned", "notify_all_messages")


@admin.register(Room)
class RoomAdmin(admin.ModelAdmin):
    list_display = ("name", "workspace", "room_type", "state", "last_commit_seq", "state_seq")
    list_filter = ("room_type", "state", "workspace")
    list_select_related = ("workspace",)
    search_fields = ("name", "topic", "workspace__name", "slug")
    raw_id_fields = ("workspace", "created_by")
    prepopulated_fields = {"slug": ("name",)}
    inlines = [RoomMembershipInline]
    # Sequence counters are owned by messages.services; editing them by hand
    # hands out duplicate commit_seq values on the next send.
    readonly_fields = ("state_seq", "last_commit_seq", "created_at", "updated_at")


@admin.register(RoomMembership)
class RoomMembershipAdmin(admin.ModelAdmin):
    list_display = ("room", "user", "role", "pinned", "muted_until", "created_at")
    list_filter = ("role", "pinned")
    list_select_related = ("room", "user")
    search_fields = ("room__name", "user__username", "user__email")
    raw_id_fields = ("room", "user")
    readonly_fields = ("created_at", "updated_at")
