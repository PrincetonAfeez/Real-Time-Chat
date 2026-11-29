"""Consumer branches that only a fault can reach."""

import json

import pytest
from channels.layers import get_channel_layer
from django.contrib.sessions.backends.db import SessionStore

from conftest import Fixtures
from messages.services import send_message
from realtime import consumers as consumers_module
from realtime import presence
from realtime.consumers import CLOSE_FORBIDDEN, RateLimiter, RoomConsumer
from realtime.tests import _seed_message, connect, drain, drain_outputs
from rooms.models import Room, RoomMembership

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def fixtures(transactional_db):
    return Fixtures()


@pytest.mark.asyncio
class TestConsumerFaultTolerance:
    async def test_an_unexpected_error_is_contained(self, fixtures, monkeypatch, caplog):
        def explode(**_kwargs):
            raise RuntimeError("the database caught fire")

        monkeypatch.setattr(consumers_module, "record_ack", explode)

        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps({"type": "client.ack", "payload": {"seq": 1}})
        )
        frames = await drain(communicator)

        assert any("could not process that event" in frame for frame in frames)
        assert "unhandled websocket event" in caplog.text

        # The socket must still be alive afterwards.
        await communicator.send_to(text_data=json.dumps({"type": "room.ping"}))
        assert await drain(communicator)
        await communicator.disconnect()

    async def test_a_non_numeric_message_id_is_reported(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps({"type": "message.delete", "message_id": "abc"})
        )
        frames = await drain(communicator)
        assert any("must be an integer" in frame for frame in frames)
        await communicator.disconnect()

    async def test_a_scope_without_a_session_still_gets_a_cursor_identity(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        # Token-authenticated scopes have no session middleware in the stack.
        communicator.scope["session"] = None
        connected, _ = await communicator.connect()
        assert connected

        frames = await drain(communicator)
        assert any("Connected" in frame for frame in frames)
        await communicator.disconnect()

    async def test_an_existing_session_key_is_reused(self, fixtures):
        from channels.db import database_sync_to_async as to_async

        def make_session():
            session = SessionStore()
            session.save()
            return session.session_key

        session_key = await to_async(make_session)()
        communicator = await connect(fixtures.member, fixtures.room, session_key=session_key)
        await communicator.connect()
        await drain(communicator)

        from channels.db import database_sync_to_async

        from messages.models import DeliveryCursor

        keys = await database_sync_to_async(
            lambda: list(
                DeliveryCursor.objects.filter(user=fixtures.member).values_list(
                    "session_key", flat=True
                )
            )
        )()
        assert session_key in keys
        await communicator.disconnect()

    async def test_disconnect_before_connect_is_harmless(self, fixtures):
        consumer = RoomConsumer()
        consumer.scope = {}
        await consumer.disconnect(1000)

    async def test_empty_text_frames_are_ignored(self, fixtures):
        consumer = RoomConsumer()
        consumer.rate_limiter = RateLimiter(100, 60)
        sent = []

        async def capture(message, **_kwargs):
            sent.append(message)

        consumer._send_error = capture
        await consumer.receive(text_data=None, bytes_data=None)
        assert sent == []


@pytest.mark.asyncio
class TestConsumerAuthorizationEdges:
    async def test_a_revoked_member_is_closed_on_the_next_mutate(
        self, fixtures, monkeypatch
    ):
        from channels.db import database_sync_to_async

        monkeypatch.setattr(consumers_module, "ACCESS_TTL_SECONDS", 0)
        communicator = await connect(fixtures.member, fixtures.private)
        await communicator.connect()
        await drain(communicator)

        await database_sync_to_async(
            RoomMembership.objects.filter(
                room=fixtures.private, user=fixtures.member
            ).delete
        )()
        await communicator.send_to(
            text_data=json.dumps(
                {
                    "type": "message.send",
                    "body": "nope",
                    "client_message_id": "revoked-send",
                }
            )
        )
        outputs = await drain_outputs(communicator, quiet=1.0)
        closes = [output for output in outputs if output["type"] == "websocket.close"]
        assert closes and closes[0]["code"] == CLOSE_FORBIDDEN

    async def test_typing_presence_and_room_state_close_when_unauthorized(
        self, fixtures, monkeypatch
    ):
        from channels.db import database_sync_to_async

        monkeypatch.setattr(consumers_module, "ACCESS_TTL_SECONDS", 0)
        watcher = await connect(fixtures.member, fixtures.private)
        await watcher.connect()
        await drain(watcher)

        await database_sync_to_async(
            RoomMembership.objects.filter(
                room=fixtures.private, user=fixtures.member
            ).delete
        )()
        layer = get_channel_layer()
        await layer.group_send(fixtures.private.group_name, {"type": "typing.changed"})
        outputs = await drain_outputs(watcher, quiet=1.0)
        closes = [output for output in outputs if output["type"] == "websocket.close"]
        assert closes and closes[0]["code"] == CLOSE_FORBIDDEN

    async def test_presence_and_room_state_events_close_when_unauthorized(
        self, fixtures, monkeypatch
    ):
        from channels.db import database_sync_to_async

        monkeypatch.setattr(consumers_module, "ACCESS_TTL_SECONDS", 0)

        for event in (
            {"type": "presence.changed", "html": "<div id='presence'></div>", "version": 1},
            {"type": "room.state_changed", "html": "<div id='room-state'></div>"},
        ):
            watcher = await connect(fixtures.member, fixtures.private)
            await watcher.connect()
            await drain(watcher)
            await database_sync_to_async(
                RoomMembership.objects.filter(
                    room=fixtures.private, user=fixtures.member
                ).delete
            )()
            # Re-add so the next iteration can connect again.
            layer = get_channel_layer()
            await layer.group_send(fixtures.private.group_name, event)
            outputs = await drain_outputs(watcher, quiet=1.0)
            closes = [output for output in outputs if output["type"] == "websocket.close"]
            assert closes and closes[0]["code"] == CLOSE_FORBIDDEN
            await database_sync_to_async(
                lambda: RoomMembership.objects.get_or_create(
                    room=fixtures.private,
                    user=fixtures.member,
                    defaults={"role": RoomMembership.Role.PARTICIPANT},
                )
            )()

    async def test_stale_presence_versions_are_dropped(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        layer = get_channel_layer()
        await layer.group_send(
            fixtures.room.group_name,
            {
                "type": "presence.changed",
                "html": '<div id="presence">fresh</div>',
                "version": 50,
            },
        )
        frames = await drain(communicator)
        assert any("fresh" in frame for frame in frames)

        await layer.group_send(
            fixtures.room.group_name,
            {
                "type": "presence.changed",
                "html": '<div id="presence">stale</div>',
                "version": 2,
            },
        )
        frames = await drain(communicator, quiet=0.3)
        assert not any("stale" in frame for frame in frames)
        await communicator.disconnect()

    async def test_room_state_changed_is_delivered_when_authorized(self, fixtures):
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        layer = get_channel_layer()
        await layer.group_send(
            fixtures.room.group_name,
            {
                "type": "room.state_changed",
                "html": '<div id="room-state">locked</div>',
            },
        )
        frames = await drain(communicator)
        assert any("locked" in frame for frame in frames)
        await communicator.disconnect()

    async def test_refresh_access_returns_false_when_the_room_vanishes(
        self, fixtures, monkeypatch
    ):
        from channels.db import database_sync_to_async

        monkeypatch.setattr(consumers_module, "ACCESS_TTL_SECONDS", 0)
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        room_id = fixtures.room.id
        await database_sync_to_async(
            lambda: Room.objects.filter(pk=room_id).delete()
        )()
        await communicator.send_to(text_data=json.dumps({"type": "room.ping"}))
        outputs = await drain_outputs(communicator, quiet=1.0)
        closes = [output for output in outputs if output["type"] == "websocket.close"]
        assert closes and closes[0]["code"] == CLOSE_FORBIDDEN


@pytest.mark.asyncio
class TestConsumerPayloadValidation:
    async def test_edit_rejects_a_non_string_body(self, fixtures):
        message = await _seed_message(fixtures)
        communicator = await connect(fixtures.owner, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps(
                {
                    "type": "message.edit",
                    "payload": {"message_id": message.id, "body": 123},
                }
            )
        )
        frames = await drain(communicator)
        assert any("body must be a string" in frame for frame in frames)
        await communicator.disconnect()

    async def test_react_rejects_a_non_string_emoji(self, fixtures):
        message = await _seed_message(fixtures)
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps(
                {
                    "type": "message.react",
                    "payload": {"message_id": message.id, "emoji": 9},
                }
            )
        )
        frames = await drain(communicator)
        assert any("emoji must be a string" in frame for frame in frames)
        await communicator.disconnect()


@pytest.mark.asyncio
class TestConsumerCatchupAndHeartbeat:
    async def test_catchup_reports_more_when_the_backlog_is_huge(
        self, fixtures, settings
    ):
        from channels.db import database_sync_to_async

        settings.MESSAGE_REPLAY_LIMIT = 1

        def seed_many():
            for index in range(41):
                send_message(
                    room=fixtures.room,
                    sender=fixtures.owner,
                    body=f"m{index}",
                    client_message_id=f"big-{index}",
                )

        await database_sync_to_async(seed_many)()
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps(
                {"type": "reconnect.catchup", "payload": {"last_seen_seq": 0}}
            )
        )
        frames = await drain(communicator, limit=80, quiet=0.8)
        assert any("Catching up" in frame for frame in frames)
        await communicator.disconnect()

    async def test_heartbeat_rebroadcasts_when_the_roster_changed(
        self, fixtures, monkeypatch
    ):
        monkeypatch.setattr(presence, "touch", lambda *args, **kwargs: True)
        communicator = await connect(fixtures.member, fixtures.room)
        await communicator.connect()
        await drain(communicator)

        await communicator.send_to(
            text_data=json.dumps({"type": "presence.heartbeat"})
        )
        frames = await drain(communicator)
        assert any('id="presence"' in frame for frame in frames)
        await communicator.disconnect()
