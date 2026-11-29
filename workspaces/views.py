"""Workspace administration screens: invitations, API tokens, audit trail."""

from django.contrib import messages as flash
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from operations import audit
from operations.models import ApiToken, AuditEvent
from rooms.selectors import rooms_for_user
from workspaces import services
from workspaces.models import Workspace, WorkspaceInvitation, WorkspaceMembership

AUDIT_PAGE_SIZE = 100
INVITE_PAGE_SIZE = 50


def _admin_workspace(request, slug=None):
    qs = Workspace.objects.filter(
        memberships__user=request.user,
        memberships__status=WorkspaceMembership.Status.ACTIVE,
    )
    workspace = (qs.filter(slug=slug) if slug else qs).first()
    if workspace is None:
        raise PermissionDenied("You are not a member of that workspace.")
    services.require_workspace_admin(request.user, workspace)
    return workspace


@login_required
@require_GET
def workspace_admin(request, slug=None):
    return _render_admin(request, _admin_workspace(request, slug))


def _render_admin(request, workspace, *, issued_token=None, issued_invite_url=None):
    """Render the admin console.

    One-time secrets are passed straight into this render rather than round-
    tripped through the session: the session store is a database table, and
    parking a live API token there contradicts the promise that only a hash of it
    is ever persisted.
    """
    return render(
        request,
        "chat/workspace_admin.html",
        {
            "workspace": workspace,
            "rooms": rooms_for_user(request.user),
            "memberships": (
                WorkspaceMembership.objects.filter(workspace=workspace)
                .select_related("user")
                .order_by("user__username")
            ),
            "invitations": (
                WorkspaceInvitation.objects.filter(workspace=workspace)
                .select_related("invited_by", "accepted_by")[:INVITE_PAGE_SIZE]
            ),
            "tokens": ApiToken.objects.filter(workspace=workspace).select_related("owner"),
            "events": (
                AuditEvent.objects.filter(workspace=workspace).select_related("actor")[
                    :AUDIT_PAGE_SIZE
                ]
            ),
            "invite_roles": sorted(services.INVITABLE_ROLES),
            "issued_token": issued_token,
            "issued_invite_url": issued_invite_url,
        },
    )


@login_required
@require_POST
def invitation_create(request, slug):
    workspace = _admin_workspace(request, slug)
    try:
        invitation, raw = services.create_invitation(
            actor=request.user,
            workspace=workspace,
            email=request.POST.get("email", ""),
            role=request.POST.get("role") or WorkspaceMembership.Role.MEMBER,
        )
    except ValidationError as exc:
        flash.error(request, "; ".join(exc.messages))
        return redirect("workspace_admin", slug=workspace.slug)

    # There is no mail backend wired up: the link is shown once, here, and the
    # token is never recoverable afterwards.
    flash.success(request, f"Invitation created for {invitation.email}.")
    return _render_admin(
        request,
        workspace,
        issued_invite_url=request.build_absolute_uri(
            reverse("invitation_accept", args=[raw])
        ),
    )


@login_required
@require_POST
def invitation_revoke(request, slug, invitation_id):
    workspace = _admin_workspace(request, slug)
    invitation = get_object_or_404(WorkspaceInvitation, pk=invitation_id, workspace=workspace)
    try:
        services.revoke_invitation(actor=request.user, invitation=invitation)
    except ValidationError as exc:
        flash.error(request, "; ".join(exc.messages))
        return redirect("workspace_admin", slug=workspace.slug)
    flash.success(request, "Invitation revoked.")
    return redirect("workspace_admin", slug=workspace.slug)


@login_required
def invitation_accept(request, token):
    if request.method == "GET":
        try:
            invitation = services.peek_invitation(token)
        except ValidationError as exc:
            flash.error(request, "; ".join(exc.messages))
            return redirect("home")
        return render(
            request,
            "registration/invitation_confirm.html",
            {"invitation": invitation, "token": token},
        )

    if request.method != "POST":
        return redirect("home")

    try:
        workspace, created = services.accept_invitation(user=request.user, raw_token=token)
    except ValidationError as exc:
        flash.error(request, "; ".join(exc.messages))
        return redirect("home")
    flash.success(
        request,
        f"Welcome to {workspace.name}." if created else f"You are already in {workspace.name}.",
    )
    return redirect("home")


@login_required
@require_POST
def api_token_create(request, slug):
    workspace = _admin_workspace(request, slug)
    name = (request.POST.get("name") or "").strip()[:120]
    scope = request.POST.get("scope") or ApiToken.Scope.READ
    if not name:
        flash.error(request, "Token name is required.")
        return redirect("workspace_admin", slug=workspace.slug)
    if scope not in dict(ApiToken.Scope.choices):
        flash.error(request, "Unsupported token scope.")
        return redirect("workspace_admin", slug=workspace.slug)

    token, raw = ApiToken.issue(
        workspace=workspace, owner=request.user, name=name, scope=scope
    )
    audit.record(
        action=AuditEvent.Action.TOKEN_CREATED,
        actor=request.user,
        workspace=workspace,
        target=token,
        target_label=token.name,
        metadata={"scope": scope, "prefix": token.prefix},
    )
    # Shown exactly once, in this response; only the hash is stored anywhere.
    flash.success(request, "Token created. Copy it now - it will not be shown again.")
    return _render_admin(request, workspace, issued_token=raw)


@login_required
@require_POST
def api_token_revoke(request, slug, token_id):
    from django.utils import timezone

    workspace = _admin_workspace(request, slug)
    token = get_object_or_404(ApiToken, pk=token_id, workspace=workspace)
    if token.revoked_at is None:
        token.revoked_at = timezone.now()
        token.save(update_fields=["revoked_at"])
        audit.record(
            action=AuditEvent.Action.TOKEN_REVOKED,
            actor=request.user,
            workspace=workspace,
            target=token,
            target_label=token.name,
        )
    flash.success(request, "Token revoked.")
    return redirect("workspace_admin", slug=workspace.slug)


@login_required
@require_POST
def membership_status(request, slug):
    workspace = _admin_workspace(request, slug)
    from django.contrib.auth import get_user_model

    User = get_user_model()
    target = get_object_or_404(User, pk=request.POST.get("user_id") or 0)
    try:
        services.set_membership_status(
            actor=request.user,
            workspace=workspace,
            target_user=target,
            status=request.POST.get("status", ""),
        )
    except ValidationError as exc:
        flash.error(request, "; ".join(exc.messages))
        return redirect("workspace_admin", slug=workspace.slug)
    flash.success(request, f"Updated {target.get_username()}.")
    return redirect("workspace_admin", slug=workspace.slug)
