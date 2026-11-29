from django.contrib import admin

from operations.models import ApiToken, AuditEvent


@admin.register(AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):
    """The audit trail is append-only; the admin must not be a way around that."""

    list_display = ("created_at", "action", "actor_label", "workspace", "target_label")
    list_filter = ("action", "workspace")
    list_select_related = ("workspace", "actor")
    search_fields = ("actor_label", "target_label", "request_id")
    date_hierarchy = "created_at"
    readonly_fields = tuple(field.name for field in AuditEvent._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ApiToken)
class ApiTokenAdmin(admin.ModelAdmin):
    list_display = ("name", "workspace", "owner", "prefix", "scope", "last_used_at", "revoked_at")
    list_filter = ("scope", "workspace")
    list_select_related = ("workspace", "owner")
    search_fields = ("name", "prefix", "owner__username")
    raw_id_fields = ("workspace", "owner")
    # The hash is a credential verifier: never editable, never a form field to
    # paste a chosen value into.
    readonly_fields = ("prefix", "token_hash", "last_used_at", "created_at")

    def has_add_permission(self, request):
        # Tokens must be issued through ApiToken.issue so the plaintext is
        # generated, shown once, and never stored.
        return False
