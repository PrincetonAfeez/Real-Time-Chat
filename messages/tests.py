"""Message domain: services, mentions, search, attachments, models, views."""

import os
from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from conftest import TEST_PASSWORD, add_to_room, add_to_workspace, make_user
from messages import attachments as attachment_service
from messages.mentions import extract_handles, resolve_mentions
from messages.models import (
    Attachment,
    DeliveryCursor,
    LastRead,
    Message,
    MessageEdit,
    MessageReaction,
    Notification,
)
from messages.search import normalize_query, search_messages
from messages.services import (
    delete_message,
    edit_message,
    mark_notifications_read,
    mark_read,
    moderate_message,
    pinned_messages,
    purge_stale_delivery_cursors,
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
from rooms.models import Room, RoomMembership

pytestmark = pytest.mark.django_db


def png(name="shot.png", size=64):
    return SimpleUploadedFile(name, b"\x89PNG\r\n\x1a\n" + b"0" * size, content_type="image/png")


# --- send ---------------------------------------------------------------------


class TestSendMessage:
    def test_commits_and_numbers_the_message(self, world):
        result = send_message(
            room=world.room, sender=world.owner, body="hello", client_message_id="c1"
        )
        assert result.created
        assert result.message.commit_seq == 1
        assert result.message.room_state_seq == 1
        assert result.message.workspace_id == world.workspace.id

    def test_sequence_is_contiguous(self, world):
        for index in range(5):
            send_message(
                room=world.room,
                sender=world.owner,
                body=f"m{index}",
                client_message_id=f"c{index}",
            )
        assert list(
            Message.objects.filter(room=world.room).values_list("commit_seq", flat=True)
        ) == [1, 2, 3, 4, 5]

    def test_is_idempotent_by_client_message_id(self, world):
        first = send_message(
            room=world.room, sender=world.owner, body="hello", client_message_id="c1"
        )
        second = send_message(
            room=world.room, sender=world.owner, body="different", client_message_id="c1"
        )
        assert first.created and not second.created
        assert first.message.id == second.message.id
        assert Message.objects.count() == 1

    def test_a_replayed_send_does_not_burn_a_sequence_number(self, world):
        send_message(room=world.room, sender=world.owner, body="a", client_message_id="c1")
        send_message(room=world.room, sender=world.owner, body="a", client_message_id="c1")
        send_message(room=world.room, sender=world.owner, body="b", client_message_id="c2")

        world.room.refresh_from_db()
        assert world.room.last_commit_seq == 2
        assert Message.objects.get(client_message_id="c2").commit_seq == 2

    def test_same_client_id_from_two_senders_is_two_messages(self, world):
        send_message(room=world.room, sender=world.owner, body="a", client_message_id="shared")
        send_message(room=world.room, sender=world.member, body="b", client_message_id="shared")
        assert Message.objects.count() == 2

    def test_rejects_empty_body(self, world):
        with pytest.raises(ValidationError):
            send_message(room=world.room, sender=world.owner, body="   ", client_message_id="c1")

    def test_rejects_oversized_body(self, world, settings):
        settings.MESSAGE_MAX_BODY_CHARS = 10
        with pytest.raises(ValidationError):
            send_message(
                room=world.room, sender=world.owner, body="x" * 11, client_message_id="c1"
            )

    def test_rejects_missing_client_message_id(self, world):
        with pytest.raises(ValidationError):
            send_message(room=world.room, sender=world.owner, body="hi", client_message_id="")

    def test_rejects_overlong_client_message_id(self, world):
        with pytest.raises(ValidationError):
            send_message(
                room=world.room, sender=world.owner, body="hi", client_message_id="x" * 200
            )

    def test_rejects_a_sender_without_permission(self, world):
        with pytest.raises(PermissionDenied):
            send_message(
                room=world.room, sender=world.reader, body="hi", client_message_id="c1"
            )

    def test_body_is_stripped(self, world):
        result = send_message(
            room=world.room, sender=world.owner, body="  spaced  ", client_message_id="c1"
        )
        assert result.message.body == "spaced"


# --- threads ------------------------------------------------------------------


class TestThreads:
    def test_reply_links_to_the_parent_and_bumps_counters(self, world):
        root = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="r"
        ).message
        reply = send_message(
            room=world.room,
            sender=world.member,
            body="reply",
            client_message_id="a",
            parent_id=root.id,
        ).message

        root.refresh_from_db()
        assert reply.parent_id == root.id
        assert root.reply_count == 1
        assert root.last_reply_at is not None

    def test_replying_to_a_reply_stays_in_the_same_thread(self, world):
        root = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="r"
        ).message
        first = send_message(
            room=world.room,
            sender=world.member,
            body="one",
            client_message_id="a",
            parent_id=root.id,
        ).message
        second = send_message(
            room=world.room,
            sender=world.member,
            body="two",
            client_message_id="b",
            parent_id=first.id,
        ).message
        assert second.parent_id == root.id

    def test_rejects_a_parent_from_another_room(self, world):
        elsewhere = send_message(
            room=world.private, sender=world.owner, body="other", client_message_id="x"
        ).message
        with pytest.raises(ValidationError):
            send_message(
                room=world.room,
                sender=world.owner,
                body="reply",
                client_message_id="y",
                parent_id=elsewhere.id,
            )

    def test_rejects_a_non_numeric_parent(self, world):
        with pytest.raises(ValidationError):
            send_message(
                room=world.room,
                sender=world.owner,
                body="reply",
                client_message_id="y",
                parent_id="banana",
            )

    def test_rejects_replying_to_a_tombstone(self, world):
        root = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="r"
        ).message
        delete_message(actor=world.owner, message=root)
        root.refresh_from_db()
        with pytest.raises(ValidationError):
            send_message(
                room=world.room,
                sender=world.owner,
                body="reply",
                client_message_id="y",
                parent_id=root.id,
            )

    def test_thread_replies_returns_root_and_ordered_replies(self, world):
        root = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="r"
        ).message
        for index in range(3):
            send_message(
                room=world.room,
                sender=world.member,
                body=f"reply {index}",
                client_message_id=f"a{index}",
                parent_id=root.id,
            )
        fetched_root, replies, truncated = thread_replies(
            user=world.member, room=world.room, parent_id=root.id
        )
        assert truncated is False
        assert fetched_root.id == root.id
        assert [reply.body for reply in replies] == ["reply 0", "reply 1", "reply 2"]

    def test_thread_replies_is_bounded_to_the_newest_window(self, world):
        root = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="r"
        ).message
        for index in range(6):
            send_message(
                room=world.room,
                sender=world.member,
                body=f"reply {index}",
                client_message_id=f"a{index}",
                parent_id=root.id,
            )
        _root, replies, truncated = thread_replies(
            user=world.member, room=world.room, parent_id=root.id, limit=2
        )
        assert truncated is True
        assert [reply.body for reply in replies] == ["reply 4", "reply 5"]

    def test_thread_replies_rejects_an_unauthorized_reader(self, world):
        root = send_message(
            room=world.private, sender=world.owner, body="root", client_message_id="r"
        ).message
        with pytest.raises(PermissionDenied):
            thread_replies(user=world.outsider, room=world.private, parent_id=root.id)

    def test_thread_replies_rejects_a_foreign_message(self, world):
        elsewhere = send_message(
            room=world.private, sender=world.owner, body="x", client_message_id="x"
        ).message
        with pytest.raises(ValidationError):
            thread_replies(user=world.member, room=world.room, parent_id=elsewhere.id)


# --- edit / delete / moderate --------------------------------------------------


class TestEditMessage:
    def _message(self, world):
        return send_message(
            room=world.room, sender=world.member, body="original", client_message_id="c1"
        ).message

    def test_author_can_edit(self, world):
        message = self._message(world)
        edited = edit_message(actor=world.member, message=message, body="updated")
        assert edited.body == "updated"
        assert edited.status == Message.Status.EDITED
        assert edited.edited_at is not None

    def test_edit_records_history(self, world):
        message = self._message(world)
        edit_message(actor=world.member, message=message, body="updated")
        record = MessageEdit.objects.get(message=message)
        assert record.previous_body == "original"
        assert record.new_body == "updated"

    def test_edit_advances_state_but_not_commit_sequence(self, world):
        message = self._message(world)
        edited = edit_message(actor=world.member, message=message, body="updated")
        world.room.refresh_from_db()
        assert edited.commit_seq == 1
        assert world.room.last_commit_seq == 1
        assert edited.room_state_seq == 2

    def test_a_no_op_edit_does_not_record_history(self, world):
        message = self._message(world)
        edit_message(actor=world.member, message=message, body="original")
        assert not MessageEdit.objects.filter(message=message).exists()

    def test_another_member_cannot_edit(self, world):
        message = self._message(world)
        with pytest.raises(PermissionDenied):
            edit_message(actor=world.owner, message=message, body="hijacked")

    def test_a_moderator_cannot_put_words_in_your_mouth(self, world):
        message = self._message(world)
        with pytest.raises(PermissionDenied):
            edit_message(actor=world.admin, message=message, body="fabricated")

    def test_outsider_cannot_edit(self, world):
        message = self._message(world)
        with pytest.raises(PermissionDenied):
            edit_message(actor=world.outsider, message=message, body="nope")

    def test_cannot_edit_a_tombstone(self, world):
        message = self._message(world)
        delete_message(actor=world.member, message=message)
        message.refresh_from_db()
        with pytest.raises(ValidationError):
            edit_message(actor=world.member, message=message, body="resurrected")

    def test_cannot_edit_after_the_window_closes(self, world, settings):
        settings.MESSAGE_EDIT_WINDOW_SECONDS = 60
        message = self._message(world)
        Message.objects.filter(pk=message.pk).update(
            created_at=timezone.now() - timedelta(hours=2)
        )
        message.refresh_from_db()
        with pytest.raises(PermissionDenied):
            edit_message(actor=world.member, message=message, body="too late")

    def test_zero_window_disables_the_check(self, world, settings):
        settings.MESSAGE_EDIT_WINDOW_SECONDS = 0
        message = self._message(world)
        Message.objects.filter(pk=message.pk).update(
            created_at=timezone.now() - timedelta(days=400)
        )
        message.refresh_from_db()
        assert edit_message(actor=world.member, message=message, body="fine").body == "fine"

    def test_rejects_empty_and_oversized_bodies(self, world, settings):
        message = self._message(world)
        with pytest.raises(ValidationError):
            edit_message(actor=world.member, message=message, body="  ")
        settings.MESSAGE_MAX_BODY_CHARS = 5
        with pytest.raises(ValidationError):
            edit_message(actor=world.member, message=message, body="way too long")

    def test_cannot_edit_in_an_archived_room(self, world):
        message = self._message(world)
        world.room.state = Room.State.ARCHIVED
        world.room.save(update_fields=["state"])
        message.refresh_from_db()
        with pytest.raises(PermissionDenied):
            edit_message(actor=world.member, message=message, body="nope")


class TestDeleteMessage:
    def _message(self, world):
        return send_message(
            room=world.room, sender=world.member, body="original", client_message_id="c1"
        ).message

    def test_author_delete_soft_deletes(self, world):
        message = delete_message(actor=world.member, message=self._message(world))
        assert message.status == Message.Status.SOFT_DELETED
        assert message.body == ""
        assert message.is_tombstone

    def test_moderator_delete_is_marked_as_moderation(self, world):
        message = delete_message(actor=world.admin, message=self._message(world))
        assert message.status == Message.Status.DELETED

    def test_the_original_text_survives_in_the_edit_trail(self, world):
        message = self._message(world)
        delete_message(actor=world.admin, message=message)
        assert MessageEdit.objects.get(message=message).previous_body == "original"

    def test_a_peer_cannot_delete(self, world):
        stranger = make_user("peer")
        add_to_workspace(world.workspace, stranger)
        add_to_room(world.room, stranger)
        with pytest.raises(PermissionDenied):
            delete_message(actor=stranger, message=self._message(world))

    def test_outsider_cannot_delete(self, world):
        with pytest.raises(PermissionDenied):
            delete_message(actor=world.outsider, message=self._message(world))

    def test_deleting_twice_is_idempotent(self, world):
        message = self._message(world)
        delete_message(actor=world.member, message=message)
        message.refresh_from_db()
        again = delete_message(actor=world.member, message=message)
        assert again.status == Message.Status.SOFT_DELETED
        assert MessageEdit.objects.filter(message=message).count() == 1


class TestModerateMessage:
    def test_moderator_can_hide(self, world):
        message = send_message(
            room=world.room, sender=world.member, body="spam", client_message_id="c1"
        ).message
        hidden = moderate_message(actor=world.admin, message=message)
        assert hidden.status == Message.Status.HIDDEN
        assert hidden.body == ""

    def test_member_cannot_moderate(self, world):
        message = send_message(
            room=world.room, sender=world.owner, body="spam", client_message_id="c1"
        ).message
        with pytest.raises(PermissionDenied):
            moderate_message(actor=world.member, message=message)

    def test_rejects_an_unsupported_status(self, world):
        message = send_message(
            room=world.room, sender=world.member, body="spam", client_message_id="c1"
        ).message
        with pytest.raises(ValidationError):
            moderate_message(actor=world.admin, message=message, status=Message.Status.VISIBLE)


# --- reactions ----------------------------------------------------------------


class TestReactions:
    def _message(self, world):
        return send_message(
            room=world.room, sender=world.owner, body="hi", client_message_id="c1"
        ).message

    def test_toggles_on_and_off(self, world):
        message = self._message(world)
        assert toggle_reaction(actor=world.member, message=message, emoji="👍")
        assert MessageReaction.objects.count() == 1
        assert not toggle_reaction(actor=world.member, message=message, emoji="👍")
        assert MessageReaction.objects.count() == 0

    def test_two_people_can_use_the_same_emoji(self, world):
        message = self._message(world)
        toggle_reaction(actor=world.member, message=message, emoji="👍")
        toggle_reaction(actor=world.owner, message=message, emoji="👍")
        assert MessageReaction.objects.count() == 2

    def test_rejects_empty_emoji(self, world):
        with pytest.raises(ValidationError):
            toggle_reaction(actor=world.member, message=self._message(world), emoji="  ")

    def test_rejects_overlong_emoji(self, world):
        with pytest.raises(ValidationError):
            toggle_reaction(actor=world.member, message=self._message(world), emoji="x" * 64)

    def test_rejects_control_characters(self, world):
        with pytest.raises(ValidationError):
            toggle_reaction(actor=world.member, message=self._message(world), emoji="a\nb")

    def test_read_only_member_cannot_react(self, world):
        with pytest.raises(PermissionDenied):
            toggle_reaction(actor=world.reader, message=self._message(world), emoji="👍")

    def test_cannot_react_to_a_tombstone(self, world):
        message = self._message(world)
        delete_message(actor=world.owner, message=message)
        message.refresh_from_db()
        with pytest.raises(ValidationError):
            toggle_reaction(actor=world.member, message=message, emoji="👍")

    def test_reacting_advances_the_state_sequence(self, world):
        message = self._message(world)
        toggle_reaction(actor=world.member, message=message, emoji="👍")
        message.refresh_from_db()
        assert message.room_state_seq == 2


# --- pins ---------------------------------------------------------------------


class TestPins:
    def _message(self, world):
        return send_message(
            room=world.room, sender=world.member, body="important", client_message_id="c1"
        ).message

    def test_moderator_can_pin_and_unpin(self, world):
        message = self._message(world)
        pinned = set_pinned(actor=world.owner, message=message, pinned=True)
        assert pinned.pinned_at is not None
        assert pinned.pinned_by_id == world.owner.id

        unpinned = set_pinned(actor=world.owner, message=pinned, pinned=False)
        assert unpinned.pinned_at is None
        assert unpinned.pinned_by_id is None

    def test_member_cannot_pin(self, world):
        with pytest.raises(PermissionDenied):
            set_pinned(actor=world.member, message=self._message(world), pinned=True)

    def test_cannot_pin_a_tombstone(self, world):
        message = self._message(world)
        delete_message(actor=world.member, message=message)
        message.refresh_from_db()
        with pytest.raises(ValidationError):
            set_pinned(actor=world.owner, message=message, pinned=True)

    def test_pinning_twice_is_idempotent(self, world):
        message = set_pinned(actor=world.owner, message=self._message(world), pinned=True)
        stamp = message.pinned_at
        again = set_pinned(actor=world.owner, message=message, pinned=True)
        assert again.pinned_at == stamp

    def test_pinned_messages_lists_only_live_pins(self, world):
        first = set_pinned(actor=world.owner, message=self._message(world), pinned=True)
        assert [m.id for m in pinned_messages(user=world.member, room=world.room)] == [first.id]

        moderate_message(actor=world.owner, message=first)
        assert pinned_messages(user=world.member, room=world.room) == []

    def test_pinned_messages_requires_access(self, world):
        with pytest.raises(PermissionDenied):
            pinned_messages(user=world.outsider, room=world.room)


# --- cursors and replay --------------------------------------------------------


class TestCursors:
    def test_record_delivered_is_monotonic(self, world):
        record_delivered(
            user=world.member, room=world.room, session_key="s1", seq=5, state_seq=5
        )
        cursor = record_delivered(
            user=world.member, room=world.room, session_key="s1", seq=2, state_seq=1
        )
        assert cursor.last_delivered_seq == 5
        assert cursor.last_state_seq == 5

    def test_record_ack_is_monotonic(self, world):
        record_ack(user=world.member, room=world.room, session_key="s1", seq=7)
        cursor = record_ack(user=world.member, room=world.room, session_key="s1", seq=3)
        assert cursor.last_acked_seq == 7

    def test_mark_read_is_monotonic(self, world):
        mark_read(user=world.member, room=world.room, seq=9)
        assert mark_read(user=world.member, room=world.room, seq=4).last_read_seq == 9

    def test_cursors_are_per_session(self, world):
        record_delivered(
            user=world.member, room=world.room, session_key="s1", seq=5, state_seq=5
        )
        record_delivered(
            user=world.member, room=world.room, session_key="s2", seq=1, state_seq=1
        )
        assert DeliveryCursor.objects.filter(user=world.member, room=world.room).count() == 2

    def test_last_read_is_unique_per_room(self, world):
        mark_read(user=world.member, room=world.room, seq=1)
        mark_read(user=world.member, room=world.room, seq=2)
        assert LastRead.objects.filter(user=world.member, room=world.room).count() == 1

    def test_purge_removes_only_stale_cursors(self, world):
        record_delivered(
            user=world.member, room=world.room, session_key="fresh", seq=1, state_seq=1
        )
        stale = record_delivered(
            user=world.member, room=world.room, session_key="stale", seq=1, state_seq=1
        )
        DeliveryCursor.objects.filter(pk=stale.pk).update(
            updated_at=timezone.now() - timedelta(days=90)
        )
        assert purge_stale_delivery_cursors(older_than_days=30) == 1
        assert DeliveryCursor.objects.filter(session_key="fresh").exists()


class TestReplay:
    def _fill(self, world, count=3, *, prefix="c"):
        return [
            send_message(
                room=world.room,
                sender=world.owner,
                body=f"m{prefix}{index}",
                client_message_id=f"{prefix}{index}",
            ).message
            for index in range(count)
        ]

    def test_first_connect_replays_everything(self, world):
        self._fill(world)
        messages, cursor, *_ = replay_for_cursor(
            user=world.member, room=world.room, session_key="s1"
        )
        assert len(messages) == 3
        assert cursor.last_delivered_seq == 0

    def test_replay_resumes_after_the_recorded_cursor(self, world):
        rows = self._fill(world)
        record_delivered(
            user=world.member,
            room=world.room,
            session_key="s1",
            seq=rows[0].commit_seq,
            state_seq=rows[0].room_state_seq,
        )
        messages, _, *_ = replay_for_cursor(user=world.member, room=world.room, session_key="s1")
        assert [m.id for m in messages] == [rows[1].id, rows[2].id]

    def test_a_client_cursor_that_is_too_high_is_ignored(self, world):
        rows = self._fill(world, count=2)
        record_delivered(
            user=world.member,
            room=world.room,
            session_key="s1",
            seq=rows[0].commit_seq,
            state_seq=rows[0].room_state_seq,
        )
        messages, _, *_ = replay_for_cursor(
            user=world.member, room=world.room, session_key="s1", client_claimed_seq=999
        )
        assert [m.id for m in messages] == [rows[1].id]

    def test_a_lower_client_cursor_widens_the_window(self, world):
        rows = self._fill(world, count=3)
        record_delivered(
            user=world.member,
            room=world.room,
            session_key="s1",
            seq=rows[2].commit_seq,
            state_seq=rows[2].room_state_seq,
        )
        messages, _, *_ = replay_for_cursor(
            user=world.member, room=world.room, session_key="s1", client_claimed_seq=0
        )
        assert len(messages) == 3

    def test_a_garbage_client_cursor_is_ignored(self, world):
        rows = self._fill(world, count=3)
        record_delivered(
            user=world.member,
            room=world.room,
            session_key="s1",
            seq=rows[1].commit_seq,
            state_seq=rows[1].room_state_seq,
        )
        messages, _, *_ = replay_for_cursor(
            user=world.member, room=world.room, session_key="s1", client_claimed_seq="banana"
        )
        # Garbage claim ignored: server cursor remains the watermark.
        assert [m.id for m in messages] == [rows[2].id]

    def test_a_negative_client_cursor_is_clamped(self, world):
        self._fill(world, count=1)
        messages, _, *_ = replay_for_cursor(
            user=world.member, room=world.room, session_key="s1", client_claimed_seq=-50
        )
        assert len(messages) == 1

    def test_replay_pages_commits_ascending_without_skipping(self, world):
        rows = self._fill(world, count=6)
        first, _, more_commits, more_state, _, commit_hw, state_hw = replay_for_cursor(
            user=world.member, room=world.room, session_key="s1", limit=2
        )
        assert [m.id for m in first] == [rows[0].id, rows[1].id]
        assert more_commits
        assert not more_state
        assert commit_hw == rows[1].commit_seq
        assert state_hw == rows[1].room_state_seq
        record_delivered(
            user=world.member,
            room=world.room,
            session_key="s1",
            seq=commit_hw,
            state_seq=state_hw,
        )
        second, _, more_commits, *_ = replay_for_cursor(
            user=world.member, room=world.room, session_key="s1", limit=2
        )
        assert [m.id for m in second] == [rows[2].id, rows[3].id]
        assert more_commits

    def test_an_edited_message_reappears_in_replay(self, world):
        rows = self._fill(world, count=1)
        record_delivered(
            user=world.member,
            room=world.room,
            session_key="s1",
            seq=rows[0].commit_seq,
            state_seq=rows[0].room_state_seq,
        )
        edit_message(actor=world.owner, message=rows[0], body="changed")
        messages, _, *_ = replay_for_cursor(user=world.member, room=world.room, session_key="s1")
        assert [m.id for m in messages] == [rows[0].id]

    def test_state_catchup_does_not_starve_older_edits(self, world):
        """Ascending state pages must not jump the watermark past unread dirty rows."""
        rows = self._fill(world, count=3)
        record_delivered(
            user=world.member,
            room=world.room,
            session_key="s1",
            seq=rows[-1].commit_seq,
            state_seq=rows[-1].room_state_seq,
        )
        for index, row in enumerate(rows):
            edit_message(actor=world.owner, message=row, body=f"edit-{index}")
        # Burst of new commits after the edits.
        self._fill(world, count=5, prefix="burst")
        first_page, cursor, more_commits, more_state, _, commit_hw, state_hw = replay_for_cursor(
            user=world.member, room=world.room, session_key="s1", limit=2
        )
        assert more_commits or more_state
        # Oldest dirty rows must appear first (ascending room_state_seq).
        assert rows[0].id in {m.id for m in first_page}
        record_delivered(
            user=world.member,
            room=world.room,
            session_key="s1",
            seq=commit_hw,
            state_seq=state_hw,
        )
        second_page, _, more_commits, more_state, _, commit_hw, state_hw = replay_for_cursor(
            user=world.member, room=world.room, session_key="s1", limit=2
        )
        seen = {m.id for m in first_page} | {m.id for m in second_page}
        assert rows[1].id in seen

    def test_mixed_commit_and_state_pages_do_not_leap_state_watermark(self, world):
        rows = self._fill(world, count=3)
        record_delivered(
            user=world.member,
            room=world.room,
            session_key="s1",
            seq=rows[-1].commit_seq,
            state_seq=rows[-1].room_state_seq,
        )
        for index, row in enumerate(rows):
            edit_message(actor=world.owner, message=row, body=f"edit-{index}")
        newer = self._fill(world, count=2, prefix="newer")
        # Dirty state is drained before new commits.
        page, _, more_commits, more_state, _, commit_hw, state_hw = replay_for_cursor(
            user=world.member, room=world.room, session_key="s1", limit=1
        )
        assert more_state and more_commits
        assert commit_hw == 0
        rows[0].refresh_from_db()
        assert state_hw == rows[0].room_state_seq
        assert newer[0].id not in {m.id for m in page}
        record_delivered(
            user=world.member,
            room=world.room,
            session_key="s1",
            seq=commit_hw,
            state_seq=state_hw,
        )
        page2, _, _mc, _ms, _lb, commit_hw2, state_hw2 = replay_for_cursor(
            user=world.member, room=world.room, session_key="s1", limit=1
        )
        rows[1].refresh_from_db()
        assert state_hw2 == rows[1].room_state_seq
        assert rows[1].id in {m.id for m in page2}

    def test_replay_requires_access(self, world):
        with pytest.raises(PermissionDenied):
            replay_for_cursor(user=world.outsider, room=world.room, session_key="s1")

    def test_live_delivery_advances_commit_contiguously_only(self, world):
        rows = self._fill(world, count=3)
        cursor = record_delivered_live(
            user=world.member, room=world.room, session_key="live", seq=rows[0].commit_seq
        )
        assert cursor.last_delivered_seq == rows[0].commit_seq
        # A gapped live fragment must not leap the watermark.
        cursor = record_delivered_live(
            user=world.member, room=world.room, session_key="live", seq=rows[2].commit_seq
        )
        assert cursor.last_delivered_seq == rows[0].commit_seq
        cursor = record_delivered_live(
            user=world.member, room=world.room, session_key="live", seq=rows[1].commit_seq
        )
        assert cursor.last_delivered_seq == rows[1].commit_seq

    def test_live_delivery_does_not_advance_state_watermark(self, world):
        rows = self._fill(world, count=1)
        record_delivered(
            user=world.member,
            room=world.room,
            session_key="live",
            seq=0,
            state_seq=0,
        )
        edit_message(actor=world.owner, message=rows[0], body="edited")
        rows[0].refresh_from_db()
        cursor = record_delivered_live(
            user=world.member,
            room=world.room,
            session_key="live",
            seq=rows[0].commit_seq,
        )
        assert cursor.last_state_seq == 0
        assert cursor.last_delivered_seq == rows[0].commit_seq


# --- mentions and notifications -------------------------------------------------


class TestMentions:
    def test_extracts_distinct_handles_in_order(self):
        assert extract_handles("@alice @bob @alice hi") == ["alice", "bob"]

    def test_ignores_email_addresses(self):
        assert extract_handles("write to bob@example.com") == []

    def test_strips_trailing_punctuation(self):
        assert extract_handles("ping @alice.") == ["alice"]

    def test_handles_empty_input(self):
        assert extract_handles("") == []
        assert extract_handles(None) == []

    def test_resolves_only_people_who_can_see_the_room(self, world):
        users, broadcast = resolve_mentions("@outsider @member", room=world.room)
        assert [user.username for user in users] == ["member"]
        assert not broadcast

    def test_resolution_is_case_insensitive(self, world):
        users, _ = resolve_mentions("@Member", room=world.room)
        assert [user.username for user in users] == ["member"]

    def test_excludes_the_sender(self, world):
        users, _ = resolve_mentions(
            "@member @owner", room=world.room, exclude_user_ids=[world.member.id]
        )
        assert [user.username for user in users] == ["owner"]

    def test_broadcast_reaches_the_room_audience(self, world):
        users, broadcast = resolve_mentions(
            "@here standup", room=world.room, exclude_user_ids=[world.owner.id]
        )
        assert broadcast
        assert world.owner not in users
        assert world.member in users

    def test_private_room_broadcast_is_limited_to_members(self, world):
        users, broadcast = resolve_mentions("@channel", room=world.private)
        assert broadcast
        assert world.reader not in users

    def test_inactive_users_are_skipped(self, world):
        world.member.is_active = False
        world.member.save(update_fields=["is_active"])
        users, _ = resolve_mentions("@member", room=world.room)
        assert users == []

    def test_no_mentions_returns_empty(self, world):
        assert resolve_mentions("nothing here", room=world.room) == ([], False)


class TestNotifications:
    def test_a_mention_creates_an_inbox_row(self, world):
        send_message(
            room=world.room,
            sender=world.owner,
            body="ping @member",
            client_message_id="c1",
        )
        notification = Notification.objects.get(user=world.member)
        assert notification.kind == Notification.Kind.MENTION
        assert notification.actor_id == world.owner.id

    def test_mentioning_yourself_is_not_a_notification(self, world):
        send_message(
            room=world.room, sender=world.owner, body="@owner note", client_message_id="c1"
        )
        assert not Notification.objects.filter(user=world.owner).exists()

    def test_a_reply_notifies_the_thread_author(self, world):
        root = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="r"
        ).message
        send_message(
            room=world.room,
            sender=world.member,
            body="reply",
            client_message_id="a",
            parent_id=root.id,
        )
        assert Notification.objects.filter(
            user=world.owner, kind=Notification.Kind.REPLY
        ).exists()

    def test_replying_to_yourself_is_not_a_notification(self, world):
        root = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="r"
        ).message
        send_message(
            room=world.room,
            sender=world.owner,
            body="reply",
            client_message_id="a",
            parent_id=root.id,
        )
        assert not Notification.objects.filter(user=world.owner).exists()

    def test_a_mention_wins_over_a_reply_for_the_same_person(self, world):
        root = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="r"
        ).message
        send_message(
            room=world.room,
            sender=world.member,
            body="@owner see this",
            client_message_id="a",
            parent_id=root.id,
        )
        assert Notification.objects.filter(user=world.owner).count() == 1
        assert Notification.objects.get(user=world.owner).kind == Notification.Kind.MENTION

    def test_replaying_a_send_does_not_double_notify(self, world):
        for _ in range(2):
            send_message(
                room=world.room,
                sender=world.owner,
                body="ping @member",
                client_message_id="c1",
            )
        assert Notification.objects.filter(user=world.member).count() == 1

    def test_unread_count_and_marking_read(self, world):
        send_message(
            room=world.room, sender=world.owner, body="@member hi", client_message_id="c1"
        )
        assert unread_notification_count(world.member) == 1
        assert mark_notifications_read(user=world.member) == 1
        assert unread_notification_count(world.member) == 0

    def test_marking_read_can_be_scoped_to_a_room(self, world):
        send_message(
            room=world.room, sender=world.owner, body="@member hi", client_message_id="c1"
        )
        send_message(
            room=world.private, sender=world.owner, body="@member hi", client_message_id="c2"
        )
        assert mark_notifications_read(user=world.member, room=world.room) == 1
        assert unread_notification_count(world.member) == 1

    def test_user_group_name_is_stable(self):
        assert user_group_name(7) == "user_7"

    def test_notification_helpers(self, world):
        send_message(
            room=world.room, sender=world.owner, body="@member hi", client_message_id="c1"
        )
        notification = Notification.objects.get(user=world.member)
        assert not notification.is_read
        assert "mention" in str(notification)


# --- search --------------------------------------------------------------------


class TestSearch:
    def test_normalizes_and_truncates_the_query(self):
        assert normalize_query("  hello  ") == "hello"
        assert len(normalize_query("x" * 500)) == 200
        assert normalize_query(None) == ""

    def test_short_queries_return_nothing(self, world):
        send_message(room=world.room, sender=world.owner, body="a", client_message_id="c1")
        assert not search_messages(user=world.member, query="a")

    def test_finds_matching_messages(self, world):
        send_message(
            room=world.room, sender=world.owner, body="deployment plan", client_message_id="c1"
        )
        results = search_messages(user=world.member, query="deploy")
        assert [m.body for m in results.messages] == ["deployment plan"]

    def test_is_case_insensitive(self, world):
        send_message(
            room=world.room, sender=world.owner, body="Deployment", client_message_id="c1"
        )
        assert search_messages(user=world.member, query="deployment")

    def test_never_leaks_rooms_the_user_cannot_read(self, world):
        send_message(
            room=world.private, sender=world.owner, body="secret plan", client_message_id="c1"
        )
        assert not search_messages(user=world.reader, query="secret")
        assert search_messages(user=world.member, query="secret")

    def test_scoping_to_a_room_narrows_results(self, world):
        send_message(room=world.room, sender=world.owner, body="alpha", client_message_id="c1")
        send_message(
            room=world.private, sender=world.owner, body="alpha", client_message_id="c2"
        )
        assert len(search_messages(user=world.member, query="alpha").messages) == 2
        assert len(
            search_messages(user=world.member, query="alpha", room=world.room).messages
        ) == 1

    def test_excludes_tombstones(self, world):
        message = send_message(
            room=world.room, sender=world.owner, body="regrettable", client_message_id="c1"
        ).message
        delete_message(actor=world.owner, message=message)
        assert not search_messages(user=world.member, query="regrettable")

    def test_can_filter_by_sender(self, world):
        send_message(room=world.room, sender=world.owner, body="alpha", client_message_id="c1")
        send_message(room=world.room, sender=world.member, body="alpha", client_message_id="c2")
        results = search_messages(user=world.member, query="alpha", sender=world.owner)
        assert len(results.messages) == 1

    def test_reports_truncation(self, world):
        for index in range(4):
            send_message(
                room=world.room,
                sender=world.owner,
                body=f"alpha {index}",
                client_message_id=f"c{index}",
            )
        results = search_messages(user=world.member, query="alpha", limit=2)
        assert results.truncated
        assert len(results.messages) == 2

    def test_wildcards_are_literal(self, world):
        send_message(room=world.room, sender=world.owner, body="100% done", client_message_id="c1")
        send_message(room=world.room, sender=world.owner, body="nothing", client_message_id="c2")
        assert len(search_messages(user=world.member, query="100%").messages) == 1


# --- attachments ----------------------------------------------------------------


class TestAttachmentHelpers:
    def test_sanitizes_path_traversal(self):
        assert attachment_service.sanitize_filename("../../etc/passwd") == "passwd"

    def test_sanitizes_unsafe_characters(self):
        assert attachment_service.sanitize_filename("re;port<>.png") == "re_port_.png"

    def test_falls_back_for_an_empty_name(self):
        assert attachment_service.sanitize_filename("") == "upload"
        assert attachment_service.sanitize_filename("...") == "upload"

    def test_truncates_long_names(self):
        assert len(attachment_service.sanitize_filename("a" * 500)) <= 200

    def test_content_type_comes_from_the_extension(self):
        assert attachment_service.resolve_content_type("a.PNG") == "image/png"
        assert attachment_service.resolve_content_type("a.exe") == ""


class TestCreateAttachment:
    def test_stores_metadata(self, world):
        attachment = attachment_service.create_attachment(
            uploader=world.member, room=world.room, upload=png()
        )
        assert attachment.original_name == "shot.png"
        assert attachment.content_type == "image/png"
        assert attachment.size_bytes > 0
        assert attachment.is_image
        assert attachment.message_id is None

    def test_rejects_a_disallowed_extension(self, world):
        upload = SimpleUploadedFile("payload.exe", b"MZ", content_type="image/png")
        with pytest.raises(ValidationError):
            attachment_service.create_attachment(
                uploader=world.member, room=world.room, upload=upload
            )

    def test_rejects_an_oversized_file(self, world, settings):
        settings.ATTACHMENT_MAX_BYTES = 10
        with pytest.raises(ValidationError):
            attachment_service.create_attachment(
                uploader=world.member, room=world.room, upload=png(size=1000)
            )

    def test_rejects_an_empty_file(self, world):
        upload = SimpleUploadedFile("empty.png", b"", content_type="image/png")
        with pytest.raises(ValidationError):
            attachment_service.create_attachment(
                uploader=world.member, room=world.room, upload=upload
            )

    def test_rejects_a_missing_file(self, world):
        with pytest.raises(ValidationError):
            attachment_service.create_attachment(
                uploader=world.member, room=world.room, upload=None
            )

    def test_rejects_an_uploader_without_write_access(self, world):
        with pytest.raises(PermissionDenied):
            attachment_service.create_attachment(
                uploader=world.reader, room=world.room, upload=png()
            )

    def test_malware_scanner_rejects_on_nonzero_exit(self, world, settings):
        settings.ATTACHMENT_SCAN_COMMAND = (
            "cmd /c exit /b 2" if os.name == "nt" else "false"
        )
        with pytest.raises(ValidationError, match="malware"):
            attachment_service.create_attachment(
                uploader=world.member, room=world.room, upload=png()
            )

    def test_malware_scanner_allows_clean_files(self, world, settings):
        settings.ATTACHMENT_SCAN_COMMAND = (
            "cmd /c exit /b 0" if os.name == "nt" else "true"
        )
        attachment = attachment_service.create_attachment(
            uploader=world.member, room=world.room, upload=png()
        )
        assert attachment.pk

    def test_human_size_is_readable(self, world):
        attachment = attachment_service.create_attachment(
            uploader=world.member, room=world.room, upload=png()
        )
        assert attachment.human_size.endswith(" B")
        attachment.size_bytes = 5 * 1024 * 1024
        assert attachment.human_size == "5.0 MB"

    def test_str_is_the_original_name(self, world):
        attachment = attachment_service.create_attachment(
            uploader=world.member, room=world.room, upload=png()
        )
        assert str(attachment) == "shot.png"


class TestClaimAttachments:
    def _pending(self, world, uploader=None):
        return attachment_service.create_attachment(
            uploader=uploader or world.member, room=world.room, upload=png()
        )

    def test_send_claims_the_uploads(self, world):
        attachment = self._pending(world)
        result = send_message(
            room=world.room,
            sender=world.member,
            body="see this",
            client_message_id="c1",
            attachment_ids=[attachment.id],
        )
        attachment.refresh_from_db()
        assert attachment.message_id == result.message.id

    def test_a_file_only_message_is_allowed(self, world):
        attachment = self._pending(world)
        result = send_message(
            room=world.room,
            sender=world.member,
            body="",
            client_message_id="c1",
            attachment_ids=[attachment.id],
        )
        assert result.created
        assert result.message.body == ""

    def test_cannot_claim_someone_elses_upload(self, world):
        attachment = self._pending(world, uploader=world.owner)
        with pytest.raises(ValidationError):
            send_message(
                room=world.room,
                sender=world.member,
                body="mine now",
                client_message_id="c1",
                attachment_ids=[attachment.id],
            )
        attachment.refresh_from_db()
        assert attachment.message_id is None

    def test_cannot_claim_an_already_attached_upload(self, world):
        attachment = self._pending(world)
        first = send_message(
            room=world.room,
            sender=world.member,
            body="one",
            client_message_id="c1",
            attachment_ids=[attachment.id],
        ).message
        with pytest.raises(ValidationError):
            send_message(
                room=world.room,
                sender=world.member,
                body="two",
                client_message_id="c2",
                attachment_ids=[attachment.id],
            )
        attachment.refresh_from_db()
        assert attachment.message_id == first.id

    def test_rejects_non_numeric_ids(self, world):
        with pytest.raises(ValidationError):
            send_message(
                room=world.room,
                sender=world.member,
                body="hi",
                client_message_id="c1",
                attachment_ids=["banana"],
            )

    def test_empty_list_is_a_no_op(self, world):
        assert attachment_service.claim_attachments(
            message=None, uploader=world.member, attachment_ids=[]
        ) == []


# --- models --------------------------------------------------------------------


class TestMessageModel:
    def test_reaction_summary_groups_and_sorts(self, world):
        message = send_message(
            room=world.room, sender=world.owner, body="hi", client_message_id="c1"
        ).message
        toggle_reaction(actor=world.member, message=message, emoji="👍")
        toggle_reaction(actor=world.owner, message=message, emoji="👍")
        toggle_reaction(actor=world.admin, message=message, emoji="🎉")

        summary = Message.objects.prefetch_related("reactions").get(pk=message.pk).reaction_summary
        assert summary == [{"emoji": "👍", "count": 2}, {"emoji": "🎉", "count": 1}]

    def test_thread_helpers(self, world):
        root = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="r"
        ).message
        reply = send_message(
            room=world.room,
            sender=world.member,
            body="reply",
            client_message_id="a",
            parent_id=root.id,
        ).message
        root.refresh_from_db()
        assert root.is_thread_root
        assert root.thread_root_id == root.id
        assert reply.thread_root_id == root.id
        assert not reply.is_thread_root

    def test_str_shows_room_and_sequence(self, world):
        message = send_message(
            room=world.room, sender=world.owner, body="hi", client_message_id="c1"
        ).message
        assert "#1" in str(message)

    def test_related_model_strings(self, world):
        message = send_message(
            room=world.room, sender=world.member, body="hi", client_message_id="c1"
        ).message
        edit_message(actor=world.member, message=message, body="edited")
        toggle_reaction(actor=world.member, message=message, emoji="👍")
        record_delivered(
            user=world.member, room=world.room, session_key="s1", seq=1, state_seq=1
        )
        mark_read(user=world.member, room=world.room, seq=1)

        assert "edit of message" in str(MessageEdit.objects.first())
        assert "👍" in str(MessageReaction.objects.first())
        assert "cursor" in str(DeliveryCursor.objects.first())
        assert "last read" in str(LastRead.objects.first())


# --- templates ------------------------------------------------------------------


class TestFragments:
    def test_user_content_is_escaped(self, world):
        message = send_message(
            room=world.room,
            sender=world.owner,
            body="<script>alert('xss')</script>",
            client_message_id="c1",
        ).message
        html = render_to_string("chat/partials/message_row.html", {"message": message})
        assert "&lt;script&gt;" in html
        assert "<script>alert" not in html

    def test_created_fragment_appends_to_the_timeline(self, world):
        message = send_message(
            room=world.room, sender=world.owner, body="hello", client_message_id="c1"
        ).message
        html = render_to_string("chat/partials/message_created.html", {"message": message})
        assert 'hx-swap-oob="beforeend:#message-list"' in html
        assert f'data-message-id="{message.id}"' in html

    def test_a_reply_fragment_targets_the_thread_panel(self, world):
        root = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="r"
        ).message
        reply = send_message(
            room=world.room,
            sender=world.member,
            body="reply",
            client_message_id="a",
            parent_id=root.id,
        ).message
        html = render_to_string("chat/partials/message_created.html", {"message": reply})
        assert 'hx-swap-oob="beforeend:#thread-body"' in html

    def test_updated_fragment_replaces_the_row_in_place(self, world):
        message = send_message(
            room=world.room, sender=world.owner, body="hello", client_message_id="c1"
        ).message
        html = render_to_string("chat/partials/message_updated.html", {"message": message})
        assert f'hx-swap-oob="outerHTML:#timeline-msg-{message.id}"' in html
        assert f'thread-msg-{message.id}' not in html

    def test_tombstones_hide_the_body(self, world):
        message = send_message(
            room=world.room, sender=world.owner, body="regrettable", client_message_id="c1"
        ).message
        delete_message(actor=world.owner, message=message)
        message.refresh_from_db()
        html = render_to_string("chat/partials/message_row.html", {"message": message})
        assert "regrettable" not in html
        assert "This message was removed." in html

    def test_error_notice_carries_its_kind(self):
        html = render_to_string(
            "chat/partials/notice.html", {"message": "nope", "kind": "error"}
        )
        assert 'data-kind="error"' in html
        assert 'hx-swap-oob="true"' in html
        assert 'role="alert"' in html


# --- views ----------------------------------------------------------------------


class TestMessageViews:
    def _login(self, client, user):
        client.login(username=user.username, password=TEST_PASSWORD)

    def test_search_page_renders(self, client, world):
        send_message(
            room=world.room, sender=world.owner, body="deployment", client_message_id="c1"
        )
        self._login(client, world.member)
        response = client.get(reverse("search"), {"q": "deploy"})
        assert response.status_code == 200
        assert b"deployment" in response.content

    def test_search_returns_a_fragment_for_htmx(self, client, world):
        self._login(client, world.member)
        response = client.get(
            reverse("search"), {"q": "deploy"}, headers={"hx-request": "true"}
        )
        assert b"<html" not in response.content

    def test_search_ignores_an_unauthorized_room_scope(self, client, world):
        send_message(room=world.room, sender=world.owner, body="alpha", client_message_id="c1")
        self._login(client, world.reader)
        response = client.get(reverse("search"), {"q": "alpha", "room": world.private.id})
        assert response.context["room"] is None
        assert b"alpha" in response.content

    def test_search_tolerates_a_junk_room_parameter(self, client, world):
        self._login(client, world.member)
        assert client.get(reverse("search"), {"q": "a b", "room": "xyz"}).status_code == 200

    def test_inbox_lists_notifications(self, client, world):
        send_message(
            room=world.room, sender=world.owner, body="@member ping", client_message_id="c1"
        )
        self._login(client, world.member)
        response = client.get(reverse("inbox"))
        assert response.status_code == 200
        assert b"Mention" in response.content

    def test_inbox_hides_rooms_the_user_lost_access_to(self, client, world):
        send_message(
            room=world.private, sender=world.owner, body="@member ping", client_message_id="c1"
        )
        self._login(client, world.member)
        assert b"secret" in client.get(reverse("inbox")).content

        RoomMembership.objects.filter(room=world.private, user=world.member).delete()
        assert b"secret" not in client.get(reverse("inbox")).content

    def test_marking_the_inbox_read(self, client, world):
        send_message(
            room=world.room, sender=world.owner, body="@member ping", client_message_id="c1"
        )
        self._login(client, world.member)
        client.post(reverse("inbox_mark_read"))
        assert unread_notification_count(world.member) == 0

    def test_marking_read_scoped_to_a_room(self, client, world):
        send_message(
            room=world.room, sender=world.owner, body="@member ping", client_message_id="c1"
        )
        send_message(
            room=world.private, sender=world.owner, body="@member ping", client_message_id="c2"
        )
        self._login(client, world.member)
        client.post(reverse("inbox_mark_read"), {"room": world.room.id})
        assert unread_notification_count(world.member) == 1

    def test_attachment_upload_returns_a_chip(self, client, world):
        self._login(client, world.member)
        response = client.post(
            reverse("attachment_upload", args=[world.room.id]), {"file": png()}
        )
        assert response.status_code == 201
        assert b"data-attachment-id" in response.content

    def test_attachment_upload_rejects_a_bad_type(self, client, world):
        self._login(client, world.member)
        response = client.post(
            reverse("attachment_upload", args=[world.room.id]),
            {"file": SimpleUploadedFile("x.exe", b"MZ", content_type="image/png")},
        )
        assert response.status_code == 400
        assert b"not supported" in response.content

    def test_attachment_upload_is_forbidden_for_outsiders(self, client, world):
        self._login(client, world.outsider)
        response = client.post(
            reverse("attachment_upload", args=[world.room.id]), {"file": png()}
        )
        assert response.status_code == 403

    def test_attachment_download_serves_members(self, client, world):
        self._login(client, world.member)
        client.post(reverse("attachment_upload", args=[world.room.id]), {"file": png()})
        attachment = Attachment.objects.latest("id")
        response = client.get(reverse("attachment_download", args=[attachment.id]))
        assert response.status_code == 200
        assert response["X-Content-Type-Options"] == "nosniff"
        response.close()

    def test_attachment_download_is_hidden_from_outsiders(self, client, world):
        self._login(client, world.member)
        client.post(reverse("attachment_upload", args=[world.room.id]), {"file": png()})
        attachment = Attachment.objects.latest("id")

        self._login(client, world.outsider)
        assert client.get(reverse("attachment_download", args=[attachment.id])).status_code == 404

    def test_attachment_download_404s_once_its_message_is_redacted(self, client, world):
        self._login(client, world.member)
        client.post(reverse("attachment_upload", args=[world.room.id]), {"file": png()})
        attachment = Attachment.objects.latest("id")
        message = send_message(
            room=world.room,
            sender=world.member,
            body="see",
            client_message_id="c1",
            attachment_ids=[attachment.id],
        ).message
        delete_message(actor=world.member, message=message)
        assert client.get(reverse("attachment_download", args=[attachment.id])).status_code == 404

    def test_attachment_download_404s_when_the_blob_is_gone(self, client, world):
        self._login(client, world.member)
        client.post(reverse("attachment_upload", args=[world.room.id]), {"file": png()})
        attachment = Attachment.objects.latest("id")
        attachment.file.storage.delete(attachment.file.name)
        assert client.get(reverse("attachment_download", args=[attachment.id])).status_code == 404

    def test_pin_endpoint_requires_a_moderator(self, client, world):
        message = send_message(
            room=world.room, sender=world.member, body="hi", client_message_id="c1"
        ).message
        self._login(client, world.member)
        assert client.post(
            reverse("message_pin", args=[message.id]), {"pinned": "1"}
        ).status_code == 403

    def test_pin_endpoint_refuses_an_offsite_redirect(self, client, world):
        message = send_message(
            room=world.room, sender=world.member, body="hi", client_message_id="c1"
        ).message
        self._login(client, world.owner)
        response = client.post(
            reverse("message_pin", args=[message.id]),
            {"pinned": "1", "next": "https://evil.example.com/"},
        )
        assert response["Location"] == f"/rooms/{world.room.id}/"

    def test_pin_endpoint_honours_a_local_redirect(self, client, world):
        message = send_message(
            room=world.room, sender=world.member, body="hi", client_message_id="c1"
        ).message
        self._login(client, world.owner)
        response = client.post(
            reverse("message_pin", args=[message.id]),
            {"pinned": "1", "next": "/inbox/"},
        )
        assert response["Location"] == "/inbox/"

    def test_pins_panel_renders(self, client, world):
        message = send_message(
            room=world.room, sender=world.member, body="important", client_message_id="c1"
        ).message
        set_pinned(actor=world.owner, message=message, pinned=True)
        self._login(client, world.member)
        response = client.get(reverse("room_pins", args=[world.room.id]))
        assert response.status_code == 200
        assert b"important" in response.content


class TestMessageAdminPermissions:
    def test_readonly_admin_denies_add_and_change(self):
        from django.contrib import admin
        from django.test import RequestFactory

        from messages.admin import ReadOnlyAdmin
        from messages.models import MessageEdit

        model_admin = ReadOnlyAdmin(MessageEdit, admin.site)
        request = RequestFactory().get("/")
        assert model_admin.has_add_permission(request) is False
        assert model_admin.has_change_permission(request) is False
        assert model_admin.has_change_permission(request, obj=MessageEdit()) is False

    def test_message_admin_denies_add(self):
        from django.contrib import admin
        from django.test import RequestFactory

        from messages.models import Message

        model_admin = admin.site._registry[Message]
        assert model_admin.has_add_permission(RequestFactory().get("/")) is False
