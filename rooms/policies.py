"""Authorization policy for workspaces and rooms.

Every decision funnels through :func:`access_for`, which resolves both
memberships in a single pass so callers do not re-query per predicate. Call
sites that need several answers about the same (user, room) pair should hold
onto the :class:`RoomAccess` value instead of calling the helpers repeatedly.
"""

from dataclasses import dataclass

from django.utils import timezone

from rooms.models import Room, RoomMembership
from workspaces.models import Workspace, WorkspaceMembership

WORKSPACE_ADMIN_ROLES = frozenset(
    {WorkspaceMembership.Role.OWNER, WorkspaceMembership.Role.ADMIN}
)
ROOM_ADMIN_ROLES = frozenset({RoomMembership.Role.OWNER, RoomMembership.Role.ADMIN})
ROOM_WRITER_ROLES = ROOM_ADMIN_ROLES | {RoomMembership.Role.PARTICIPANT}


@dataclass(frozen=True)
class RoomAccess:
    """Resolved authorization facts for one (user, room) pair."""

    workspace_role: str | None = None
    room_role: str | None = None
    is_member_of_room: bool = False
    muted_until: object | None = None
    workspace_active: bool = False

    @property
    def is_workspace_admin(self):
        return self.workspace_role in WORKSPACE_ADMIN_ROLES

    @property
    def is_room_admin(self):
        return self.room_role in ROOM_ADMIN_ROLES

    @property
    def is_muted(self):
        return bool(self.muted_until and self.muted_until > timezone.now())

    @property
    def is_moderator(self):
        return self.is_workspace_admin or self.is_room_admin


EMPTY_ACCESS = RoomAccess()


def access_for(user, room):
    """Resolve workspace and room membership for ``user`` in ``room``."""
    if user is None or not getattr(user, "is_authenticated", False):
        return EMPTY_ACCESS

    workspace_active = room.workspace.status == Workspace.Status.ACTIVE
    workspace_membership = WorkspaceMembership.objects.filter(
        workspace_id=room.workspace_id,
        user=user,
        status=WorkspaceMembership.Status.ACTIVE,
    ).first()
    if workspace_membership is None:
        return RoomAccess(workspace_active=workspace_active)

    room_membership = RoomMembership.objects.filter(room=room, user=user).first()
    return RoomAccess(
        workspace_role=workspace_membership.role,
        room_role=room_membership.role if room_membership else None,
        is_member_of_room=room_membership is not None,
        muted_until=room_membership.muted_until if room_membership else None,
        workspace_active=workspace_active,
    )


def workspace_role(user, workspace):
    if not getattr(user, "is_authenticated", False):
        return None
    membership = WorkspaceMembership.objects.filter(
        workspace=workspace,
        user=user,
        status=WorkspaceMembership.Status.ACTIVE,
    ).first()
    return membership.role if membership else None


def is_workspace_admin(user, workspace):
    return workspace_role(user, workspace) in WORKSPACE_ADMIN_ROLES


def can_view_room(user, room, access=None):
    access = access_for(user, room) if access is None else access
    if not access.workspace_active or access.workspace_role is None:
        return False
    if room.state == Room.State.DELETED and not access.is_workspace_admin:
        return False
    if room.room_type == Room.Type.PUBLIC:
        return True
    return access.is_member_of_room or access.is_workspace_admin


def can_send_message(user, room, access=None):
    access = access_for(user, room) if access is None else access
    if not can_view_room(user, room, access):
        return False
    if room.state in {Room.State.ARCHIVED, Room.State.DELETED}:
        return False
    # A mute is a room-level sanction; workspace admins are not exempt, otherwise
    # the sanction is meaningless against the people most able to escalate.
    if access.is_muted:
        return False
    if room.state == Room.State.LOCKED:
        return access.is_workspace_admin or access.is_room_admin
    if room.room_type == Room.Type.PUBLIC:
        # An explicit read-only membership beats the public-room default.
        if access.room_role == RoomMembership.Role.READ_ONLY:
            return False
        return True
    if access.is_workspace_admin:
        return True
    return access.room_role in ROOM_WRITER_ROLES


def can_moderate_room(user, room, access=None):
    """Moderators may act on other people's messages and on room settings."""
    access = access_for(user, room) if access is None else access
    if not can_view_room(user, room, access):
        return False
    # Workspace guests may participate when invited into a room, but they do not
    # inherit moderation or membership-management power from a room role alone.
    if access.workspace_role == WorkspaceMembership.Role.GUEST:
        return False
    return access.is_moderator


def can_manage_room(user, room, access=None):
    """Managers may archive, lock, rename, and change membership."""
    return can_moderate_room(user, room, access)
