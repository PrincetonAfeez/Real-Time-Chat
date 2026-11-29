from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import path

from messages import views as message_views
from operations import api as api_views
from operations import auth_views as ops_auth
from operations.auth_views import ThrottledLoginView
from operations.views import healthz, legal_page, livez, readyz, security_txt
from rooms import views as room_views
from workspaces import views as workspace_views

urlpatterns = [
    path("", room_views.home, name="home"),
    path("admin/", admin.site.urls),
    path("accounts/login/", ThrottledLoginView.as_view(), name="login"),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path(
        "accounts/password_change/",
        auth_views.PasswordChangeView.as_view(success_url="/accounts/password_change/done/"),
        name="password_change",
    ),
    path(
        "accounts/password_change/done/",
        auth_views.PasswordChangeDoneView.as_view(),
        name="password_change_done",
    ),
    # --- multi-factor authentication -----------------------------------------
    path("accounts/2fa/", ops_auth.mfa_setup, name="mfa_setup"),
    path("accounts/2fa/confirm/", ops_auth.mfa_confirm, name="mfa_confirm"),
    path("accounts/2fa/disable/", ops_auth.mfa_disable, name="mfa_disable"),
    path(
        "accounts/2fa/recovery/",
        ops_auth.mfa_regenerate_recovery,
        name="mfa_regenerate_recovery",
    ),
    path("accounts/2fa/challenge/", ops_auth.mfa_challenge, name="mfa_challenge"),
    # --- rooms ---------------------------------------------------------------
    path("rooms/new/", room_views.room_create, name="room_create"),
    path("rooms/<int:room_id>/", room_views.room_detail, name="room_detail"),
    path("rooms/<int:room_id>/history/", room_views.history_fragment, name="history_fragment"),
    path("rooms/<int:room_id>/join/", room_views.room_join, name="room_join"),
    path("rooms/<int:room_id>/leave/", room_views.room_leave, name="room_leave"),
    path("rooms/<int:room_id>/update/", room_views.room_update, name="room_update"),
    path("rooms/<int:room_id>/state/", room_views.room_set_state, name="room_set_state"),
    path("rooms/<int:room_id>/pin/", room_views.room_pin, name="room_pin"),
    path("rooms/<int:room_id>/mute/", room_views.room_mute_member, name="room_mute_member"),
    path("rooms/<int:room_id>/role/", room_views.room_set_member_role, name="room_set_member_role"),
    path("rooms/<int:room_id>/pins/", message_views.room_pins, name="room_pins"),
    path(
        "rooms/<int:room_id>/attachments/",
        message_views.attachment_upload,
        name="attachment_upload",
    ),
    # --- messages ------------------------------------------------------------
    path("messages/<int:message_id>/pin/", message_views.message_pin, name="message_pin"),
    path(
        "attachments/<int:attachment_id>/",
        message_views.attachment_download,
        name="attachment_download",
    ),
    path("search/", message_views.search, name="search"),
    path("inbox/", message_views.inbox, name="inbox"),
    path("inbox/read/", message_views.inbox_mark_read, name="inbox_mark_read"),
    # --- workspace administration --------------------------------------------
    path("workspace/", workspace_views.workspace_admin, name="workspace_admin_default"),
    path("workspace/<slug:slug>/", workspace_views.workspace_admin, name="workspace_admin"),
    path(
        "workspace/<slug:slug>/invitations/",
        workspace_views.invitation_create,
        name="invitation_create",
    ),
    path(
        "workspace/<slug:slug>/invitations/<int:invitation_id>/revoke/",
        workspace_views.invitation_revoke,
        name="invitation_revoke",
    ),
    path("workspace/<slug:slug>/tokens/", workspace_views.api_token_create, name="api_token_create"),
    path(
        "workspace/<slug:slug>/tokens/<int:token_id>/revoke/",
        workspace_views.api_token_revoke,
        name="api_token_revoke",
    ),
    path(
        "workspace/<slug:slug>/membership/",
        workspace_views.membership_status,
        name="membership_status",
    ),
    path("invite/<str:token>/", workspace_views.invitation_accept, name="invitation_accept"),
    # --- integration API ------------------------------------------------------
    path("api/v1/rooms/", api_views.list_rooms, name="api_rooms"),
    path("api/v1/rooms/<int:room_id>/messages/", api_views.list_messages, name="api_messages"),
    path("api/v1/rooms/<int:room_id>/send/", api_views.post_message, name="api_send"),
    # --- legal ------------------------------------------------------------------
    path("legal/terms/", legal_page, {"document": "terms"}, name="terms"),
    path("legal/privacy/", legal_page, {"document": "privacy"}, name="privacy"),
    path(".well-known/security.txt", security_txt, name="security_txt"),
    # --- probes ---------------------------------------------------------------
    path("healthz", healthz, name="healthz"),
    path("livez", livez, name="livez"),
    path("readyz", readyz, name="readyz"),
]

# Do not mount MEDIA_URL statically — even in DEBUG. Attachment blobs must only
# be reachable through the authorization-checked download view.
