"""Parse @mentions out of message bodies.

Resolution is deliberately restrictive: a handle only resolves if that person
can actually see the room. Otherwise a mention would leak the existence of a
private room to someone who is not in it, and would raise a notification
pointing at content they cannot open.
"""

import logging
import re

from django.contrib.auth import get_user_model
from django.db.models import Q

from rooms.models import Room, RoomMembership
from workspaces.models import WorkspaceMembership

logger = logging.getLogger("pulseroom.mentions")

# Usernames may contain letters, digits, and @/./+/-/_ per Django's default
# validator. Requiring a non-word character before the @ rules out email
# addresses, which would otherwise resolve their domain as a handle.
MENTION_RE = re.compile(r"(?<![\w@.+-])@([\w.+-]{1,150})")

BROADCAST_HANDLES = frozenset({"here", "channel", "everyone", "room"})
# Named mentions are bounded because a message can only meaningfully address a
# handful of people; a broadcast legitimately reaches the room, but still needs a
# ceiling so one message cannot write an unbounded number of inbox rows.
MAX_NAMED_MENTIONS = 25
MAX_BROADCAST_RECIPIENTS = 500


def extract_handles(body):
    """Return the distinct handles referenced in ``body``, order preserved."""
    seen = []
    for match in MENTION_RE.finditer(body or ""):
        handle = match.group(1).rstrip(".")
        if handle and handle not in seen:
            seen.append(handle)
    return seen


def room_audience_query(room):
    """A *queryset* of user ids allowed to receive notifications for ``room``.

    Returned unevaluated on purpose: a public room's audience is every active
    member of the workspace, and materialising that set per message would load
    the whole company into memory on every send.
    """
    if room.room_type == Room.Type.PUBLIC:
        return WorkspaceMembership.objects.filter(
            workspace_id=room.workspace_id,
            status=WorkspaceMembership.Status.ACTIVE,
        ).values("user_id")
    return RoomMembership.objects.filter(room=room).values("user_id")


def resolve_mentions(body, *, room, exclude_user_ids=()):
    """Map a message body to the users it legitimately mentions.

    Returns ``(users, is_broadcast)``.
    """
    handles = extract_handles(body)
    if not handles:
        return [], False

    is_broadcast = any(handle.lower() in BROADCAST_HANDLES for handle in handles)
    named = [handle for handle in handles if handle.lower() not in BROADCAST_HANDLES]

    User = get_user_model()
    audience = User.objects.filter(
        pk__in=room_audience_query(room), is_active=True
    ).exclude(pk__in=list(exclude_user_ids))

    if is_broadcast:
        users = list(audience[: MAX_BROADCAST_RECIPIENTS + 1])
        if len(users) > MAX_BROADCAST_RECIPIENTS:
            # Truncation must be visible: a silently capped @here looks to the
            # sender exactly like one that reached everybody.
            logger.warning(
                "broadcast mention truncated",
                extra={"room_id": room.id, "limit": MAX_BROADCAST_RECIPIENTS},
            )
            users = users[:MAX_BROADCAST_RECIPIENTS]
        return users, True

    if not named:
        return [], False

    # Case-insensitive: people type @Owner for a user named "owner".
    handle_match = Q()
    for handle in named[:MAX_NAMED_MENTIONS]:
        handle_match |= Q(username__iexact=handle)
    return list(audience.filter(handle_match)[:MAX_NAMED_MENTIONS]), False
