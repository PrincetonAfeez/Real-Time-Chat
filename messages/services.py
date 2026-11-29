"""Message write paths.

Every mutation follows the same contract:

1. Validate input and authorization *before* opening a transaction.
2. Take the room row lock, which serialises sequence allocation for the room.
3. Allocate `commit_seq` / `room_state_seq` and write.
4. Broadcast only after the transaction commits, so no reader can observe a
   fragment for a row that is not yet durable.

`commit_seq` is contiguous per room: the duplicate check happens *inside* the
room lock so an idempotent replay never burns a sequence number.
"""

import logging
import re
from dataclasses import dataclass
from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models.functions import Greatest
from django.template.loader import render_to_string
from django.utils import timezone

from messages.attachments import claim_attachments
from messages.mentions import resolve_mentions
from messages.models import (
    DeliveryCursor,
    LastRead,
    Message,
    MessageEdit,
    MessageReaction,
    Notification,
)
from operations import audit, flags
from operations.models import AuditEvent
from rooms.models import Room
from rooms.policies import access_for, can_moderate_room, can_send_message, can_view_room

logger = logging.getLogger("pulseroom.messages")

MAX_CLIENT_MESSAGE_ID_CHARS = 120
MAX_EMOJI_CHARS = 32
# Control characters and separators are never legitimate in a reaction key and
# would let a client smuggle layout-breaking payloads into the shared UI.
_ILLEGAL_EMOJI = re.compile(r"[\s\x00-\x1f\x7f]")


@dataclass(frozen=True)
class MessageResult:
    message: Message
    created: bool


def _message_queryset():
    return (
        Message.objects.select_related("sender", "room", "room__workspace", "workspace")
        .prefetch_related("attachments")
    )


def _lock_room(room_id):
    """Take the per-room write lock used for sequence allocation."""
    return Room.objects.select_for_update().select_related("workspace").get(pk=room_id)


def _allocate(room, *, commit=False):
    """Advance the room's sequence counters. Requires the room lock."""
    room.state_seq += 1
    fields = ["state_seq"]
    if commit:
        room.last_commit_seq += 1
        fields.append("last_commit_seq")
    room.save(update_fields=fields)
    return room.last_commit_seq, room.state_seq


def _broadcast(template, message_id):
    message = _message_queryset().prefetch_related("reactions").filter(pk=message_id).first()
    if message is None:  # pragma: no cover - only reachable if a hard delete races us
        logger.warning("broadcast skipped for missing message", extra={"message_id": message_id})
        return
    html = render_to_string(template, {"message": message})
    payload = {
        "type": "chat.fragment",
        "html": html,
        "seq": message.commit_seq,
        "state_seq": message.room_state_seq,
        "message_id": message.id,
    }
    try:
        async_to_sync(get_channel_layer().group_send)(message.room.group_name, payload)
    except Exception:
        # The row is already committed. A broadcast failure degrades to "the
        # client sees it on next reconnect replay" and must not surface as a
        # write error.
        logger.exception("realtime broadcast failed", extra={"message_id": message.id})


def _broadcast_message_created(message_id):
    _broadcast("chat/partials/message_created.html", message_id)


def _broadcast_message_updated(message_id):
    _broadcast("chat/partials/message_updated.html", message_id)


def redact_messages(*, message_ids):
    """Tombstone messages under per-room locks and fan out updates.

    Used by retention and ``erase_user --purge-messages`` so live clients and
    delivery cursors reconcile the redaction.
    """
    ids = [int(pk) for pk in message_ids]
    if not ids:
        return 0
    room_ids = list(
        Message.objects.filter(pk__in=ids).values_list("room_id", flat=True).distinct()
    )
    total = 0
    for room_id in room_ids:
        total += _redact_room_batch(room_id, ids)
    return total


def _redact_room_batch(room_id, batch_ids):
    from messages.models import Attachment, MessageEdit, MessageReaction

    with transaction.atomic():
        room = _lock_room(room_id)
        rows = list(
            Message.objects.select_for_update()
            .filter(pk__in=batch_ids, room_id=room_id)
            .exclude(status=Message.Status.DELETED)
        )
        if not rows:
            return 0
        for attachment in Attachment.objects.filter(message_id__in=[r.pk for r in rows]):
            attachment.file.delete(save=False)
            attachment.delete()
        MessageEdit.objects.filter(message_id__in=[r.pk for r in rows]).delete()
        MessageReaction.objects.filter(message_id__in=[r.pk for r in rows]).delete()
        broadcast_ids = []
        for message in rows:
            _commit_seq, state_seq = _allocate(room)
            message.body = ""
            message.status = Message.Status.DELETED
            message.room_state_seq = state_seq
            message.updated_at = timezone.now()
            message.save(update_fields=["body", "status", "room_state_seq", "updated_at"])
            broadcast_ids.append(message.pk)
        for message_id in broadcast_ids:
            transaction.on_commit(lambda mid=message_id: _broadcast_message_updated(mid))
        return len(rows)


def normalize_body(body):
    body = (body or "").strip()
    if not body:
        raise ValidationError("Message body is required.")
    if len(body) > settings.MESSAGE_MAX_BODY_CHARS:
        raise ValidationError(
            f"Message body is too large (limit {settings.MESSAGE_MAX_BODY_CHARS} characters)."
        )
    return body


def normalize_emoji(emoji):
    emoji = (emoji or "").strip()
    if not emoji:
        raise ValidationError("emoji is required.")
    if len(emoji) > MAX_EMOJI_CHARS:
        raise ValidationError("emoji is too long.")
    if _ILLEGAL_EMOJI.search(emoji):
        raise ValidationError("emoji contains unsupported characters.")
    return emoji


def normalize_client_message_id(client_message_id):
    client_message_id = (client_message_id or "").strip()
    if not client_message_id:
        raise ValidationError("client_message_id is required.")
    if len(client_message_id) > MAX_CLIENT_MESSAGE_ID_CHARS:
        raise ValidationError("client_message_id is too long.")
    return client_message_id


def _resolve_parent(room, parent_id, *, for_update=False):
    """Validate a thread parent and collapse nesting to a single level.

    Call with ``for_update=True`` under the room write lock so a concurrent
    tombstone cannot win after this check.
    """
    if parent_id in (None, "", 0, "0"):
        return None
    if not flags.enabled("threads"):
        raise ValidationError("Threaded replies are currently disabled.")
    try:
        parent_id = int(parent_id)
    except (TypeError, ValueError) as exc:
        raise ValidationError("parent_id must be an integer.") from exc

    qs = Message.objects.filter(pk=parent_id, room_id=room.id)
    if for_update:
        qs = qs.select_for_update()
    parent = qs.first()
    if parent is None:
        raise ValidationError("The message you replied to is not in this room.")
    if parent.is_tombstone:
        raise ValidationError("You cannot reply to a removed message.")
    # Replying to a reply joins the same thread rather than starting a new one.
    if parent.parent_id:
        root_qs = Message.objects.filter(pk=parent.parent_id, room_id=room.id)
        if for_update:
            root_qs = root_qs.select_for_update()
        root = root_qs.first()
        if root is None or root.is_tombstone:
            raise ValidationError("You cannot reply to a removed message.")
        return root
    return parent


def send_message(
    *,
    room,
    sender,
    body,
    client_message_id,
    parent_id=None,
    attachment_ids=None,
    access=None,
):
    # A message carrying files may have an empty body; one carrying nothing at
    # all may not.
    body = (body or "").strip()
    if body or not attachment_ids:
        body = normalize_body(body)
    elif len(body) > settings.MESSAGE_MAX_BODY_CHARS:  # pragma: no cover - body is ""
        raise ValidationError("Message body is too large.")
    client_message_id = normalize_client_message_id(client_message_id)
    # Fail-fast pre-check; the authoritative check runs under the room lock.
    if not can_send_message(sender, room, access):
        raise PermissionDenied("You cannot send messages to this room.")
    # Cheap shape check only; tombstone/existence re-validated under the lock.
    if parent_id not in (None, "", 0, "0"):
        _resolve_parent(room, parent_id)

    with transaction.atomic():
        locked_room = _lock_room(room.id)
        fresh_access = access_for(sender, locked_room)
        if not can_send_message(sender, locked_room, fresh_access):
            raise PermissionDenied("You cannot send messages to this room.")
        parent = _resolve_parent(locked_room, parent_id, for_update=True)

        existing = Message.objects.filter(
            room_id=locked_room.id,
            sender=sender,
            client_message_id=client_message_id,
        ).first()
        if existing:
            return MessageResult(existing, False)

        commit_seq, state_seq = _allocate(locked_room, commit=True)
        try:
            with transaction.atomic():  # savepoint: keep the outer block usable
                message = Message.objects.create(
                    workspace_id=locked_room.workspace_id,
                    room=locked_room,
                    sender=sender,
                    parent=parent,
                    body=body,
                    client_message_id=client_message_id,
                    commit_seq=commit_seq,
                    room_state_seq=state_seq,
                )
        except IntegrityError:
            # Only reclaim sequences when the conflict is the idempotency key.
            # Any other unique violation (e.g. commit_seq) must surface.
            duplicate = Message.objects.filter(
                room_id=locked_room.id, sender=sender, client_message_id=client_message_id
            ).first()
            if duplicate is None:
                raise
            locked_room.last_commit_seq = max(0, locked_room.last_commit_seq - 1)
            locked_room.state_seq = max(0, locked_room.state_seq - 1)
            locked_room.save(update_fields=["last_commit_seq", "state_seq"])
            return MessageResult(duplicate, False)

        if attachment_ids:
            claim_attachments(
                message=message, uploader=sender, attachment_ids=attachment_ids
            )

        if parent is not None:
            _bump_thread(parent.id, state_seq)

        notified = _fan_out_notifications(message=message, parent=parent)

        transaction.on_commit(lambda: _broadcast_message_created(message.id))
        if parent is not None:
            transaction.on_commit(lambda: _broadcast_message_updated(parent.id))
        if notified:
            transaction.on_commit(lambda: _broadcast_notifications(notified))

        logger.info(
            "message committed",
            extra={
                "room_id": room.id,
                "message_id": message.id,
                "commit_seq": commit_seq,
                "parent_id": parent.id if parent else None,
                "notified": len(notified),
            },
        )
        return MessageResult(message, True)


def _bump_thread(parent_id, state_seq):
    """Keep the thread root's denormalised counters in step with its replies."""
    Message.objects.filter(pk=parent_id).update(
        reply_count=models.F("reply_count") + 1,
        last_reply_at=timezone.now(),
        room_state_seq=state_seq,
    )


def _fan_out_notifications(*, message, parent):
    """Create inbox rows for mentions and thread replies. Returns user ids."""
    recipients = {}

    mentioned, _is_broadcast = resolve_mentions(
        message.body, room=message.room, exclude_user_ids=[message.sender_id]
    )
    for user in mentioned:
        recipients[user.id] = Notification.Kind.MENTION

    if parent is not None and parent.sender_id != message.sender_id:
        recipients.setdefault(parent.sender_id, Notification.Kind.REPLY)

    if not recipients:
        return []

    Notification.objects.bulk_create(
        [
            Notification(
                user_id=user_id,
                workspace_id=message.workspace_id,
                room_id=message.room_id,
                message=message,
                actor_id=message.sender_id,
                kind=kind,
            )
            for user_id, kind in recipients.items()
        ],
        # A re-send of the same client_message_id must not double-notify.
        ignore_conflicts=True,
    )
    return list(recipients)


def _broadcast_notifications(user_ids):
    """Nudge each recipient's open sessions to refresh their inbox badge."""
    layer = get_channel_layer()
    if layer is None:  # pragma: no cover
        return
    for user_id in user_ids:
        try:
            async_to_sync(layer.group_send)(
                user_group_name(user_id), {"type": "inbox.changed"}
            )
        except Exception:
            logger.exception("notification broadcast failed", extra={"user_id": user_id})


def user_group_name(user_id):
    return f"user_{user_id}"


def unread_notification_count(user):
    return Notification.objects.filter(user=user, read_at__isnull=True).count()


def mark_notifications_read(*, user, notification_ids=None, room=None):
    """Mark the user's notifications read, optionally scoped."""
    qs = Notification.objects.filter(user=user, read_at__isnull=True)
    if notification_ids is not None:
        qs = qs.filter(pk__in=list(notification_ids))
    if room is not None:
        qs = qs.filter(room=room)
    return qs.update(read_at=timezone.now())


def set_pinned(*, actor, message, pinned, access=None):
    """Pin or unpin a message. Pins are room-wide, so they are moderator-only."""
    access = access_for(actor, message.room) if access is None else access
    if not can_moderate_room(actor, message.room, access):
        raise PermissionDenied("Only moderators can pin messages in this room.")
    if pinned and message.is_tombstone:
        raise ValidationError("You cannot pin a removed message.")

    with transaction.atomic():
        locked_room = _lock_room(message.room_id)
        fresh_access = access_for(actor, locked_room)
        if not can_moderate_room(actor, locked_room, fresh_access):
            raise PermissionDenied("Only moderators can pin messages in this room.")
        _commit_seq, state_seq = _allocate(locked_room)
        locked = Message.objects.select_for_update().get(pk=message.pk)
        if bool(locked.pinned_at) == bool(pinned):
            return locked
        locked.pinned_at = timezone.now() if pinned else None
        locked.pinned_by = actor if pinned else None
        locked.room_state_seq = state_seq
        locked.save(update_fields=["pinned_at", "pinned_by", "room_state_seq"])
        transaction.on_commit(lambda: _broadcast_message_updated(locked.id))
        audit.record(
            action=(
                AuditEvent.Action.MESSAGE_PINNED if pinned else AuditEvent.Action.MESSAGE_UNPINNED
            ),
            actor=actor,
            workspace=locked.workspace,
            target=locked,
            target_label=f"{locked.room.name} #{locked.commit_seq}",
        )
        return locked


def pinned_messages(*, user, room, access=None, limit=50):
    access = access_for(user, room) if access is None else access
    if not can_view_room(user, room, access):
        raise PermissionDenied("You cannot view this room.")
    return list(
        _message_queryset()
        .prefetch_related("reactions")
        .filter(room=room, pinned_at__isnull=False)
        .exclude(status__in=Message.TOMBSTONE_STATUSES)
        .order_by("-pinned_at")[:limit]
    )


THREAD_REPLY_LIMIT = 200


def thread_replies(*, user, room, parent_id, access=None, limit=THREAD_REPLY_LIMIT):
    """Ordered replies for one thread, authorization-checked.

    Bounded: a long-running thread must not render an unbounded panel, so the
    window is the *newest* replies - the ones a reader opening a thread is
    actually looking for. Returns ``(root, replies, truncated)``.
    """
    access = access_for(user, room) if access is None else access
    if not can_view_room(user, room, access):
        raise PermissionDenied("You cannot view this room.")
    parent = Message.objects.filter(pk=parent_id, room=room).first()
    if parent is None:
        raise ValidationError("That thread is not in this room.")

    root_id = parent.parent_id or parent.id
    root = _message_queryset().prefetch_related("reactions").filter(pk=root_id).first()
    total_replies = Message.objects.filter(parent_id=root_id).count()
    newest_ids = list(
        Message.objects.filter(parent_id=root_id)
        .order_by("-commit_seq")
        .values_list("pk", flat=True)[:limit]
    )
    replies = list(
        _message_queryset()
        .prefetch_related("reactions")
        .filter(pk__in=newest_ids)
        .order_by("commit_seq")
    )
    truncated = total_replies > len(replies)
    return root, replies, truncated


def _editable_or_raise(message):
    if message.is_tombstone:
        raise ValidationError("This message has been removed.")


def _notifications_for_new_mentions(*, message, previous_body, parent):
    """Notify only users newly mentioned relative to ``previous_body``."""
    previous_users, _ = resolve_mentions(
        previous_body, room=message.room, exclude_user_ids=[message.sender_id]
    )
    previous_ids = {user.id for user in previous_users}
    mentioned, _is_broadcast = resolve_mentions(
        message.body, room=message.room, exclude_user_ids=[message.sender_id]
    )
    recipients = {
        user.id: Notification.Kind.MENTION
        for user in mentioned
        if user.id not in previous_ids
    }
    if parent is not None and parent.sender_id != message.sender_id:
        # Reply notifications are created on first reply only; edits do not re-ping.
        pass
    if not recipients:
        return []
    Notification.objects.bulk_create(
        [
            Notification(
                user_id=user_id,
                workspace_id=message.workspace_id,
                room_id=message.room_id,
                message=message,
                actor_id=message.sender_id,
                kind=kind,
            )
            for user_id, kind in recipients.items()
        ],
        ignore_conflicts=True,
    )
    return list(recipients)


def edit_message(*, actor, message, body, access=None):
    """Only the author may rewrite their own text, and only inside the window.

    Moderators intentionally cannot edit someone else's words - they redact via
    :func:`delete_message` / :func:`moderate_message`, which leaves a tombstone
    rather than silently putting words in another person's mouth.
    """
    body = normalize_body(body)
    access = access_for(actor, message.room) if access is None else access
    if not can_view_room(actor, message.room, access):
        raise PermissionDenied("You cannot view this room.")
    if message.sender_id != actor.id:
        raise PermissionDenied("You can only edit your own messages.")
    if not can_send_message(actor, message.room, access):
        raise PermissionDenied("You cannot post in this room.")
    _editable_or_raise(message)

    window = settings.MESSAGE_EDIT_WINDOW_SECONDS
    if window and (timezone.now() - message.created_at).total_seconds() > window:
        raise PermissionDenied("The edit window for this message has closed.")

    with transaction.atomic():
        locked_room = _lock_room(message.room_id)
        fresh_access = access_for(actor, locked_room)
        if not can_view_room(actor, locked_room, fresh_access):
            raise PermissionDenied("You cannot view this room.")
        if not can_send_message(actor, locked_room, fresh_access):
            raise PermissionDenied("You cannot post in this room.")
        _commit_seq, state_seq = _allocate(locked_room)
        locked = Message.objects.select_for_update().get(pk=message.pk)
        _editable_or_raise(locked)
        if locked.body == body:
            return locked
        previous_body = locked.body
        MessageEdit.objects.create(
            message=locked,
            actor=actor,
            previous_body=previous_body,
            new_body=body,
        )
        locked.body = body
        locked.status = Message.Status.EDITED
        locked.edited_at = timezone.now()
        locked.room_state_seq = state_seq
        locked.save(update_fields=["body", "status", "edited_at", "room_state_seq"])
        notified = _notifications_for_new_mentions(
            message=locked, previous_body=previous_body, parent=locked.parent
        )
        transaction.on_commit(lambda: _broadcast_message_updated(locked.id))
        if notified:
            transaction.on_commit(lambda: _broadcast_notifications(notified))
        logger.info("message edited", extra={"message_id": locked.id, "actor_id": actor.id})
        return locked


def delete_message(*, actor, message, access=None):
    access = access_for(actor, message.room) if access is None else access
    if not can_view_room(actor, message.room, access):
        raise PermissionDenied("You cannot view this room.")

    is_author = message.sender_id == actor.id
    is_moderator = can_moderate_room(actor, message.room, access)
    if not is_author and not is_moderator:
        raise PermissionDenied("You cannot delete this message.")
    if is_author and not is_moderator and not can_send_message(actor, message.room, access):
        raise PermissionDenied("You cannot modify messages in this room.")

    target_status = (
        Message.Status.SOFT_DELETED if is_author else Message.Status.DELETED
    )
    return _tombstone(actor=actor, message=message, status=target_status)


def moderate_message(*, actor, message, status=None, access=None):
    """Hide or remove someone else's message as a moderator."""
    status = status or Message.Status.HIDDEN
    if status not in {Message.Status.HIDDEN, Message.Status.DELETED}:
        raise ValidationError("Unsupported moderation status.")
    access = access_for(actor, message.room) if access is None else access
    if not can_moderate_room(actor, message.room, access):
        raise PermissionDenied("You cannot moderate this room.")
    return _tombstone(actor=actor, message=message, status=status)


def _tombstone(*, actor, message, status):
    with transaction.atomic():
        locked_room = _lock_room(message.room_id)
        fresh_access = access_for(actor, locked_room)
        is_author = message.sender_id == actor.id
        is_moderator = can_moderate_room(actor, locked_room, fresh_access)
        if not is_author and not is_moderator:
            raise PermissionDenied("You cannot delete this message.")
        if is_author and not is_moderator and not can_send_message(actor, locked_room, fresh_access):
            raise PermissionDenied("You cannot modify messages in this room.")
        _commit_seq, state_seq = _allocate(locked_room)
        locked = Message.objects.select_for_update().get(pk=message.pk)
        if locked.is_tombstone and locked.status == status:
            return locked
        # Preserve the pre-redaction text in the edit trail for compliance
        # review, then clear it from the row every reader can see.
        if locked.body:
            MessageEdit.objects.create(
                message=locked,
                actor=actor,
                previous_body=locked.body,
                new_body="",
            )
        locked.status = status
        locked.body = ""
        locked.room_state_seq = state_seq
        locked.save(update_fields=["status", "body", "room_state_seq"])
        transaction.on_commit(lambda: _broadcast_message_updated(locked.id))
        logger.info(
            "message tombstoned",
            extra={"message_id": locked.id, "actor_id": actor.id, "status": status},
        )
        if status != Message.Status.SOFT_DELETED:
            audit.record(
                action=AuditEvent.Action.MESSAGE_MODERATED,
                actor=actor,
                workspace=locked.workspace,
                target=locked,
                target_label=f"{locked.room.name} #{locked.commit_seq}",
                metadata={"status": status, "author_id": locked.sender_id},
            )
        return locked


def toggle_reaction(*, actor, message, emoji, access=None):
    emoji = normalize_emoji(emoji)
    access = access_for(actor, message.room) if access is None else access
    if not can_send_message(actor, message.room, access):
        raise PermissionDenied("You cannot react in this room.")
    if message.is_tombstone:
        raise ValidationError("This message has been removed.")

    with transaction.atomic():
        locked_room = _lock_room(message.room_id)
        fresh_access = access_for(actor, locked_room)
        if not can_send_message(actor, locked_room, fresh_access):
            raise PermissionDenied("You cannot react in this room.")
        _commit_seq, state_seq = _allocate(locked_room)
        locked = Message.objects.select_for_update().get(pk=message.pk)
        if locked.is_tombstone:
            raise ValidationError("This message has been removed.")
        reaction, created = MessageReaction.objects.get_or_create(
            message=locked, user=actor, emoji=emoji
        )
        if not created:
            reaction.delete()
        locked.room_state_seq = state_seq
        locked.save(update_fields=["room_state_seq"])
        transaction.on_commit(lambda: _broadcast_message_updated(locked.id))
        return created


def replay_for_cursor(*, user, room, session_key, client_claimed_seq=None, limit=None, access=None):
    """Return the newest window of rows this session has not confirmed seeing.

    ``client_claimed_seq=None`` means "no claim, trust the server cursor".
    A claim of ``0`` is a real statement - "I have nothing" - and is honoured,
    which is why it is distinct from ``None``.

    A client that claims a *lower* cursor than the server recorded wins (it may
    have lost local state); a client that claims a *higher* one is ignored, so a
    forged cursor can never be used to skip the authorization-checked window.
    """
    access = access_for(user, room) if access is None else access
    if not can_view_room(user, room, access):
        raise PermissionDenied("You cannot view this room.")

    limit = limit or settings.MESSAGE_REPLAY_LIMIT
    cursor, _ = DeliveryCursor.objects.get_or_create(user=user, room=room, session_key=session_key)

    lower_bound = cursor.last_delivered_seq
    if client_claimed_seq is not None:
        try:
            claimed = max(0, int(client_claimed_seq))
        except (TypeError, ValueError):
            # Garbage claims are ignored; the server cursor remains authoritative.
            claimed = None
        if claimed is not None:
            lower_bound = min(lower_bound, claimed)

    # Drain dirty state for already-delivered commits before new commits so a
    # commit page's room_state_seq cannot leap the state watermark past unread
    # edits. Each page is one stream only; watermarks stay contiguous.
    state_rows = list(
        Message.objects.filter(
            room=room,
            room_state_seq__gt=cursor.last_state_seq,
            commit_seq__lte=lower_bound,
        )
        .order_by("room_state_seq")
        .values_list("pk", "room_state_seq")[:limit]
    )
    if state_rows:
        state_ids = [pk for pk, _seq in state_rows]
        state_highwater = state_rows[-1][1]
        messages = list(
            _message_queryset()
            .prefetch_related("reactions")
            .filter(pk__in=state_ids)
            .order_by("commit_seq")
        )
        more_state = len(state_ids) == limit
        more_commits = Message.objects.filter(room=room, commit_seq__gt=lower_bound).exists()
        return messages, cursor, more_commits, more_state, lower_bound, 0, state_highwater

    commit_rows = list(
        Message.objects.filter(room=room, commit_seq__gt=lower_bound)
        .order_by("commit_seq")
        .values_list("pk", "commit_seq", "room_state_seq")[:limit]
    )
    commit_ids = [pk for pk, _commit, _state in commit_rows]
    commit_highwater = commit_rows[-1][1] if commit_rows else 0
    # Safe: no pending dirty state below lower_bound, so advancing state with
    # the delivered commits cannot skip an unread edit.
    state_highwater = commit_rows[-1][2] if commit_rows else 0
    messages = list(
        _message_queryset()
        .prefetch_related("reactions")
        .filter(pk__in=commit_ids)
        .order_by("commit_seq")
    )
    more_commits = len(commit_ids) == limit
    return messages, cursor, more_commits, False, lower_bound, commit_highwater, state_highwater


def record_delivered(*, user, room, session_key, seq, state_seq):
    cursor, _ = DeliveryCursor.objects.get_or_create(user=user, room=room, session_key=session_key)
    # Monotonic in the database, so concurrent frames on the same session cannot
    # move the cursor backwards through a lost update. Used by ordered replay.
    DeliveryCursor.objects.filter(pk=cursor.pk).update(
        last_delivered_seq=Greatest("last_delivered_seq", models.Value(int(seq or 0))),
        last_state_seq=Greatest("last_state_seq", models.Value(int(state_seq or 0))),
        updated_at=timezone.now(),
    )
    cursor.refresh_from_db()
    return cursor


def record_delivered_live(*, user, room, session_key, seq):
    """Advance the commit watermark for a live fragment, contiguously only.

    Does not touch ``last_state_seq``: live fan-out can drop or reorder under
    channel capacity, and Greatest(state) would skip missed edits forever.
    State catch-up remains the ordered replay path.
    """
    cursor, _ = DeliveryCursor.objects.get_or_create(user=user, room=room, session_key=session_key)
    seq = int(seq or 0)
    if seq != cursor.last_delivered_seq + 1:
        return cursor
    DeliveryCursor.objects.filter(pk=cursor.pk).update(
        last_delivered_seq=seq,
        updated_at=timezone.now(),
    )
    cursor.refresh_from_db()
    return cursor


def record_ack(*, user, room, session_key, seq):
    cursor, _ = DeliveryCursor.objects.get_or_create(user=user, room=room, session_key=session_key)
    DeliveryCursor.objects.filter(pk=cursor.pk).update(
        last_acked_seq=Greatest("last_acked_seq", models.Value(int(seq or 0))),
        updated_at=timezone.now(),
    )
    cursor.refresh_from_db()
    return cursor


def mark_read(*, user, room, seq):
    obj, _ = LastRead.objects.get_or_create(user=user, room=room)
    LastRead.objects.filter(pk=obj.pk).update(
        last_read_seq=Greatest("last_read_seq", models.Value(int(seq or 0))),
        updated_at=timezone.now(),
    )
    obj.refresh_from_db()
    return obj


def purge_stale_delivery_cursors(*, older_than_days=None):
    """Delivery cursors are per-session and would otherwise grow forever."""
    older_than_days = older_than_days or settings.DELIVERY_CURSOR_RETENTION_DAYS
    cutoff = timezone.now() - timedelta(days=older_than_days)
    deleted, _ = DeliveryCursor.objects.filter(updated_at__lt=cutoff).delete()
    return deleted
