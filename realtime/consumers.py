"""Room WebSocket consumer.

Contract with the client:

* every inbound frame is JSON with a ``type`` and an optional ``payload``;
* every outbound frame is an HTML fragment carrying its own ``hx-swap-oob``
  target, so the client never has to interpret application state;
* no inbound frame can terminate the socket. Bad input produces an error
  fragment and the connection stays up, because a dropped socket costs the
  user their unsent composer state.
"""

import json
import logging
import time
import uuid

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.template.loader import render_to_string

from messages.models import DeliveryCursor, Message
from messages.services import (
    THREAD_REPLY_LIMIT,
    delete_message,
    edit_message,
    mark_notifications_read,
    mark_read,
    record_ack,
    record_delivered,
    record_delivered_live,
    replay_for_cursor,
    send_message,
    set_pinned,
    thread_replies,
    toggle_reaction,
    unread_notification_count,
    user_group_name,
)
from realtime import presence
from rooms.models import Room
from rooms.policies import access_for, can_send_message, can_view_room

logger = logging.getLogger("pulseroom.realtime")

CLOSE_UNAUTHENTICATED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_RATE_LIMITED = 4429

# How long a resolved RoomAccess may be trusted before it is re-read. Bounds the
# window in which a revoked member keeps receiving fragments.
ACCESS_TTL_SECONDS = 30


class RateLimiter:
    """Fixed-window counter, one instance per connection."""

    def __init__(self, limit, window_seconds):
        self.limit = limit
        self.window = window_seconds
        self._window_start = 0.0
        self._count = 0

    def allow(self, now=None):
        now = time.monotonic() if now is None else now
        if now - self._window_start >= self.window:
            self._window_start = now
            self._count = 0
        self._count += 1
        return self._count <= self.limit

    @property
    def breached_hard_limit(self):
        # Sustained abuse well past the limit: stop spending CPU on the socket.
        return self._count > self.limit * 5


def _as_list(value):
    """Form serialisation collapses a single repeated field to a scalar."""
    if value in (None, "", []):
        return []
    if isinstance(value, list | tuple):
        return [item for item in value if item not in (None, "")]
    return [value]


def _coerce_seq(value, field="seq"):
    """Sequence numbers arrive from an untrusted client."""
    if value in (None, ""):
        return 0
    try:
        seq = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{field} must be an integer.") from exc
    if seq < 0:
        raise ValidationError(f"{field} must not be negative.")
    return seq


class RoomConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.user = self.scope["user"]
        self.access = None
        self._access_checked_at = 0.0
        self._presence_version = 0
        self.rate_limiter = RateLimiter(
            settings.REALTIME_RATE_LIMIT_EVENTS,
            settings.REALTIME_RATE_LIMIT_WINDOW_SECONDS,
        )

        if not self.user.is_authenticated:
            await self.close(code=CLOSE_UNAUTHENTICATED)
            return

        self.workspace_id = self.scope["url_route"]["kwargs"]["workspace_id"]
        self.room_id = self.scope["url_route"]["kwargs"]["room_id"]
        self.session_key = await self._ensure_session_key()
        self.room = await self._get_authorized_room()
        if not self.room:
            await self.close(code=CLOSE_FORBIDDEN)
            return

        await self.channel_layer.group_add(self.room.group_name, self.channel_name)
        # A per-user group so inbox changes raised anywhere in the workspace
        # reach every session this person has open.
        await self.channel_layer.group_add(user_group_name(self.user.id), self.channel_name)
        await self.accept()
        logger.info(
            "websocket connected",
            extra={"room_id": self.room.id, "user_id": self.user.id},
        )
        await self._send_notice("Connected")
        # Ensure a cursor row exists for this session before the client catch-up
        # frame arrives. Catch-up itself is client-driven so we do not double-replay.
        await database_sync_to_async(DeliveryCursor.objects.get_or_create)(
            user=self.user, room=self.room, session_key=self.session_key
        )
        await self._announce_presence(joined=True)
        await self._send_inbox_badge()

    async def disconnect(self, code):
        room = getattr(self, "room", None)
        if room is None:
            return
        await self._announce_presence(joined=False)
        await self.channel_layer.group_discard(room.group_name, self.channel_name)
        if getattr(self.user, "id", None):
            await self.channel_layer.group_discard(
                user_group_name(self.user.id), self.channel_name
            )

    async def receive(self, text_data=None, bytes_data=None):
        if bytes_data is not None:
            await self._send_error("Binary frames are not supported.")
            return
        if text_data is None:
            return
        if len(text_data) > settings.REALTIME_MAX_FRAME_BYTES:
            await self._send_error("That frame is too large.")
            return
        if not self.rate_limiter.allow():
            if self.rate_limiter.breached_hard_limit:
                logger.warning(
                    "websocket rate limit breached",
                    extra={"room_id": self.room.id, "user_id": self.user.id},
                )
                await self.close(code=CLOSE_RATE_LIMITED)
                return
            await self._send_error("You are sending events too quickly.")
            return

        try:
            data = json.loads(text_data or "{}")
        except json.JSONDecodeError:
            await self._send_error("Malformed JSON frame.")
            return
        if not isinstance(data, dict):
            await self._send_error("Frame must be a JSON object.")
            return

        payload = data.get("payload")
        if not isinstance(payload, dict):
            payload = data
        event_type = data.get("type") or ("message.send" if data.get("body") else "")

        handlers = {
            "message.send": lambda: self._handle_send(data, payload),
            "message.edit": lambda: self._handle_edit(payload),
            "message.delete": lambda: self._handle_delete(payload),
            "message.react": lambda: self._handle_reaction(payload),
            "message.pin": lambda: self._handle_pin(payload, True),
            "message.unpin": lambda: self._handle_pin(payload, False),
            "client.ack": lambda: self._handle_ack(payload),
            "read.update": lambda: self._handle_read(payload),
            "reconnect.catchup": lambda: self._handle_catchup(payload),
            "typing.start": lambda: self._handle_typing(True),
            "typing.stop": lambda: self._handle_typing(False),
            "presence.heartbeat": lambda: self._handle_heartbeat(),
            "thread.open": lambda: self._handle_thread_open(payload),
            "thread.close": lambda: self._handle_thread_close(),
            "inbox.read": lambda: self._handle_inbox_read(payload),
            "room.ping": lambda: self._send_notice("Live"),
        }
        handler = handlers.get(event_type)
        # Any room-scoped event re-checks access (TTL-cached). Mutating events
        # always force a fresh read so archive/mute/suspend cannot race a write.
        room_scoped = event_type in {
            "message.send",
            "message.edit",
            "message.delete",
            "message.react",
            "message.pin",
            "message.unpin",
            "client.ack",
            "read.update",
            "reconnect.catchup",
            "typing.start",
            "typing.stop",
            "presence.heartbeat",
            "thread.open",
            "thread.close",
            "inbox.read",
            "room.ping",
        }
        mutating = event_type in {
            "message.send",
            "message.edit",
            "message.delete",
            "message.react",
            "message.pin",
            "message.unpin",
        }

        try:
            if handler is not None:
                if room_scoped:
                    allowed = (
                        await self._refresh_access()
                        if mutating
                        else await self._still_authorized()
                    )
                    if not allowed:
                        await self.close(code=CLOSE_FORBIDDEN)
                        return
                await handler()
            else:
                await self._send_error("Unsupported event type.")
        except ValidationError as exc:
            client_id = (payload or {}).get("client_message_id") or data.get("client_message_id")
            await self._send_error("; ".join(exc.messages), client_message_id=client_id)
        except PermissionDenied as exc:
            client_id = (payload or {}).get("client_message_id") or data.get("client_message_id")
            await self._send_error(
                str(exc) or "You are not allowed to do that.",
                client_message_id=client_id,
            )
        except Message.DoesNotExist:
            client_id = (payload or {}).get("client_message_id") or data.get("client_message_id")
            await self._send_error(
                "That message is no longer available.", client_message_id=client_id
            )
        except Exception:
            # Never re-raise: an unhandled error must not take the socket - and
            # everyone else's unsent composer state - down with it.
            logger.exception(
                "unhandled websocket event",
                extra={
                    "room_id": getattr(getattr(self, "room", None), "id", None),
                    "user_id": getattr(self.user, "id", None),
                    "event_type": event_type,
                },
            )
            client_id = (payload or {}).get("client_message_id") or data.get("client_message_id")
            await self._send_error(
                "The room could not process that event.", client_message_id=client_id
            )

    async def chat_fragment(self, event):
        if not await self._still_authorized():
            logger.info(
                "closing socket after access revocation",
                extra={"room_id": self.room.id, "user_id": self.user.id},
            )
            await self.close(code=CLOSE_FORBIDDEN)
            return
        await self.send(text_data=event["html"])
        # Advance only the commit watermark, and only when contiguous. Live
        # group_send is unordered under channel-capacity drops: Greatest() on
        # state_seq would leap past a missed edit, and Greatest() on a gapped
        # commit_seq would skip the hole forever. State catch-up stays ordered
        # via replay_for_cursor; commit gaps are filled by client catch-up.
        await self._record_delivered_live(event.get("seq", 0))

    async def typing_changed(self, event):
        if not await self._still_authorized():
            await self.close(code=CLOSE_FORBIDDEN)
            return
        names = await database_sync_to_async(presence.typing_users)(
            self.room.id, self.user.id
        )
        html = await database_sync_to_async(render_to_string)(
            "chat/partials/typing.html", {"names": names}
        )
        await self.send(text_data=html)

    async def presence_changed(self, event):
        if not await self._still_authorized():
            await self.close(code=CLOSE_FORBIDDEN)
            return
        version = int(event.get("version") or 0)
        if version and self._presence_version and version < self._presence_version:
            # An older snapshot lost the race; keep the newer roster.
            return
        if version:
            self._presence_version = version
        await self.send(text_data=event["html"])

    async def inbox_changed(self, event):
        await self._send_inbox_badge()

    async def room_state_changed(self, event):
        if not await self._still_authorized():
            await self.close(code=CLOSE_FORBIDDEN)
            return
        await self.send(text_data=event["html"])
        # Force the next mutate to re-read room/workspace state.
        self._access_checked_at = 0.0

    # --- handlers ------------------------------------------------------------

    async def _handle_send(self, data, payload):
        raw_id = data.get("client_message_id") or payload.get("client_message_id")
        if raw_id in (None, ""):
            raise ValidationError("client_message_id is required.")
        client_message_id = str(raw_id)
        body = payload.get("body") or payload.get("message") or ""
        if not isinstance(body, str):
            raise ValidationError("body must be a string.")
        result = await database_sync_to_async(send_message)(
            room=self.room,
            sender=self.user,
            body=body,
            client_message_id=client_message_id,
            parent_id=payload.get("parent_id") or None,
            attachment_ids=_as_list(payload.get("attachment_ids")),
        )
        if not result.created:
            await self._send_notice("Already sent", client_message_id=client_message_id)
        else:
            # Settle the composer via a correlated ack. The room group_send (in
            # send_message on_commit) delivers the fragment to every socket,
            # including this one — avoid a second local echo.
            await self._send_notice("Sent", client_message_id=client_message_id)
        # Sending ends a typing burst; leaving the flag set would keep the
        # indicator up for the full TTL after the message already landed.
        await self._handle_typing(False)

    async def _handle_edit(self, payload):
        message = await self._get_message(payload.get("message_id"))
        body = payload.get("body", "")
        if not isinstance(body, str):
            raise ValidationError("body must be a string.")
        await database_sync_to_async(edit_message)(actor=self.user, message=message, body=body)

    async def _handle_delete(self, payload):
        message = await self._get_message(payload.get("message_id"))
        await database_sync_to_async(delete_message)(actor=self.user, message=message)

    async def _handle_reaction(self, payload):
        message = await self._get_message(payload.get("message_id"))
        emoji = payload.get("emoji", "+1")
        if not isinstance(emoji, str):
            raise ValidationError("emoji must be a string.")
        await database_sync_to_async(toggle_reaction)(
            actor=self.user, message=message, emoji=emoji
        )

    async def _handle_pin(self, payload, pinned):
        message = await self._get_message(payload.get("message_id"))
        await database_sync_to_async(set_pinned)(
            actor=self.user, message=message, pinned=pinned
        )

    async def _handle_ack(self, payload):
        seq = _coerce_seq(payload.get("seq") or payload.get("last_delivered_seq"))
        await database_sync_to_async(record_ack)(
            user=self.user, room=self.room, session_key=self.session_key, seq=seq
        )

    async def _handle_read(self, payload):
        seq = _coerce_seq(payload.get("seq"))
        await database_sync_to_async(mark_read)(user=self.user, room=self.room, seq=seq)

    async def _handle_catchup(self, payload):
        seq = _coerce_seq(payload.get("last_seen_seq"), field="last_seen_seq")
        await self._send_replay(client_claimed_seq=seq)

    async def _handle_typing(self, typing):
        """Record the flag centrally, then let each peer render its own view.

        The indicator must exclude the reader themselves, so the fan-out carries
        no HTML - every consumer re-reads the (tiny, cached) roster instead.
        """
        await database_sync_to_async(presence.set_typing)(
            self.room.id, self.user.id, self.user.get_username(), typing
        )
        await self.channel_layer.group_send(
            self.room.group_name, {"type": "typing.changed"}
        )

    async def _handle_heartbeat(self):
        changed = await database_sync_to_async(presence.touch)(
            self.room.id,
            self.user.id,
            self.user.get_username(),
            connection_id=self.channel_name,
        )
        # touch() prunes expired peers and compares against the last announced
        # roster, so a silent TTL expiry still produces an offline fragment.
        if changed:
            await self._broadcast_presence()

    async def _handle_thread_open(self, payload):
        parent_id = _coerce_seq(payload.get("message_id"), field="message_id")
        if not parent_id:
            raise ValidationError("message_id is required.")
        reply_limit = THREAD_REPLY_LIMIT
        root, replies, truncated = await database_sync_to_async(thread_replies)(
            user=self.user,
            room=self.room,
            parent_id=parent_id,
            limit=reply_limit,
        )
        can_send = await database_sync_to_async(can_send_message)(
            self.user, self.room, self.access
        )
        html = await database_sync_to_async(render_to_string)(
            "chat/partials/thread_panel.html",
            {
                "root": root,
                "replies": replies,
                "open": True,
                "truncated": truncated,
                "reply_limit": reply_limit,
                "can_send": can_send,
            },
        )
        await self.send(text_data=html)

    async def _handle_thread_close(self):
        html = await database_sync_to_async(render_to_string)(
            "chat/partials/thread_panel.html", {"open": False}
        )
        await self.send(text_data=html)

    async def _handle_inbox_read(self, payload):
        scope = payload.get("scope")
        room = self.room if scope == "room" else None
        await database_sync_to_async(mark_notifications_read)(user=self.user, room=room)
        await self._send_inbox_badge()

    # --- outbound ------------------------------------------------------------

    async def _send_replay(self, client_claimed_seq):
        # Drain ascending commit then state pages. Watermarks advance only over
        # the contiguous prefix of each stream so a full page cannot skip rows.
        # Cap pages per request so a huge backlog cannot stall the event loop;
        # the client continues via data-catchup="more".
        claimed = client_claimed_seq
        for _ in range(40):
            (
                messages,
                _cursor,
                more_commits,
                more_state,
                lower_bound,
                commit_highwater,
                state_highwater,
            ) = await database_sync_to_async(replay_for_cursor)(
                user=self.user,
                room=self.room,
                session_key=self.session_key,
                client_claimed_seq=claimed,
            )
            if not messages:
                await self._send_notice("Caught up", catchup="done")
                return
            html = await database_sync_to_async(render_to_string)(
                "chat/partials/replay.html",
                {"messages": messages, "commit_lower_bound": lower_bound},
            )
            await self.send(text_data=html)
            await self._record_delivered(commit_highwater, state_highwater)
            if not more_commits and not more_state:
                await self._send_notice("Caught up", catchup="done")
                return
            # Further pages trust the advanced server cursor only.
            claimed = None
        await self._send_notice("Catching up…", catchup="more")

    async def _announce_presence(self, joined):
        if joined:
            await database_sync_to_async(presence.touch)(
                self.room.id,
                self.user.id,
                self.user.get_username(),
                connection_id=self.channel_name,
            )
        else:
            await database_sync_to_async(presence.leave)(
                self.room.id, self.user.id, connection_id=self.channel_name
            )
        await self._broadcast_presence()

    async def _broadcast_presence(self):
        names, version = await database_sync_to_async(presence.mark_announced)(self.room.id)
        html = await database_sync_to_async(render_to_string)(
            "chat/partials/presence.html", {"names": names}
        )
        # Identical for every recipient, so it is rendered once and fanned out.
        await self.channel_layer.group_send(
            self.room.group_name,
            {"type": "presence.changed", "html": html, "version": version},
        )

    async def _send_inbox_badge(self):
        count = await database_sync_to_async(unread_notification_count)(self.user)
        html = await database_sync_to_async(render_to_string)(
            "chat/partials/inbox_badge.html", {"unread_notifications": count}
        )
        await self.send(text_data=html)

    async def _render_notice(self, message, kind, client_message_id=None, catchup=None):
        return await database_sync_to_async(render_to_string)(
            "chat/partials/notice.html",
            {
                "message": message,
                "kind": kind,
                "client_message_id": client_message_id or "",
                "catchup": catchup or "",
            },
        )

    async def _send_notice(self, message, client_message_id=None, catchup=None):
        await self.send(
            text_data=await self._render_notice(
                message,
                "notice",
                client_message_id=client_message_id,
                catchup=catchup,
            )
        )

    async def _send_error(self, message, client_message_id=None):
        await self.send(
            text_data=await self._render_notice(
                message, "error", client_message_id=client_message_id
            )
        )

    async def _record_delivered(self, seq, state_seq):
        await database_sync_to_async(record_delivered)(
            user=self.user,
            room=self.room,
            session_key=self.session_key,
            seq=int(seq or 0),
            state_seq=int(state_seq or 0),
        )

    async def _record_delivered_live(self, seq):
        await database_sync_to_async(record_delivered_live)(
            user=self.user,
            room=self.room,
            session_key=self.session_key,
            seq=int(seq or 0),
        )

    # --- authorization -------------------------------------------------------

    async def _still_authorized(self):
        if time.monotonic() - self._access_checked_at < ACCESS_TTL_SECONDS:
            return True
        allowed = await self._refresh_access()
        return allowed

    @database_sync_to_async
    def _refresh_access(self):
        room = Room.objects.select_related("workspace").filter(pk=self.room.id).first()
        if room is None:
            return False
        self.room = room
        self.access = access_for(self.user, room)
        self._access_checked_at = time.monotonic()
        return can_view_room(self.user, room, self.access)

    @database_sync_to_async
    def _ensure_session_key(self):
        session = self.scope.get("session")
        if session is None:
            # No session middleware in the stack (e.g. a token-authenticated
            # scope): fall back to a per-connection cursor identity.
            return f"anon-{uuid.uuid4().hex}"
        if not session.session_key:
            session.save()
        return session.session_key

    @database_sync_to_async
    def _get_authorized_room(self):
        room = (
            Room.objects.select_related("workspace")
            .filter(pk=self.room_id, workspace_id=self.workspace_id)
            .first()
        )
        if room is None:
            return None
        access = access_for(self.user, room)
        if not can_view_room(self.user, room, access):
            return None
        self.access = access
        self._access_checked_at = time.monotonic()
        return room

    @database_sync_to_async
    def _get_message(self, message_id):
        try:
            message_id = int(message_id)
        except (TypeError, ValueError) as exc:
            raise ValidationError("message_id must be an integer.") from exc
        return Message.objects.select_related("room", "room__workspace", "workspace", "sender").get(
            pk=message_id, room=self.room
        )
