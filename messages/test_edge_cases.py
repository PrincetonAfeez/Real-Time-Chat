"""Hard-to-reach branches: broadcast failure, write races, and mention limits."""

import pytest
from django.core.exceptions import ValidationError

from conftest import TEST_PASSWORD, add_to_workspace, make_user
from messages import mentions as mentions_module
from messages import services
from messages.mentions import resolve_mentions
from messages.models import Message
from messages.services import send_message
from workspaces.models import Workspace

pytestmark = pytest.mark.django_db


class TestBroadcastResilience:
    def test_a_channel_layer_failure_does_not_fail_the_write(self, world, monkeypatch, caplog):
        def explode(*_args, **_kwargs):
            raise RuntimeError("redis is down")

        monkeypatch.setattr(services, "get_channel_layer", lambda: explode)
        # The row is already committed by the time the broadcast runs; losing the
        # fan-out must degrade to "seen on next reconnect", not to a failed send.
        services._broadcast_message_created(
            send_message(
                room=world.room, sender=world.owner, body="hi", client_message_id="c1"
            ).message.id
        )
        assert "realtime broadcast failed" in caplog.text

    def test_broadcasting_a_vanished_message_is_a_warning(self, world, caplog):
        services._broadcast_message_created(999999)
        assert "broadcast skipped" in caplog.text


class TestSendRace:
    def test_a_concurrent_duplicate_insert_returns_the_winner(self, world, monkeypatch):
        """Simulate a peer committing the same client_message_id mid-flight.

        The savepoint around the insert is what makes this survivable: without
        it the failed statement would poison the outer transaction and the
        recovery read would raise instead of returning the peer's row.
        """
        original_allocate = services._allocate
        peer = {}

        def racing_allocate(room, *, commit=False):
            commit_seq, state_seq = original_allocate(room, commit=commit)
            if not peer:
                # A peer commits the same client_message_id between our
                # duplicate check and our insert. The real unique constraint -
                # not a stubbed exception - is what fires next.
                peer["row"] = Message.objects.create(
                    workspace_id=room.workspace_id,
                    room=room,
                    sender=world.owner,
                    body="peer wins",
                    client_message_id="raced",
                    commit_seq=commit_seq + 1000,
                    room_state_seq=state_seq + 1000,
                )
            return commit_seq, state_seq

        monkeypatch.setattr(services, "_allocate", racing_allocate)
        result = send_message(
            room=world.room, sender=world.owner, body="ours", client_message_id="raced"
        )

        assert not result.created
        assert result.message.id == peer["row"].id
        assert Message.objects.filter(client_message_id="raced").count() == 1


class TestMentionLimits:
    def test_broadcast_recipients_are_capped_and_logged(self, world, monkeypatch, caplog):
        monkeypatch.setattr(mentions_module, "MAX_BROADCAST_RECIPIENTS", 2)
        for index in range(5):
            add_to_workspace(world.workspace, make_user(f"extra{index}"))

        users, broadcast = resolve_mentions("@here", room=world.room)
        assert broadcast
        assert len(users) == 2
        assert "broadcast mention truncated" in caplog.text

    def test_named_mentions_are_capped(self, world, monkeypatch):
        monkeypatch.setattr(mentions_module, "MAX_NAMED_MENTIONS", 1)
        add_to_workspace(world.workspace, make_user("alpha"))
        add_to_workspace(world.workspace, make_user("beta"))
        users, _ = resolve_mentions("@alpha @beta", room=world.room)
        assert len(users) == 1

    def test_a_handle_that_matches_nobody_yields_nothing(self, world):
        assert resolve_mentions("@nobody-here", room=world.room) == ([], False)

    def test_an_empty_audience_short_circuits(self, world):
        # Everyone excluded: there is nobody left to notify.
        ids = [world.owner.id, world.member.id, world.admin.id, world.reader.id]
        assert resolve_mentions("@member", room=world.room, exclude_user_ids=ids) == ([], False)


class TestSearchEdges:
    def test_a_deleted_room_is_excluded(self, world):
        send_message(room=world.room, sender=world.owner, body="alpha", client_message_id="c1")
        from rooms.models import Room

        world.room.state = Room.State.DELETED
        world.room.save(update_fields=["state"])
        from messages.search import search_messages

        assert not search_messages(user=world.admin, query="alpha")


class TestViewEdges:
    def _login(self, client, user):
        client.login(username=user.username, password=TEST_PASSWORD)

    def test_search_honours_an_authorized_room_scope(self, client, world):
        send_message(room=world.room, sender=world.owner, body="alpha", client_message_id="c1")
        send_message(
            room=world.private, sender=world.owner, body="alpha", client_message_id="c2"
        )
        self._login(client, world.member)
        response = client.get("/search/", {"q": "alpha", "room": world.private.id})
        assert response.context["room"] == world.private
        assert len(response.context["results"].messages) == 1

    def test_pinning_a_tombstone_reports_an_error(self, client, world):
        message = send_message(
            room=world.room, sender=world.member, body="hi", client_message_id="c1"
        ).message
        services.delete_message(actor=world.member, message=message)
        message.refresh_from_db()

        self._login(client, world.owner)
        response = client.post(f"/messages/{message.id}/pin/", {"pinned": "1"}, follow=True)
        assert b"removed" in response.content

    def test_home_renders_the_empty_state_without_a_workspace(self, client):
        loner = make_user("loner")
        client.login(username="loner", password=TEST_PASSWORD)
        response = client.get("/")
        assert response.status_code == 200
        assert b"No workspace" in response.content
        assert loner.workspace_memberships.count() == 0

    def test_room_create_without_a_workspace_is_forbidden(self, client):
        make_user("loner")
        client.login(username="loner", password=TEST_PASSWORD)
        assert client.post("/rooms/new/", {"name": "x"}).status_code == 403

    def test_room_create_in_a_suspended_workspace_is_forbidden(self, client, world):
        world.workspace.status = Workspace.Status.SUSPENDED
        world.workspace.save(update_fields=["status"])
        self._login(client, world.owner)
        assert client.post("/rooms/new/", {"name": "x"}).status_code == 403

    def test_joining_an_archived_room_reports_an_error(self, client, world):
        from rooms.models import Room, RoomMembership

        stranger = make_user("stranger")
        add_to_workspace(world.workspace, stranger)
        world.room.state = Room.State.ARCHIVED
        world.room.save(update_fields=["state"])

        client.login(username="stranger", password=TEST_PASSWORD)
        client.post(f"/rooms/{world.room.id}/join/", follow=True)
        assert not RoomMembership.objects.filter(room=world.room, user=stranger).exists()

    def test_setting_an_unknown_room_state_reports_an_error(self, client, world):
        self._login(client, world.owner)
        client.post(f"/rooms/{world.room.id}/state/", {"state": "haunted"}, follow=True)
        world.room.refresh_from_db()
        assert world.room.state == "active"

    def test_setting_an_unknown_member_role_reports_an_error(self, client, world):
        from rooms.models import RoomMembership

        self._login(client, world.owner)
        client.post(
            f"/rooms/{world.room.id}/role/",
            {"user_id": world.member.id, "role": "overlord"},
            follow=True,
        )
        assert RoomMembership.objects.get(room=world.room, user=world.member).role == (
            RoomMembership.Role.PARTICIPANT
        )


class TestNormalizers:
    def test_body_normalizer_rejects_blank(self):
        with pytest.raises(ValidationError):
            services.normalize_body("   ")

    def test_emoji_normalizer_accepts_a_plain_emoji(self):
        assert services.normalize_emoji(" 👍 ") == "👍"

    def test_client_message_id_normalizer_strips(self):
        assert services.normalize_client_message_id("  abc  ") == "abc"
