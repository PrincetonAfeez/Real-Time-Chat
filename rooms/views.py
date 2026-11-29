from dataclasses import replace

from django.conf import settings
from django.contrib import messages as flash
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from messages.models import Message
from messages.services import unread_notification_count
from rooms import services as room_services
from rooms.models import Room, RoomMembership
from rooms.policies import access_for, can_moderate_room, can_send_message, can_view_room
from rooms.selectors import rooms_for_user
from workspaces.models import Workspace, WorkspaceMembership

ROOM_MEMBER_MENU_LIMIT = 100


def _visible_room_or_403(request, room_id):
    room = get_object_or_404(Room.objects.select_related("workspace"), pk=room_id)
    access = access_for(request.user, room)
    if not can_view_room(request.user, room, access):
        # Deliberately the same response an authorized user would get for a room
        # that does not exist: membership of a private room is itself private.
        raise PermissionDenied("You cannot view this room.")
    return room, access


def _page(room, *, before=None):
    qs = (
        Message.objects.select_related("sender")
        # Both are read by message_row.html for every row; without the attachment
        # prefetch the page issues one query per message (a capacity cliff that
        # only shows up once rooms have attachments and history).
        .prefetch_related("reactions", "attachments")
        .filter(room=room)
        # Replies live in their thread panel; the main timeline shows roots only.
        .filter(parent__isnull=True)
    )
    if before:
        qs = qs.filter(commit_seq__lt=before)
    page_size = settings.MESSAGE_HISTORY_PAGE_SIZE
    rows = list(qs.order_by("-commit_seq")[: page_size + 1])
    has_more = len(rows) > page_size
    rows = rows[:page_size]
    rows.reverse()
    return rows, has_more


def _parse_before(request):
    raw = (request.GET.get("before") or "").strip()
    if not raw:
        return 0
    try:
        value = int(raw)
    except ValueError:
        # A malformed cursor is a client bug, not a server error: fall back to
        # the newest page instead of returning a 500.
        return 0
    return max(0, value)


def _primary_workspace(user):
    membership = (
        WorkspaceMembership.objects.filter(
            user=user,
            status=WorkspaceMembership.Status.ACTIVE,
            workspace__status=Workspace.Status.ACTIVE,
        )
        .select_related("workspace")
        .first()
    )
    return membership.workspace if membership else None


def _back_to(request, room=None, fallback="home"):
    if room is not None:
        return redirect("room_detail", room_id=room.id)
    return redirect(fallback)


@login_required
def home(request):
    first_room = rooms_for_user(request.user).first()
    if first_room:
        return redirect("room_detail", room_id=first_room.id)
    return render(
        request,
        "chat/empty.html",
        {"workspace": _primary_workspace(request.user)},
    )


@login_required
@require_GET
def room_detail(request, room_id):
    room, access = _visible_room_or_403(request, room_id)
    room_messages, has_more = _page(room)
    can_moderate = can_moderate_room(request.user, room, access)
    can_send = can_send_message(request.user, room, access)
    # Capability ignoring a transient mute so the client can re-enable the
    # composer after an unmute without a full reload.
    send_capable = can_send_message(
        request.user,
        room,
        replace(access, muted_until=None) if access.is_muted else access,
    )
    now = timezone.now()
    self_muted_until = (
        access.muted_until if access.muted_until and access.muted_until > now else None
    )
    # The roster only feeds the moderator menu; everyone else pays nothing for it.
    members = []
    members_truncated = False
    if can_moderate:
        roster = list(
            RoomMembership.objects.filter(room=room)
            .exclude(user=request.user)
            .select_related("user")
            .order_by("user__username")[: ROOM_MEMBER_MENU_LIMIT + 1]
        )
        members_truncated = len(roster) > ROOM_MEMBER_MENU_LIMIT
        members = roster[:ROOM_MEMBER_MENU_LIMIT]
        for membership in members:
            membership.active_mute = bool(
                membership.muted_until and membership.muted_until > now
            )
    return render(
        request,
        "chat/room.html",
        {
            "room": room,
            "rooms": rooms_for_user(request.user),
            # NOT "messages": that key is owned by django.contrib.messages, and
            # shadowing it makes the flash partial render every chat message as a
            # notice (and stringify each, loading room+workspace per row).
            "room_messages": room_messages,
            "has_more": has_more,
            "oldest_seq": room_messages[0].commit_seq if room_messages else 0,
            "can_send": can_send,
            "send_capable": send_capable,
            "can_moderate": can_moderate,
            "is_member": access.is_member_of_room,
            "self_muted_until": self_muted_until,
            "members": members,
            "members_truncated": members_truncated,
            "member_menu_limit": ROOM_MEMBER_MENU_LIMIT,
            "unread_notifications": unread_notification_count(request.user),
            "workspace": room.workspace,
        },
    )


@login_required
@require_GET
def history_fragment(request, room_id):
    room, _access = _visible_room_or_403(request, room_id)
    room_messages, has_more = _page(room, before=_parse_before(request))
    return render(
        request,
        "chat/partials/history.html",
        {
            "room": room,
            "room_messages": room_messages,
            "has_more": has_more,
            "oldest_seq": room_messages[0].commit_seq if room_messages else 0,
        },
    )


# --- room management ----------------------------------------------------------


@login_required
@require_POST
def room_create(request):
    workspace = _primary_workspace(request.user)
    if workspace is None:
        raise PermissionDenied("You are not in an active workspace.")
    try:
        room = room_services.create_room(
            actor=request.user,
            workspace=workspace,
            name=request.POST.get("name", ""),
            topic=request.POST.get("topic", ""),
            room_type=request.POST.get("room_type") or Room.Type.PUBLIC,
        )
    except ValidationError as exc:
        flash.error(request, "; ".join(exc.messages))
        return _back_to(request)
    flash.success(request, f"Created #{room.name}.")
    return redirect("room_detail", room_id=room.id)


@login_required
@require_POST
def room_join(request, room_id):
    room, _access = _visible_room_or_403(request, room_id)
    try:
        _membership, created = room_services.join_room(actor=request.user, room=room)
    except ValidationError as exc:
        flash.error(request, "; ".join(exc.messages))
        return _back_to(request, room)
    flash.success(request, f"Joined #{room.name}." if created else f"Already in #{room.name}.")
    return _back_to(request, room)


@login_required
@require_POST
def room_leave(request, room_id):
    room, _access = _visible_room_or_403(request, room_id)
    try:
        left = room_services.leave_room(actor=request.user, room=room)
    except ValidationError as exc:
        flash.error(request, "; ".join(exc.messages))
        return _back_to(request, room)
    flash.success(request, f"Left #{room.name}." if left else "You were not a member.")
    return redirect("home")


@login_required
@require_POST
def room_update(request, room_id):
    room, _access = _visible_room_or_403(request, room_id)
    try:
        room_services.update_room(
            actor=request.user,
            room=room,
            name=request.POST.get("name") or None,
            topic=request.POST.get("topic", None),
        )
    except ValidationError as exc:
        flash.error(request, "; ".join(exc.messages))
        return _back_to(request, room)
    flash.success(request, "Room updated.")
    return _back_to(request, room)


@login_required
@require_POST
def room_set_state(request, room_id):
    room, _access = _visible_room_or_403(request, room_id)
    try:
        room = room_services.set_room_state(
            actor=request.user, room=room, state=request.POST.get("state", "")
        )
    except ValidationError as exc:
        flash.error(request, "; ".join(exc.messages))
        return _back_to(request, room)
    flash.success(request, f"Room is now {room.state}.")
    if room.state == Room.State.DELETED:
        return redirect("home")
    return _back_to(request, room)


@login_required
@require_POST
def room_pin(request, room_id):
    room, _access = _visible_room_or_403(request, room_id)
    pinned = request.POST.get("pinned") == "1"
    room_services.set_pinned(actor=request.user, room=room, pinned=pinned)
    return _back_to(request, room)


@login_required
@require_POST
def room_mute_member(request, room_id):
    room, _access = _visible_room_or_403(request, room_id)
    User = get_user_model()
    target = get_object_or_404(User, pk=request.POST.get("user_id") or 0)
    try:
        room_services.mute_member(
            actor=request.user,
            room=room,
            target_user=target,
            minutes=request.POST.get("minutes", 0),
        )
    except ValidationError as exc:
        flash.error(request, "; ".join(exc.messages))
        return _back_to(request, room)
    flash.success(request, f"Updated mute for {target.get_username()}.")
    return _back_to(request, room)


@login_required
@require_POST
def room_set_member_role(request, room_id):
    room, _access = _visible_room_or_403(request, room_id)
    User = get_user_model()
    target = get_object_or_404(User, pk=request.POST.get("user_id") or 0)
    try:
        room_services.set_member_role(
            actor=request.user,
            room=room,
            target_user=target,
            role=request.POST.get("role", ""),
        )
    except ValidationError as exc:
        flash.error(request, "; ".join(exc.messages))
        return _back_to(request, room)
    flash.success(request, f"Updated role for {target.get_username()}.")
    return _back_to(request, room)
