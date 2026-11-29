"""Coverage for hard-to-reach branches in messages services, mentions, and views."""

from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError
from django.urls import reverse
from django.utils import timezone

from conftest import TEST_PASSWORD, add_to_room, add_to_workspace, make_user
from messages import mentions as mentions_module
from messages import services
from messages.attachments import create_attachment
from messages.mentions import resolve_mentions
from messages.models import Message, Notification
from messages.services import (
    delete_message,
    edit_message,
    mark_notifications_read,
    redact_messages,
    send_message,
    set_pinned,
    toggle_reaction,
)
from messages.tests import png
from rooms.models import RoomMembership
from rooms.policies import access_for
from workspaces.models import WorkspaceMembership

pytestmark = pytest.mark.django_db


class TestRedactMessages:
    def test_empty_id_list_is_a_no_op(self):
        assert redact_messages(message_ids=[]) == 0

    def test_already_deleted_rows_are_skipped(self, world):
        from messages.services import moderate_message

        message = send_message(
            room=world.room, sender=world.owner, body="gone", client_message_id="c1"
        ).message
        # Retention skips rows already at Status.DELETED (soft-delete is different).
        moderate_message(
            actor=world.owner, message=message, status=Message.Status.DELETED
        )
        assert redact_messages(message_ids=[message.id]) == 0

    def test_redacts_live_messages_and_clears_attachments(self, world):
        from messages.models import Attachment, MessageEdit, MessageReaction

        pending = create_attachment(
            uploader=world.owner, room=world.room, upload=png()
        )
        message = send_message(
            room=world.room,
            sender=world.owner,
            body="keep me",
            client_message_id="redact-live",
            attachment_ids=[pending.id],
        ).message
        edit_message(actor=world.owner, message=message, body="edited keep me")
        toggle_reaction(actor=world.member, message=message, emoji="👍")

        assert redact_messages(message_ids=[message.id]) == 1
        message.refresh_from_db()
        assert message.status == Message.Status.DELETED
        assert message.body == ""
        assert not Attachment.objects.filter(message=message).exists()
        assert not MessageEdit.objects.filter(message=message).exists()
        assert not MessageReaction.objects.filter(message=message).exists()


class TestResolveParentEdges:
    def test_cannot_reply_when_the_thread_root_is_gone(self, world):
        root = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="r1"
        ).message
        reply = send_message(
            room=world.room,
            sender=world.member,
            body="reply",
            client_message_id="r2",
            parent_id=root.id,
        ).message
        delete_message(actor=world.owner, message=root)
        with pytest.raises(ValidationError, match="removed"):
            send_message(
                room=world.room,
                sender=world.member,
                body="nested",
                client_message_id="r3",
                parent_id=reply.id,
            )

    def test_replies_are_rejected_when_threads_are_disabled(self, world, settings):
        root = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="t0"
        ).message
        settings.FEATURE_FLAGS = {**settings.FEATURE_FLAGS, "threads": False}
        with pytest.raises(ValidationError, match="disabled"):
            send_message(
                room=world.room,
                sender=world.member,
                body="reply",
                client_message_id="t1",
                parent_id=root.id,
            )


class TestSendRacesAndIntegrity:
    def test_permission_revoked_under_the_room_lock_is_rejected(self, world, monkeypatch):
        access = access_for(world.member, world.room)
        original_lock = services._lock_room

        def mute_then_lock(room_id):
            RoomMembership.objects.filter(room_id=room_id, user=world.member).update(
                muted_until=timezone.now() + timedelta(hours=1)
            )
            return original_lock(room_id)

        monkeypatch.setattr(services, "_lock_room", mute_then_lock)
        with pytest.raises(PermissionDenied, match="cannot send"):
            send_message(
                room=world.room,
                sender=world.member,
                body="hi",
                client_message_id="muted-race",
                access=access,
            )

    def test_a_non_idempotency_integrity_error_is_reraised(self, world, monkeypatch):
        original_allocate = services._allocate

        def colliding_allocate(room, *, commit=False):
            commit_seq, state_seq = original_allocate(room, commit=commit)
            Message.objects.create(
                workspace_id=room.workspace_id,
                room=room,
                sender=world.owner,
                body="peer seq",
                client_message_id="other-key",
                commit_seq=commit_seq,
                room_state_seq=state_seq + 1000,
            )
            return commit_seq, state_seq

        monkeypatch.setattr(services, "_allocate", colliding_allocate)
        with pytest.raises(IntegrityError):
            send_message(
                room=world.room,
                sender=world.owner,
                body="ours",
                client_message_id="our-key",
            )


class TestNotificationBroadcastAndMarkRead:
    def test_notification_broadcast_failure_is_logged(self, world, monkeypatch, caplog):
        class BrokenLayer:
            async def group_send(self, *_args, **_kwargs):
                raise RuntimeError("redis is down")

        monkeypatch.setattr(services, "get_channel_layer", BrokenLayer)
        services._broadcast_notifications([world.member.id])
        assert "notification broadcast failed" in caplog.text

    def test_marking_read_can_target_specific_ids(self, world):
        send_message(
            room=world.room, sender=world.owner, body="@member one", client_message_id="n1"
        )
        send_message(
            room=world.room, sender=world.owner, body="@member two", client_message_id="n2"
        )
        first, second = list(
            Notification.objects.filter(user=world.member).order_by("id")
        )
        assert mark_notifications_read(user=world.member, notification_ids=[first.id]) == 1
        first.refresh_from_db()
        second.refresh_from_db()
        assert first.read_at is not None
        assert second.read_at is None


class TestPinEditDeleteReactionRaces:
    def test_pin_permission_revoked_under_lock(self, world, monkeypatch):
        room_admin = make_user("roomadmin")
        add_to_workspace(world.workspace, room_admin)
        add_to_room(world.room, room_admin, RoomMembership.Role.ADMIN)
        message = send_message(
            room=world.room, sender=world.member, body="pin me", client_message_id="p1"
        ).message
        access = access_for(room_admin, world.room)
        original_lock = services._lock_room

        def demote_then_lock(room_id):
            RoomMembership.objects.filter(room_id=room_id, user=room_admin).update(
                role=RoomMembership.Role.PARTICIPANT
            )
            return original_lock(room_id)

        monkeypatch.setattr(services, "_lock_room", demote_then_lock)
        with pytest.raises(PermissionDenied, match="moderators"):
            set_pinned(actor=room_admin, message=message, pinned=True, access=access)

    def test_edit_adds_new_mention_notifications_on_a_reply(self, world):
        parent = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="e0"
        ).message
        reply = send_message(
            room=world.room,
            sender=world.member,
            body="hello",
            client_message_id="e1",
            parent_id=parent.id,
        ).message
        edited = edit_message(
            actor=world.member, message=reply, body="hello @owner @wsadmin"
        )
        assert edited.body == "hello @owner @wsadmin"
        mentioned = set(
            Notification.objects.filter(
                message=edited, kind=Notification.Kind.MENTION
            ).values_list("user_id", flat=True)
        )
        assert mentioned == {world.owner.id, world.admin.id}

    def test_edit_view_revoked_under_lock(self, world, monkeypatch):
        message = send_message(
            room=world.room, sender=world.member, body="original", client_message_id="ev1"
        ).message
        access = access_for(world.member, world.room)
        original_lock = services._lock_room

        def revoke_then_lock(room_id):
            from workspaces.models import WorkspaceMembership

            WorkspaceMembership.objects.filter(
                workspace=world.workspace, user=world.member
            ).delete()
            return original_lock(room_id)

        monkeypatch.setattr(services, "_lock_room", revoke_then_lock)
        with pytest.raises(PermissionDenied, match="cannot view"):
            edit_message(
                actor=world.member, message=message, body="updated", access=access
            )

    def test_edit_send_revoked_under_lock(self, world, monkeypatch):
        message = send_message(
            room=world.room, sender=world.member, body="original", client_message_id="es1"
        ).message
        access = access_for(world.member, world.room)
        original_lock = services._lock_room

        def mute_then_lock(room_id):
            RoomMembership.objects.filter(room_id=room_id, user=world.member).update(
                muted_until=timezone.now() + timedelta(hours=1)
            )
            return original_lock(room_id)

        monkeypatch.setattr(services, "_lock_room", mute_then_lock)
        with pytest.raises(PermissionDenied, match="cannot post"):
            edit_message(
                actor=world.member, message=message, body="updated", access=access
            )

    def test_muted_author_cannot_delete_their_message(self, world):
        message = send_message(
            room=world.room, sender=world.member, body="bye", client_message_id="d1"
        ).message
        RoomMembership.objects.filter(room=world.room, user=world.member).update(
            muted_until=timezone.now() + timedelta(hours=1)
        )
        with pytest.raises(PermissionDenied, match="cannot modify"):
            delete_message(actor=world.member, message=message)

    def test_delete_permission_revoked_under_lock(self, world, monkeypatch):
        peer = make_user("peerdel")
        add_to_workspace(world.workspace, peer)
        add_to_room(world.room, peer)
        message = send_message(
            room=world.room, sender=peer, body="mine", client_message_id="d2"
        ).message
        access = access_for(peer, world.room)
        original_lock = services._lock_room

        def mute_then_lock(room_id):
            RoomMembership.objects.filter(room_id=room_id, user=peer).update(
                muted_until=timezone.now() + timedelta(hours=1)
            )
            return original_lock(room_id)

        monkeypatch.setattr(services, "_lock_room", mute_then_lock)
        with pytest.raises(PermissionDenied, match="cannot modify"):
            delete_message(actor=peer, message=message, access=access)

    def test_delete_as_neither_author_nor_moderator_under_lock(self, world, monkeypatch):
        message = send_message(
            room=world.room, sender=world.owner, body="owned", client_message_id="d3"
        ).message
        stale = access_for(world.admin, world.room)
        assert stale.is_moderator
        original_lock = services._lock_room

        def demote_then_lock(room_id):
            WorkspaceMembership.objects.filter(
                workspace=world.workspace, user=world.admin
            ).update(role=WorkspaceMembership.Role.MEMBER)
            return original_lock(room_id)

        monkeypatch.setattr(services, "_lock_room", demote_then_lock)
        with pytest.raises(PermissionDenied, match="cannot delete"):
            delete_message(actor=world.admin, message=message, access=stale)

    def test_react_permission_revoked_under_lock(self, world, monkeypatch):
        message = send_message(
            room=world.room, sender=world.owner, body="react", client_message_id="rr1"
        ).message
        access = access_for(world.member, world.room)
        original_lock = services._lock_room

        def mute_then_lock(room_id):
            RoomMembership.objects.filter(room_id=room_id, user=world.member).update(
                muted_until=timezone.now() + timedelta(hours=1)
            )
            return original_lock(room_id)

        monkeypatch.setattr(services, "_lock_room", mute_then_lock)
        with pytest.raises(PermissionDenied, match="cannot react"):
            toggle_reaction(
                actor=world.member, message=message, emoji="👍", access=access
            )

    def test_react_rejects_a_tombstone_found_under_lock(self, world, monkeypatch):
        message = send_message(
            room=world.room, sender=world.owner, body="react", client_message_id="rr2"
        ).message
        access = access_for(world.member, world.room)
        original_lock = services._lock_room

        def tombstone_then_lock(room_id):
            Message.objects.filter(pk=message.pk).update(
                status=Message.Status.DELETED, body=""
            )
            return original_lock(room_id)

        monkeypatch.setattr(services, "_lock_room", tombstone_then_lock)
        with pytest.raises(ValidationError, match="removed"):
            toggle_reaction(
                actor=world.member, message=message, emoji="👍", access=access
            )


class TestMentionEdges:
    def test_broadcast_only_handles_can_fall_through_to_empty_named(self, world, monkeypatch):
        """Force the broadcast short-circuit off so `@here` hits the empty-named guard."""

        class SelectiveBroadcast:
            def __init__(self):
                self.calls = 0

            def __contains__(self, item):
                self.calls += 1
                # First membership test is the `is_broadcast` probe; deny it so
                # resolution continues, then treat the handle as broadcast-named
                # so `named` becomes empty.
                if self.calls == 1:
                    return False
                return item in {"here", "channel", "everyone", "room"}

        monkeypatch.setattr(mentions_module, "BROADCAST_HANDLES", SelectiveBroadcast())
        assert resolve_mentions("@here", room=world.room) == ([], False)


class TestAttachmentDownloadPending:
    def test_pending_upload_is_hidden_from_other_members(self, client, world):
        create_attachment(uploader=world.owner, room=world.room, upload=png())
        from messages.models import Attachment

        attachment = Attachment.objects.latest("id")
        client.login(username=world.member.username, password=TEST_PASSWORD)
        assert (
            client.get(reverse("attachment_download", args=[attachment.id])).status_code
            == 404
        )
