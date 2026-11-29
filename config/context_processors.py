"""Template context shared by every rendered page."""

from django.conf import settings

from workspaces.models import Workspace, WorkspaceMembership

ADMIN_ROLES = (WorkspaceMembership.Role.OWNER, WorkspaceMembership.Role.ADMIN)


def client_settings(_request):
    """Expose server-owned limits so templates never hard-code them."""
    return {
        "MESSAGE_MAX_BODY_CHARS": settings.MESSAGE_MAX_BODY_CHARS,
        "MESSAGE_HISTORY_PAGE_SIZE": settings.MESSAGE_HISTORY_PAGE_SIZE,
        "ATTACHMENT_MAX_BYTES": settings.ATTACHMENT_MAX_BYTES,
    }


def navigation(request):
    """Workspace context for the shared sidebar.

    One query, only for signed-in users, and only the facts the chrome needs -
    views still pass their own `workspace` when they know a more specific one.
    """
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return {}

    membership = (
        WorkspaceMembership.objects.filter(
            user=user,
            status=WorkspaceMembership.Status.ACTIVE,
            workspace__status=Workspace.Status.ACTIVE,
        )
        .select_related("workspace")
        .first()
    )
    if membership is None:
        return {"workspace": None, "is_workspace_admin": False}
    return {
        "workspace": membership.workspace,
        "is_workspace_admin": membership.role in ADMIN_ROLES,
    }
