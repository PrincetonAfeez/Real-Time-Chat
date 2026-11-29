"""Room lifecycle and membership mutations.

Views stay thin; every rule that decides *who* may change *what* lives here or
in :mod:`rooms.policies`, so the HTTP layer and the WebSocket layer cannot drift
apart.
"""

import logging
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from operations import audit
from operations.models import AuditEvent
from rooms.models import Room, RoomMembership, dm_key_for
from rooms.policies import access_for, can_manage_room, can_view_room
from workspaces.models import Workspace, WorkspaceMembership

logger = logging.getLogger("pulseroom.rooms")

MAX_ROOM_NAME_CHARS = 140
MAX_TOPIC_CHARS = 240
MAX_MUTE_DAYS = 365


def _require_workspace_membership(user, workspace):
    membership = WorkspaceMembership.objects.filter(
        workspace=workspace, user=user, status=WorkspaceMembership.Status.ACTIVE
    ).first()
    if membership is None or workspace.status != Workspace.Status.ACTIVE:
        raise PermissionDenied("You are not a member of this workspace.")
    return membership


def normalize_room_name(name):
    name = " ".join((name or "").split())
    if not name:
        raise ValidationError("Room name is required.")
    if len(name) > MAX_ROOM_NAME_CHARS:
        raise ValidationError(f"Room name must be {MAX_ROOM_NAME_CHARS} characters or fewer.")
    return name


def normalize_topic(topic):
    topic = " ".join((topic or "").split())
    if len(topic) > MAX_TOPIC_CHARS:
        raise ValidationError(f"Topic must be {MAX_TOPIC_CHARS} characters or fewer.")
    return topic


def create_room(*, actor, workspace, name, topic="", room_type=Room.Type.PUBLIC):
    membership = _require_workspace_membership(actor, workspace)
    if room_type not in dict(Room.Type.choices):
        raise ValidationError("Unsupported room type.")
    if membership.role == WorkspaceMembership.Role.GUEST:
        raise PermissionDenied("Guests cannot create rooms.")

    name = normalize_room_name(name)
    topic = normalize_topic(topic)

    with transaction.atomic():
        room = Room(
            workspace=workspace,
            name=name,
            topic=topic,
            room_type=room_type,
            created_by=actor,
        )
        try:
            room.save()
        except IntegrityError as exc:  # pragma: no cover - unique_slug pre-empts this
            raise ValidationError("A room with that name already exists.") from exc
        RoomMembership.objects.create(room=room, user=actor, role=RoomMembership.Role.OWNER)
    logger.info("room created", extra={"room_id": room.id, "actor_id": actor.id})
    audit.record(
        action=AuditEvent.Action.ROOM_CREATED,
        actor=actor,
        workspace=workspace,
        target=room,
        target_label=room.name,
        metadata={"room_type": room_type},
    )
    return room


def get_or_create_dm(*, actor, workspace, other_user):
    """Direct messages are rooms keyed by their participant set."""
    _require_workspace_membership(actor, workspace)
    _require_workspace_membership(other_user, workspace)
    if other_user.id == actor.id:
        raise ValidationError("You cannot start a direct message with yourself.")

    key = dm_key_for([actor.id, other_user.id])
    existing = Room.objects.filter(workspace=workspace, dm_key=key).first()
    if existing:
        return existing, False

    with transaction.atomic():
        room = Room(
            workspace=workspace,
            name=f"{actor.get_username()} & {other_user.get_username()}",
            room_type=Room.Type.DM,
            dm_key=key,
            created_by=actor,
        )
        try:
            with transaction.atomic():  # savepoint: keep outer txn usable
                room.save()
        except IntegrityError:
            # A peer created the same pair concurrently; theirs wins.
            return Room.objects.get(workspace=workspace, dm_key=key), False
        RoomMembership.objects.bulk_create(
            [
                RoomMembership(room=room, user=actor, role=RoomMembership.Role.OWNER),
                RoomMembership(room=room, user=other_user, role=RoomMembership.Role.PARTICIPANT),
            ]
        )
    return room, True


def join_room(*, actor, room):
    access = access_for(actor, room)
    if not can_view_room(actor, room, access):
        raise PermissionDenied("You cannot join this room.")
    if room.room_type != Room.Type.PUBLIC:
        raise PermissionDenied("Private rooms are join-by-invitation only.")
    if room.state != Room.State.ACTIVE:
        raise ValidationError("This room is not accepting new members.")
    membership, created = RoomMembership.objects.get_or_create(
        room=room, user=actor, defaults={"role": RoomMembership.Role.PARTICIPANT}
    )
    return membership, created


def _lock_room(room_id):
    return Room.objects.select_for_update().select_related("workspace").get(pk=room_id)


def _assert_not_last_owner(room, membership):
    if membership.role != RoomMembership.Role.OWNER:
        return
    has_other = (
        RoomMembership.objects.select_for_update()
        .filter(room=room, role=RoomMembership.Role.OWNER)
        .exclude(pk=membership.pk)
        .exists()
    )
    if not has_other:
        # Leaving/demoting would strand the room with no owner and no way to
        # recover it short of workspace-admin intervention.
        raise ValidationError("Promote another owner before removing the last owner.")


def leave_room(*, actor, room):
    with transaction.atomic():
        locked = _lock_room(room.id)
        membership = (
            RoomMembership.objects.select_for_update()
            .filter(room=locked, user=actor)
            .first()
        )
        if membership is None:
            return False
        _assert_not_last_owner(locked, membership)
        membership.delete()
    return True


def update_room(*, actor, room, name=None, topic=None):
    with transaction.atomic():
        locked = _lock_room(room.id)
        if not can_manage_room(actor, locked):
            raise PermissionDenied("You cannot change this room.")
        fields = []
        if name is not None:
            locked.name = normalize_room_name(name)
            fields.append("name")
        if topic is not None:
            locked.topic = normalize_topic(topic)
            fields.append("topic")
        if fields:
            locked.save(update_fields=[*fields, "updated_at"])
            audit.record(
                action=AuditEvent.Action.ROOM_UPDATED,
                actor=actor,
                workspace=locked.workspace,
                target=locked,
                target_label=locked.name,
                metadata={"fields": fields},
            )
        return locked


def _broadcast_room_state(room, *, muted_user_id=None, muted_until=None):
    """Fan out room header/composer affordance changes to live sockets."""
    from asgiref.sync import async_to_sync
    from channels.layers import get_channel_layer
    from django.template.loader import render_to_string

    html = render_to_string(
        "chat/partials/room_state.html",
        {
            "room": room,
            "muted_user_id": muted_user_id,
            "muted_until": muted_until,
        },
    )
    layer = get_channel_layer()
    if layer is None:  # pragma: no cover
        return
    try:
        async_to_sync(layer.group_send)(
            room.group_name,
            {"type": "room.state_changed", "html": html},
        )
    except Exception:
        logger.exception("room state broadcast failed", extra={"room_id": room.id})


def set_room_state(*, actor, room, state):
    if state not in dict(Room.State.choices):
        raise ValidationError("Unsupported room state.")
    with transaction.atomic():
        locked = _lock_room(room.id)
        access = access_for(actor, locked)
        if not can_manage_room(actor, locked, access):
            raise PermissionDenied("You cannot change this room.")
        if state == Room.State.DELETED and not access.is_workspace_admin:
            raise PermissionDenied("Only workspace admins can delete a room.")
        previous = locked.state
        locked.state = state
        locked.save(update_fields=["state", "updated_at"])
        logger.info("room state changed", extra={"room_id": locked.id, "state": state})
        audit.record(
            action=AuditEvent.Action.ROOM_STATE_CHANGED,
            actor=actor,
            workspace=locked.workspace,
            target=locked,
            target_label=locked.name,
            metadata={"from": previous, "to": state},
        )
        room_id = locked.id
        transaction.on_commit(
            lambda: _broadcast_room_state(Room.objects.select_related("workspace").get(pk=room_id))
        )
        return locked


def set_member_role(*, actor, room, target_user, role):
    if role not in dict(RoomMembership.Role.choices):
        raise ValidationError("Unsupported role.")
    if room.room_type == Room.Type.DM:
        raise ValidationError("Direct-message memberships cannot be changed.")

    with transaction.atomic():
        locked = _lock_room(room.id)
        if not can_manage_room(actor, locked):
            raise PermissionDenied("You cannot change memberships in this room.")

        target_membership = _require_workspace_membership(target_user, locked.workspace)
        if (
            target_membership.role == WorkspaceMembership.Role.GUEST
            and role in {RoomMembership.Role.OWNER, RoomMembership.Role.ADMIN}
        ):
            raise ValidationError("Workspace guests cannot be room admins.")

        membership = (
            RoomMembership.objects.select_for_update()
            .filter(room=locked, user=target_user)
            .first()
        )
        if membership is None:
            membership = RoomMembership.objects.create(
                room=locked, user=target_user, role=role
            )
            previous = None
        else:
            previous = membership.role
            if membership.role == role:
                return membership
            if membership.role == RoomMembership.Role.OWNER and role != RoomMembership.Role.OWNER:
                _assert_not_last_owner(locked, membership)
            membership.role = role
            membership.save(update_fields=["role", "updated_at"])

        audit.record(
            action=AuditEvent.Action.ROOM_ROLE_CHANGED,
            actor=actor,
            workspace=locked.workspace,
            target=locked,
            target_label=locked.name,
            metadata={
                "user": target_user.get_username(),
                "from": previous,
                "to": role,
            },
        )
        return membership


def mute_member(*, actor, room, target_user, minutes):
    try:
        minutes = int(minutes)
    except (TypeError, ValueError) as exc:
        raise ValidationError("minutes must be an integer.") from exc
    if minutes < 0 or minutes > MAX_MUTE_DAYS * 24 * 60:
        raise ValidationError("Mute duration is out of range.")
    if target_user.id == actor.id:
        raise ValidationError("You cannot mute yourself.")

    with transaction.atomic():
        locked = _lock_room(room.id)
        if not can_manage_room(actor, locked):
            raise PermissionDenied("You cannot mute people in this room.")
        membership = (
            RoomMembership.objects.select_for_update()
            .filter(room=locked, user=target_user)
            .first()
        )
        if membership is None:
            raise ValidationError("That person is not a member of this room.")
        membership.muted_until = (
            timezone.now() + timedelta(minutes=minutes) if minutes else None
        )
        membership.save(update_fields=["muted_until", "updated_at"])
        logger.info(
            "member mute updated",
            extra={"room_id": locked.id, "target_id": target_user.id, "minutes": minutes},
        )
        audit.record(
            action=AuditEvent.Action.MEMBER_MUTED,
            actor=actor,
            workspace=locked.workspace,
            target=locked,
            target_label=locked.name,
            metadata={"user": target_user.get_username(), "minutes": minutes},
        )
        muted_until = membership.muted_until
        muted_user_id = target_user.id
        room_id = locked.id
        transaction.on_commit(
            lambda: _broadcast_room_state(
                Room.objects.select_related("workspace").get(pk=room_id),
                muted_user_id=muted_user_id,
                muted_until=muted_until,
            )
        )
        return membership


def set_pinned(*, actor, room, pinned):
    if room.state != Room.State.ACTIVE:
        raise ValidationError("Only active rooms can be pinned.")
    if not can_view_room(actor, room):
        raise PermissionDenied("You cannot view this room.")
    membership = RoomMembership.objects.filter(room=room, user=actor).first()
    if membership is None:
        raise PermissionDenied("Join the room before pinning it.")
    membership.pinned = bool(pinned)
    membership.save(update_fields=["pinned", "updated_at"])
    return membership
