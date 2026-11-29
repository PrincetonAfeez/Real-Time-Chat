"""Realtime layer: the room consumer, presence bookkeeping, and rate limiting.

Consumer tests drive :class:`RoomConsumer` through a real
``WebsocketCommunicator``, so the assertions cover the actual frame contract -
including the rule that no inbound frame may terminate the socket.
"""

import json

import pytest
from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.db import SessionStore

from conftest import Fixtures, add_to_room, make_user
from messages.models import DeliveryCursor, Message, Notification
from messages.services import send_message
from realtime import presence
from realtime.consumers import (
    CLOSE_FORBIDDEN,
    CLOSE_RATE_LIMITED,
    CLOSE_UNAUTHENTICATED,
    RateLimiter,
    RoomConsumer,
    _as_list,
    _coerce_seq,
)
from realtime.routing import websocket_urlpatterns
from rooms.models import Room, RoomMembership

# `transaction=True` is required, not stylistic: the consumer does its ORM work
# in a thread executor, which opens its own connection and therefore cannot see
# data held in an uncommitted test transaction. It also lets `on_commit`
# broadcast hooks actually fire.
pytestmark = pytest.mark.django_db(transaction=True)


# --- pure helpers ---------------------------------------------------------------


class TestRateLimiter:
    def test_allows_up_to_the_limit(self):
        limiter = RateLimiter(limit=3, window_seconds=10)
        assert [limiter.allow(now=0) for _ in range(3)] == [True, True, True]
        assert not limiter.allow(now=0)

    def test_window_resets(self):
        limiter = RateLimiter(limit=1, window_seconds=10)
        assert limiter.allow(now=0)
        assert not limiter.allow(now=5)
        assert limiter.allow(now=11)

    def test_hard_limit_needs_sustained_abuse(self):
        limiter = RateLimiter(limit=2, window_seconds=10)
        for _ in range(20):
            limiter.allow(now=0)
        assert limiter.breached_hard_limit

    def test_hard_limit_is_not_tripped_by_a_small_overshoot(self):
        limiter = RateLimiter(limit=2, window_seconds=10)
        for _ in range(3):
            limiter.allow(now=0)
        assert not limiter.breached_hard_limit


class TestCoerceSeq:
    @pytest.mark.parametrize("value", [None, ""])
    def test_blank_is_zero(self, value):
        assert _coerce_seq(value) == 0

    def test_numeric_strings_are_accepted(self):
        assert _coerce_seq("42") == 42

    @pytest.mark.parametrize("value", ["banana", 1.5j, [1]])
    def test_garbage_is_rejected(self, value):
        from django.core.exceptions import ValidationError

        with pytest.raises(ValidationError):
            _coerce_seq(value)

    def test_negative_is_rejected(self):
        from django.core.exceptions import ValidationError

        with pytest.raises(ValidationError):
            _coerce_seq(-1)


class TestAsList:
    @pytest.mark.parametrize("value", [None, "", []])
    def test_blank_is_empty(self, value):
        assert _as_list(value) == []

    def test_scalar_is_wrapped(self):
        assert _as_list("7") == ["7"]

    def test_list_is_filtered(self):
        assert _as_list(["1", "", None, "2"]) == ["1", "2"]


class TestRouting:
    def test_room_route_is_registered(self):
        assert len(websocket_urlpatterns) == 1
        assert "rooms" in str(websocket_urlpatterns[0].pattern)


# --- presence -------------------------------------------------------------------


class TestPresence:
    def test_touch_then_read(self):
        presence.touch(1, 10, "alice")
        assert presence.present_users(1) == ["alice"]

    def test_leave_removes_the_entry(self):
        presence.touch(1, 10, "alice")
        presence.touch(1, 11, "bob")
        presence.leave(1, 10)
        assert presence.present_users(1) == ["bob"]

    def test_one_connection_leaving_keeps_other_tabs_online(self):
        presence.touch(1, 10, "alice", connection_id="tab-a")
        presence.touch(1, 10, "alice", connection_id="tab-b")
        presence.leave(1, 10, connection_id="tab-a")
        assert presence.present_users(1) == ["alice"]
        presence.leave(1, 10, connection_id="tab-b")
        assert presence.present_users(1) == []

    def test_touch_reports_silent_expiry_as_roster_change(self, monkeypatch):
        assert presence.touch(1, 10, "alice", connection_id="a")
        presence.touch(1, 11, "bob", connection_id="b")
        real_time = presence.time.time
        monkeypatch.setattr(
            presence.time, "time", lambda: real_time() + presence.PRESENCE_TTL_SECONDS + 5
        )
        # Bob heartbeats after Alice expired: roster change must be reported.
        assert presence.touch(1, 11, "bob", connection_id="b")
        assert presence.present_users(1) == ["bob"]

    def test_rooms_are_isolated(self):
        presence.touch(1, 10, "alice")
        presence.touch(2, 11, "bob")
        assert presence.present_users(1) == ["alice"]
        assert presence.present_users(2) == ["bob"]

    def test_entries_expire(self, monkeypatch):
        presence.touch(1, 10, "alice")
        real_time = presence.time.time
        monkeypatch.setattr(
            presence.time, "time", lambda: real_time() + presence.PRESENCE_TTL_SECONDS + 5
        )
        assert presence.present_users(1) == []

    def test_roster_is_bounded(self, monkeypatch):
        monkeypatch.setattr(presence, "MAX_TRACKED_PER_ROOM", 3)
        for index in range(10):
            presence.touch(1, index, f"user{index}")
        assert len(presence.present_users(1)) <= 3

    def test_typing_round_trip(self):
        presence.set_typing(1, 10, "alice", True)
        presence.set_typing(1, 11, "bob", True)
        assert presence.typing_users(1) == ["alice", "bob"]
        assert presence.typing_users(1, exclude_user_id=10) == ["bob"]

    def test_typing_can_be_cleared(self):
        presence.set_typing(1, 10, "alice", True)
        presence.set_typing(1, 10, "alice", False)
        assert presence.typing_users(1) == []

    def test_typing_expires(self, monkeypatch):
        presence.set_typing(1, 10, "alice", True)
        real_time = presence.time.time
        monkeypatch.setattr(
            presence.time, "time", lambda: real_time() + presence.TYPING_TTL_SECONDS + 5
        )
        assert presence.typing_users(1) == []

    def test_contended_lock_still_applies_the_update(self, monkeypatch):
        from django.core.cache import cache

        key = presence._room_key(99)
        cache.add(f"{key}:lock", "1", timeout=2)
        monkeypatch.setattr(presence, "_LOCK_ATTEMPTS", 2)
        monkeypatch.setattr(presence, "_LOCK_SLEEP", 0)
        assert presence.touch(99, 10, "alice")
        assert presence.present_users(99) == ["alice"]

    def test_bump_version_falls_back_when_incr_keeps_failing(self, monkeypatch):
        from django.core.cache import cache

        def always_value_error(_key):
            raise ValueError("missing")

        monkeypatch.setattr(cache, "incr", always_value_error)
        assert presence._bump_version(42) == 1


# --- consumer -------------------------------------------------------------------


async def connect(user, room, *, workspace_id=None, session_key=None):
    """Build a communicator with the scope the auth middleware would provide."""
    workspace_id = workspace_id if workspace_id is not None else room.workspace_id
    communicator = WebsocketCommunicator(
        RoomConsumer.as_asgi(), f"/ws/workspaces/{workspace_id}/rooms/{room.id}/"
    )
    communicator.scope["url_route"] = {
        "kwargs": {"workspace_id": workspace_id, "room_id": room.id}
    }
    communicator.scope["user"] = user
    # Constructed but not saved: the consumer persists it from a worker thread,
    # and saving here would be a synchronous ORM call in the event loop.
    communicator.scope["session"] = SessionStore(session_key=session_key)
    return communicator


async def drain_outputs(communicator, limit=40, quiet=0.4):
    """Collect raw ASGI outputs until the socket goes quiet.

    Emptiness is probed with ``receive_nothing`` rather than by letting
    ``receive_output`` time out: asgiref *cancels the application task* on a
    receive timeout, which would kill the consumer mid-test and make the next
    assertion lie.
    """
    outputs = []
    while len(outputs) < limit:
        if await communicator.receive_nothing(timeout=quiet, interval=0.02):
            break
        outputs.append(await communicator.receive_output(timeout=1))
    return outputs


async def drain(communicator, limit=40, quiet=0.4):
    """Collect the text frames the consumer has sent."""
    return [
        output["text"]
        for output in await drain_outputs(communicator, limit=limit, quiet=quiet)
        if output.get("type") == "websocket.send" and "text" in output
    ]


@pytest.fixture
def fixtures(transactional_db):
    return Fixtures()


@pytest.mark.asyncio
class TestConsumerConnection:
    async def test_anonymous_is_rejected(self, fixtures):
        communicator = await connect(AnonymousUser(), fixtures.room)
        connected, code = await communicator.connect()
        assert not connected
        assert code == CLOSE_UNAUTHENTICATED

    async def test_outsider_is_rejected(self, fixtures):
        communicator = await connect(fixtures.outsider, fixtures.room)
        connected, code = await communicator.connect()
        assert not connected
        assert code == CLOSE_FORBIDDEN

    async def test_mismatched_workspace_is_rejected(self, fixtures):
        communicator = await connect(fixtures.owner, fixtures.room, workspace_id=99999)
        connected, code = await communicator.connect()
        assert not connected
        assert code == CLOSE_FORBIDDEN

    async def test_member_connects_and_is_greeted(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        connected, _ = await communicator.connect()
        assert connected
        frames = await drain(communicator)
        assert any("Connected" in frame for frame in frames)
        await communicator.disconnect()

    async def test_connecting_announces_presence(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        frames = await drain(communicator)
        assert any('id="presence"' in frame for frame in frames)
        await communicator.disconnect()

    async def test_connect_sends_the_inbox_badge(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        frames = await drain(communicator)
        assert any('id="inbox-badge"' in frame for frame in frames)
        await communicator.disconnect()


@pytest.mark.asyncio
class TestConsumerMessaging:
    async def test_sending_commits_and_broadcasts(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps(
                {"type": "message.send", "body": "hello", "client_message_id": "c1"}
            )
        )
        frames = await drain(communicator)
        assert any("hello" in frame for frame in frames)

        message = await Message.objects.aget(client_message_id="c1")
        assert message.body == "hello"
        await communicator.disconnect()

    async def test_bare_body_frame_requires_client_message_id(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(text_data=json.dumps({"body": "implicit"}))
        frames = await drain(communicator)
        assert any("client_message_id is required" in frame for frame in frames)
        assert not await Message.objects.filter(body="implicit").aexists()
        await communicator.disconnect()

    async def test_a_replayed_send_reports_already_sent(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        frame = json.dumps({"type": "message.send", "body": "hi", "client_message_id": "c1"})
        await communicator.send_to(text_data=frame)
        await drain(communicator)
        await communicator.send_to(text_data=frame)
        frames = await drain(communicator)

        assert any("Already sent" in item for item in frames)
        assert await Message.objects.filter(client_message_id="c1").acount() == 1
        await communicator.disconnect()

    async def test_read_only_member_gets_an_error_not_a_disconnect(self, fixtures):
        communicator = await connect(fixtures.reader, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps(
                {"type": "message.send", "body": "hi", "client_message_id": "c1"}
            )
        )
        frames = await drain(communicator)
        assert any('data-kind="error"' in frame for frame in frames)

        # The socket must still be usable.
        await communicator.send_to(text_data=json.dumps({"type": "room.ping"}))
        assert await drain(communicator)
        await communicator.disconnect()

    async def test_edit_and_delete_round_trip(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps(
                {"type": "message.send", "body": "original", "client_message_id": "c1"}
            )
        )
        await drain(communicator)
        message = await Message.objects.aget(client_message_id="c1")

        await communicator.send_to(
            text_data=json.dumps(
                {"type": "message.edit", "message_id": message.id, "body": "edited"}
            )
        )
        await drain(communicator)
        await message.arefresh_from_db()
        assert message.body == "edited"

        await communicator.send_to(
            text_data=json.dumps({"type": "message.delete", "message_id": message.id})
        )
        await drain(communicator)
        await message.arefresh_from_db()
        assert message.is_tombstone
        await communicator.disconnect()

    async def test_reaction_round_trip(self, fixtures):
        message = await _seed_message(fixtures)
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps(
                {"type": "message.react", "message_id": message.id, "emoji": "👍"}
            )
        )
        await drain(communicator)
        assert await message.reactions.acount() == 1
        await communicator.disconnect()

    async def test_pin_requires_a_moderator(self, fixtures):
        message = await _seed_message(fixtures)
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps({"type": "message.pin", "message_id": message.id})
        )
        frames = await drain(communicator)
        assert any('data-kind="error"' in frame for frame in frames)
        await message.arefresh_from_db()
        assert message.pinned_at is None
        await communicator.disconnect()

    async def test_moderator_can_pin_and_unpin(self, fixtures):
        message = await _seed_message(fixtures)
        communicator = await connect(fixtures.owner, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps({"type": "message.pin", "message_id": message.id})
        )
        await drain(communicator)
        await message.arefresh_from_db()
        assert message.pinned_at is not None

        await communicator.send_to(
            text_data=json.dumps({"type": "message.unpin", "message_id": message.id})
        )
        await drain(communicator)
        await message.arefresh_from_db()
        assert message.pinned_at is None
        await communicator.disconnect()

    async def test_a_message_from_another_room_is_not_addressable(self, fixtures):
        elsewhere = await _seed_message(fixtures, room_attr="private")
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps({"type": "message.delete", "message_id": elsewhere.id})
        )
        frames = await drain(communicator)
        assert any("no longer available" in frame for frame in frames)
        await communicator.disconnect()


@pytest.mark.asyncio
class TestConsumerProtocol:
    async def test_malformed_json_is_reported_not_fatal(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(text_data="{not json")
        frames = await drain(communicator)
        assert any("Malformed JSON" in frame for frame in frames)

        await communicator.send_to(text_data=json.dumps({"type": "room.ping"}))
        assert await drain(communicator)
        await communicator.disconnect()

    async def test_a_json_array_is_rejected(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(text_data=json.dumps([1, 2, 3]))
        frames = await drain(communicator)
        assert any("JSON object" in frame for frame in frames)
        await communicator.disconnect()

    async def test_unknown_event_types_are_reported(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(text_data=json.dumps({"type": "launch.missiles"}))
        frames = await drain(communicator)
        assert any("Unsupported event type" in frame for frame in frames)
        await communicator.disconnect()

    async def test_oversized_frames_are_rejected(self, fixtures, settings):
        settings.REALTIME_MAX_FRAME_BYTES = 50
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(text_data=json.dumps({"type": "room.ping", "pad": "x" * 500}))
        frames = await drain(communicator)
        assert any("too large" in frame for frame in frames)
        await communicator.disconnect()

    async def test_binary_frames_are_rejected(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(bytes_data=b"\x00\x01")
        frames = await drain(communicator)
        assert any("Binary frames" in frame for frame in frames)
        await communicator.disconnect()

    async def test_a_non_integer_sequence_is_reported(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps({"type": "client.ack", "payload": {"seq": "soon"}})
        )
        frames = await drain(communicator)
        assert any("must be an integer" in frame for frame in frames)
        await communicator.disconnect()

    async def test_a_non_string_body_is_reported(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps(
                {"type": "message.send", "body": {"nested": 1}, "client_message_id": "c1"}
            )
        )
        frames = await drain(communicator)
        assert any('data-kind="error"' in frame for frame in frames)
        await communicator.disconnect()

    async def test_a_flood_closes_the_socket(self, fixtures, settings):
        settings.REALTIME_RATE_LIMIT_EVENTS = 2
        settings.REALTIME_RATE_LIMIT_WINDOW_SECONDS = 60
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        for _ in range(20):
            await communicator.send_to(text_data=json.dumps({"type": "room.ping"}))
        outputs = await drain_outputs(communicator, limit=80)
        closes = [output for output in outputs if output["type"] == "websocket.close"]
        assert closes, "expected the socket to be closed on sustained flooding"
        assert closes[0]["code"] == CLOSE_RATE_LIMITED


@pytest.mark.asyncio
class TestConsumerCursors:
    async def test_acks_and_reads_are_recorded(self, fixtures):
        await _seed_message(fixtures)
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps({"type": "client.ack", "payload": {"seq": 1}})
        )
        await communicator.send_to(
            text_data=json.dumps({"type": "read.update", "payload": {"seq": 1}})
        )
        await drain(communicator)

        cursor = await DeliveryCursor.objects.filter(
            user=fixtures.member, room=fixtures.room
        ).afirst()
        assert cursor.last_acked_seq == 1
        from messages.models import LastRead

        assert (
            await LastRead.objects.aget(user=fixtures.member, room=fixtures.room)
        ).last_read_seq == 1
        await communicator.disconnect()

    async def test_catchup_replays_the_missing_window(self, fixtures):
        await _seed_message(fixtures, body="one", client_message_id="c1")
        await _seed_message(fixtures, body="two", client_message_id="c2")
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps(
                {"type": "reconnect.catchup", "payload": {"last_seen_seq": 0}}
            )
        )
        frames = await drain(communicator)
        assert any("one" in frame for frame in frames)
        await communicator.disconnect()

    async def test_catchup_with_nothing_new_says_caught_up(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps(
                {"type": "reconnect.catchup", "payload": {"last_seen_seq": 999}}
            )
        )
        frames = await drain(communicator)
        assert any("Caught up" in frame for frame in frames)
        await communicator.disconnect()


@pytest.mark.asyncio
class TestConsumerCollaboration:
    async def test_typing_reaches_a_peer_but_not_the_typist(self, fixtures):
        typist = await connect(fixtures.member, fixtures.room)
        watcher = await connect(fixtures.owner, fixtures.room)
        await typist.connect()
        await watcher.connect()
        await drain(typist)
        await drain(watcher)

        await typist.send_to(text_data=json.dumps({"type": "typing.start"}))
        typist_frames = await drain(typist)
        watcher_frames = await drain(watcher)

        assert any("is typing" in frame for frame in watcher_frames)
        assert not any("is typing" in frame for frame in typist_frames)

        await typist.disconnect()
        await watcher.disconnect()

    async def test_a_send_is_fanned_out_to_peers(self, fixtures):
        sender = await connect(fixtures.member, fixtures.room)
        watcher = await connect(fixtures.owner, fixtures.room)
        await sender.connect()
        await watcher.connect()
        await drain(sender)
        await drain(watcher)

        await sender.send_to(
            text_data=json.dumps(
                {"type": "message.send", "body": "broadcast me", "client_message_id": "c1"}
            )
        )
        frames = await drain(watcher)
        assert any("broadcast me" in frame for frame in frames)

        await sender.disconnect()
        await watcher.disconnect()

    async def test_thread_panel_opens_and_closes(self, fixtures):
        root = await _seed_message(fixtures)
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps({"type": "thread.open", "payload": {"message_id": root.id}})
        )
        frames = await drain(communicator)
        assert any('id="thread-panel"' in frame for frame in frames)
        assert any(f'data-thread-root="{root.id}"' in frame for frame in frames)

        await communicator.send_to(text_data=json.dumps({"type": "thread.close"}))
        frames = await drain(communicator)
        assert any("hidden" in frame for frame in frames)
        await communicator.disconnect()

    async def test_thread_panel_notes_truncated_replies(self, fixtures, monkeypatch):
        from channels.db import database_sync_to_async

        monkeypatch.setattr("realtime.consumers.THREAD_REPLY_LIMIT", 2)
        root = await _seed_message(fixtures)
        for index in range(3):
            await database_sync_to_async(send_message)(
                room=fixtures.room,
                sender=fixtures.member,
                body=f"reply {index}",
                client_message_id=f"tr{index}",
                parent_id=root.id,
            )
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)
        await communicator.send_to(
            text_data=json.dumps({"type": "thread.open", "payload": {"message_id": root.id}})
        )
        frames = await drain(communicator)
        assert any("Showing the newest 2 replies" in frame for frame in frames)
        await communicator.disconnect()

    async def test_thread_open_requires_a_message_id(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(text_data=json.dumps({"type": "thread.open"}))
        frames = await drain(communicator)
        assert any("message_id is required" in frame for frame in frames)
        await communicator.disconnect()

    async def test_a_mention_refreshes_the_recipient_badge(self, fixtures):
        recipient = await connect(fixtures.member, fixtures.room)
        sender = await connect(fixtures.owner, fixtures.room)
        await recipient.connect()
        await sender.connect()
        await drain(recipient)
        await drain(sender)

        await sender.send_to(
            text_data=json.dumps(
                {"type": "message.send", "body": "@member look", "client_message_id": "c1"}
            )
        )
        frames = await drain(recipient)
        assert any('id="inbox-badge"' in frame for frame in frames)
        assert await Notification.objects.filter(user=fixtures.member).aexists()

        await recipient.disconnect()
        await sender.disconnect()

    async def test_inbox_read_clears_the_badge(self, fixtures):
        await _mention_member(fixtures)
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(text_data=json.dumps({"type": "inbox.read"}))
        await drain(communicator)
        assert not await Notification.objects.filter(
            user=fixtures.member, read_at__isnull=True
        ).aexists()
        await communicator.disconnect()

    async def test_heartbeat_keeps_presence_alive(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(text_data=json.dumps({"type": "presence.heartbeat"}))
        await drain(communicator)
        from channels.db import database_sync_to_async

        names = await database_sync_to_async(presence.present_users)(fixtures.room.id)
        assert "member" in names
        await communicator.disconnect()


@pytest.mark.asyncio
class TestConsumerRevocation:
    async def test_a_revoked_member_is_disconnected_on_the_next_fragment(
        self, fixtures, monkeypatch
    ):
        from channels.db import database_sync_to_async

        import realtime.consumers as consumers

        monkeypatch.setattr(consumers, "ACCESS_TTL_SECONDS", 0)

        watcher = await connect(fixtures.member, fixtures.private)
        await watcher.connect()
        await drain(watcher)

        # Remove them from the private room, then have someone else post.
        await database_sync_to_async(
            RoomMembership.objects.filter(room=fixtures.private, user=fixtures.member).delete
        )()
        await database_sync_to_async(send_message)(
            room=fixtures.private,
            sender=fixtures.owner,
            body="still here?",
            client_message_id="c1",
        )

        outputs = await drain_outputs(watcher, quiet=1.0)
        closes = [output for output in outputs if output["type"] == "websocket.close"]
        assert closes, "expected the socket to close once access was revoked"
        assert closes[0]["code"] == CLOSE_FORBIDDEN


# --- helpers --------------------------------------------------------------------


async def _seed_message(fixtures, room_attr="room", body="seeded", client_message_id="seed"):
    from channels.db import database_sync_to_async

    room = getattr(fixtures, room_attr)
    result = await database_sync_to_async(send_message)(
        room=room, sender=fixtures.owner, body=body, client_message_id=client_message_id
    )
    return result.message


async def _mention_member(fixtures):
    from channels.db import database_sync_to_async

    return await database_sync_to_async(send_message)(
        room=fixtures.room,
        sender=fixtures.owner,
        body="@member ping",
        client_message_id="mention",
    )


class TestFixtureSanity:
    """Guards the shared fixture so consumer assertions stay meaningful."""

    def test_reader_is_read_only_and_private_room_is_private(self, fixtures):
        assert RoomMembership.objects.get(room=fixtures.room, user=fixtures.reader).role == (
            RoomMembership.Role.READ_ONLY
        )
        assert fixtures.private.room_type == Room.Type.PRIVATE

    def test_extra_members_can_be_added(self, fixtures):
        extra = make_user("extra")
        add_to_room(fixtures.room, extra)
        assert RoomMembership.objects.filter(room=fixtures.room, user=extra).exists()
