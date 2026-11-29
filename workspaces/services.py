"""Workspace administration: invitations and membership lifecycle."""

import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from operations import audit, flags
from operations.models import ApiToken, AuditEvent
from rooms.models import Room
from workspaces.models import Workspace, WorkspaceInvitation, WorkspaceMembership

logger = logging.getLogger("pulseroom.workspaces")

ADMIN_ROLES = frozenset({WorkspaceMembership.Role.OWNER, WorkspaceMembership.Role.ADMIN})
INVITABLE_ROLES = frozenset(
    {
        WorkspaceMembership.Role.ADMIN,
        WorkspaceMembership.Role.MEMBER,
        WorkspaceMembership.Role.GUEST,
    }
)
_ROLE_RANK = {
    WorkspaceMembership.Role.GUEST: 0,
    WorkspaceMembership.Role.MEMBER: 1,
    WorkspaceMembership.Role.ADMIN: 2,
    WorkspaceMembership.Role.OWNER: 3,
}


def require_workspace_admin(user, workspace):
    membership = WorkspaceMembership.objects.filter(
        workspace=workspace, user=user, status=WorkspaceMembership.Status.ACTIVE
    ).first()
    if membership is None or membership.role not in ADMIN_ROLES:
        raise PermissionDenied("You must be a workspace admin to do that.")
    return membership


def create_invitation(*, actor, workspace, email, role=WorkspaceMembership.Role.MEMBER, ttl_days=None):
    """Issue a single-use invitation. Returns ``(invitation, raw_token)``."""
    flags.require("invitations", "Invitations are currently disabled.")
    require_workspace_admin(actor, workspace)
    if workspace.status != Workspace.Status.ACTIVE:
        raise ValidationError("This workspace is not active.")
    if role not in INVITABLE_ROLES:
        # Ownership is transferred deliberately, never handed out by invitation.
        raise ValidationError("That role cannot be granted by invitation.")

    email = (email or "").strip().lower()
    try:
        validate_email(email)
    except Exception as exc:
        raise ValidationError("A valid email address is required.") from exc

    ttl_days = ttl_days or getattr(settings, "INVITATION_TTL_DAYS", WorkspaceInvitation.DEFAULT_TTL_DAYS)
    raw = secrets.token_urlsafe(WorkspaceInvitation.TOKEN_BYTES)

    with transaction.atomic():
        # Supersede any outstanding invitation for the same address so a revoked
        # or forgotten link cannot be used later.
        WorkspaceInvitation.objects.filter(
            workspace=workspace, email=email, accepted_at__isnull=True, revoked_at__isnull=True
        ).update(revoked_at=timezone.now())

        invitation = WorkspaceInvitation.objects.create(
            workspace=workspace,
            email=email,
            role=role,
            token_hash=WorkspaceInvitation.hash_token(raw),
            invited_by=actor,
            expires_at=timezone.now() + timedelta(days=ttl_days),
        )

    audit.record(
        action=AuditEvent.Action.INVITATION_CREATED,
        actor=actor,
        workspace=workspace,
        target=invitation,
        target_label=email,
        metadata={"role": role, "expires_at": invitation.expires_at.isoformat()},
    )
    return invitation, raw


def revoke_invitation(*, actor, invitation):
    require_workspace_admin(actor, invitation.workspace)
    if invitation.accepted_at is not None:
        raise ValidationError("That invitation has already been accepted.")
    invitation.revoked_at = timezone.now()
    invitation.save(update_fields=["revoked_at"])
    audit.record(
        action=AuditEvent.Action.INVITATION_REVOKED,
        actor=actor,
        workspace=invitation.workspace,
        target=invitation,
        target_label=invitation.email,
    )
    return invitation


def peek_invitation(raw_token):
    """Return a redeemable invitation for display, or raise ValidationError."""
    invitation = (
        WorkspaceInvitation.objects.filter(
            token_hash=WorkspaceInvitation.hash_token(raw_token or "")
        )
        .select_related("workspace")
        .first()
    )
    if invitation is None:
        raise ValidationError("That invitation link is not valid.")
    if invitation.accepted_at is not None:
        raise ValidationError("That invitation has already been used.")
    if invitation.revoked_at is not None:
        raise ValidationError("That invitation was revoked.")
    if invitation.expires_at <= timezone.now():
        raise ValidationError("That invitation has expired.")
    if invitation.workspace.status != Workspace.Status.ACTIVE:
        raise ValidationError("That workspace is not active.")
    return invitation


def accept_invitation(*, user, raw_token):
    """Redeem a token for the acting user. Idempotent for the same user."""
    token_hash = WorkspaceInvitation.hash_token(raw_token or "")

    with transaction.atomic():
        invitation = (
            WorkspaceInvitation.objects.select_for_update()
            .select_related("workspace")
            .filter(token_hash=token_hash)
            .first()
        )
        if invitation is None:
            raise ValidationError("That invitation link is not valid.")
        if invitation.accepted_at is not None:
            if invitation.accepted_by_id == user.id:
                return invitation.workspace, False
            raise ValidationError("That invitation has already been used.")
        if invitation.revoked_at is not None:
            raise ValidationError("That invitation was revoked.")
        if invitation.expires_at <= timezone.now():
            raise ValidationError("That invitation has expired.")
        if invitation.workspace.status != Workspace.Status.ACTIVE:
            raise ValidationError("That workspace is not active.")

        membership, created = WorkspaceMembership.objects.get_or_create(
            workspace=invitation.workspace,
            user=user,
            defaults={"role": invitation.role, "status": WorkspaceMembership.Status.ACTIVE},
        )
        if not created:
            fields = []
            if membership.status != WorkspaceMembership.Status.ACTIVE:
                membership.status = WorkspaceMembership.Status.ACTIVE
                fields.append("status")
            # Never lower privilege via an invite link; only elevate or leave as-is.
            if _ROLE_RANK.get(invitation.role, 0) > _ROLE_RANK.get(membership.role, 0):
                membership.role = invitation.role
                fields.append("role")
            if fields:
                membership.save(update_fields=[*fields, "updated_at"])
        invitation.accepted_at = timezone.now()
        invitation.accepted_by = user
        invitation.save(update_fields=["accepted_at", "accepted_by"])

    # The link *is* the credential, so a mismatch is not an error - but a
    # reviewer needs to be able to see that the person who joined is not the
    # person who was invited.
    accepted_email = (getattr(user, "email", "") or "").strip().lower()
    audit.record(
        action=AuditEvent.Action.INVITATION_ACCEPTED,
        actor=user,
        workspace=invitation.workspace,
        target=invitation,
        target_label=invitation.email,
        metadata={
            "role": invitation.role,
            "created_membership": created,
            "accepted_by": user.get_username(),
            "email_matched": bool(accepted_email) and accepted_email == invitation.email,
        },
    )
    return invitation.workspace, created


def set_membership_status(*, actor, workspace, target_user, status):
    if status not in dict(WorkspaceMembership.Status.choices):
        raise ValidationError("Unsupported membership status.")
    with transaction.atomic():
        locked_workspace = Workspace.objects.select_for_update().get(pk=workspace.pk)
        require_workspace_admin(actor, locked_workspace)
        membership = (
            WorkspaceMembership.objects.select_for_update()
            .filter(workspace=locked_workspace, user=target_user)
            .first()
        )
        if membership is None:
            raise ValidationError("That person is not in this workspace.")
        if (
            membership.role == WorkspaceMembership.Role.OWNER
            and status != WorkspaceMembership.Status.ACTIVE
            and not WorkspaceMembership.objects.select_for_update()
            .filter(
                workspace=locked_workspace,
                role=WorkspaceMembership.Role.OWNER,
                status=WorkspaceMembership.Status.ACTIVE,
            )
            .exclude(pk=membership.pk)
            .exists()
        ):
            raise ValidationError("A workspace must keep at least one active owner.")
        membership.status = status
        membership.save(update_fields=["status", "updated_at"])
        return membership


def soft_delete_workspace(*, actor, workspace):
    """Tombstone a tenant: block access, revoke credentials, mark rooms deleted.

    Does not hard-delete messages or audit events. Idempotent if already deleted.
    Requires an active workspace owner (or staff) as actor.
    """
    with transaction.atomic():
        locked = Workspace.objects.select_for_update().get(pk=workspace.pk)
        if locked.status == Workspace.Status.DELETED:
            return locked

        membership = WorkspaceMembership.objects.filter(
            workspace=locked, user=actor, status=WorkspaceMembership.Status.ACTIVE
        ).first()
        is_owner = membership is not None and membership.role == WorkspaceMembership.Role.OWNER
        if not is_owner and not getattr(actor, "is_staff", False):
            raise PermissionDenied("Only a workspace owner or staff can delete a workspace.")

        now = timezone.now()
        locked.status = Workspace.Status.DELETED
        locked.save(update_fields=["status", "updated_at"])

        Room.objects.filter(workspace=locked).exclude(state=Room.State.DELETED).update(
            state=Room.State.DELETED, updated_at=now
        )
        WorkspaceInvitation.objects.filter(
            workspace=locked, accepted_at__isnull=True, revoked_at__isnull=True
        ).update(revoked_at=now)
        ApiToken.objects.filter(workspace=locked, revoked_at__isnull=True).update(
            revoked_at=now
        )
        WorkspaceMembership.objects.filter(
            workspace=locked, status=WorkspaceMembership.Status.ACTIVE
        ).update(status=WorkspaceMembership.Status.SUSPENDED, updated_at=now)

    audit.record(
        action=AuditEvent.Action.WORKSPACE_DELETED,
        actor=actor,
        workspace=locked,
        target=locked,
        target_label=locked.slug,
        metadata={"slug": locked.slug, "name": locked.name},
    )
    logger.info(
        "workspace soft-deleted",
        extra={"workspace_id": locked.id, "actor_id": getattr(actor, "id", None)},
    )
    return locked
