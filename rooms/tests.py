"""Room models, authorization policy, selectors, services, and views."""

from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from conftest import TEST_PASSWORD, add_to_room, add_to_workspace, make_room, make_user, make_workspace
from messages.services import send_message
from rooms import services
from rooms.models import Room, RoomMembership, dm_key_for
from rooms.policies import (
    access_for,
    can_manage_room,
    can_moderate_room,
    can_send_message,
    can_view_room,
    is_workspace_admin,
    workspace_role,
)
from rooms.selectors import rooms_for_user, visible_rooms_queryset
from workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db


# --- models -------------------------------------------------------------------


class TestRoomModel:
    def test_group_name_is_scoped_to_workspace_and_room(self, world):
        expected = f"workspace_{world.workspace.id}_room_{world.room.id}"
        assert world.room.group_name == expected

    def test_slug_is_generated_and_unique_per_workspace(self, world):
        second = make_room(world.workspace, world.owner, name="General")
        assert world.room.slug == "general"
        assert second.slug == "general-2"

    def test_same_slug_may_exist_in_another_workspace(self, world):
        other_owner = make_user("other")
        other_workspace = make_workspace(other_owner, name="Other")
        other_room = make_room(other_workspace, other_owner, name="general")
        assert other_room.slug == "general"

    def test_is_writable_covers_active_and_locked(self, world):
        assert world.room.is_writable
        world.room.state = Room.State.LOCKED
        assert world.room.is_writable
        world.room.state = Room.State.ARCHIVED
        assert not world.room.is_writable

    def test_str_includes_workspace_and_name(self, world):
        assert "general" in str(world.room)
        assert world.workspace.name in str(world.room)

    def test_membership_str(self, world):
        membership = RoomMembership.objects.get(room=world.room, user=world.member)
        assert "member" in str(membership)

    def test_display_name_falls_back_for_dms(self, world):
        dm = Room.objects.create(
            workspace=world.workspace,
            name="",
            room_type=Room.Type.DM,
            dm_key="1:2",
            created_by=world.owner,
        )
        assert dm.display_name == "Direct message"


class TestDmKey:
    def test_is_order_independent(self):
        assert dm_key_for([2, 1]) == dm_key_for([1, 2])

    def test_deduplicates(self):
        assert dm_key_for([1, 1, 2]) == "1:2"


# --- policies -----------------------------------------------------------------


class TestAccessFor:
    def test_anonymous_gets_empty_access(self, world):
        from django.contrib.auth.models import AnonymousUser

        access = access_for(AnonymousUser(), world.room)
        assert access.workspace_role is None
        assert not access.is_workspace_admin

    def test_none_user_is_handled(self, world):
        assert access_for(None, world.room).workspace_role is None

    def test_resolves_both_memberships(self, world):
        access = access_for(world.member, world.room)
        assert access.workspace_role == WorkspaceMembership.Role.MEMBER
        assert access.room_role == RoomMembership.Role.PARTICIPANT
        assert access.is_member_of_room

    def test_outsider_has_no_workspace_role(self, world):
        assert access_for(world.outsider, world.room).workspace_role is None

    def test_suspended_membership_is_not_active(self, world):
        membership = WorkspaceMembership.objects.get(workspace=world.workspace, user=world.member)
        membership.status = WorkspaceMembership.Status.SUSPENDED
        membership.save(update_fields=["status"])
        assert access_for(world.member, world.room).workspace_role is None

    def test_is_muted_reflects_the_future_only(self, world):
        membership = RoomMembership.objects.get(room=world.room, user=world.member)
        membership.muted_until = timezone.now() - timedelta(minutes=1)
        membership.save(update_fields=["muted_until"])
        assert not access_for(world.member, world.room).is_muted

        membership.muted_until = timezone.now() + timedelta(minutes=1)
        membership.save(update_fields=["muted_until"])
        assert access_for(world.member, world.room).is_muted

    def test_moderator_is_workspace_or_room_admin(self, world):
        assert access_for(world.admin, world.room).is_moderator
        assert access_for(world.owner, world.room).is_moderator
        assert not access_for(world.reader, world.room).is_moderator


class TestCanViewRoom:
    def test_public_room_is_visible_to_any_workspace_member(self, world):
        stranger = make_user("stranger")
        add_to_workspace(world.workspace, stranger)
        assert can_view_room(stranger, world.room)

    def test_private_room_requires_membership(self, world):
        stranger = make_user("stranger")
        add_to_workspace(world.workspace, stranger)
        assert not can_view_room(stranger, world.private)
        assert can_view_room(world.member, world.private)

    def test_workspace_admin_sees_private_rooms(self, world):
        assert can_view_room(world.admin, world.private)

    def test_outsider_sees_nothing(self, world):
        assert not can_view_room(world.outsider, world.room)
        assert not can_view_room(world.outsider, world.private)

    def test_suspended_workspace_hides_everything(self, world):
        world.workspace.status = Workspace.Status.SUSPENDED
        world.workspace.save(update_fields=["status"])
        world.room.refresh_from_db()
        assert not can_view_room(world.owner, world.room)

    def test_deleted_room_is_admin_only(self, world):
        world.room.state = Room.State.DELETED
        world.room.save(update_fields=["state"])
        assert not can_view_room(world.member, world.room)
        assert can_view_room(world.admin, world.room)


class TestCanSendMessage:
    def test_participant_can_send(self, world):
        assert can_send_message(world.member, world.room)

    def test_read_only_member_cannot_send_in_a_public_room(self, world):
        assert can_view_room(world.reader, world.room)
        assert not can_send_message(world.reader, world.room)

    def test_muted_member_cannot_send(self, world):
        membership = RoomMembership.objects.get(room=world.room, user=world.member)
        membership.muted_until = timezone.now() + timedelta(hours=1)
        membership.save(update_fields=["muted_until"])
        assert not can_send_message(world.member, world.room)

    def test_muted_workspace_admin_is_not_exempt(self, world):
        add_to_room(world.room, world.admin, RoomMembership.Role.PARTICIPANT,
                    muted_until=timezone.now() + timedelta(hours=1))
        assert not can_send_message(world.admin, world.room)

    def test_archived_room_rejects_everyone(self, world):
        world.room.state = Room.State.ARCHIVED
        world.room.save(update_fields=["state"])
        assert not can_send_message(world.owner, world.room)
        assert not can_send_message(world.admin, world.room)

    def test_locked_room_allows_only_moderators(self, world):
        world.room.state = Room.State.LOCKED
        world.room.save(update_fields=["state"])
        assert can_send_message(world.owner, world.room)
        assert can_send_message(world.admin, world.room)
        assert not can_send_message(world.member, world.room)

    def test_private_room_requires_a_writing_role(self, world):
        assert can_send_message(world.member, world.private)
        assert not can_send_message(world.reader, world.private)

    def test_workspace_admin_can_write_in_a_private_room(self, world):
        assert can_send_message(world.admin, world.private)


class TestModerationPolicy:
    def test_moderators_are_room_and_workspace_admins(self, world):
        assert can_moderate_room(world.owner, world.room)
        assert can_moderate_room(world.admin, world.room)
        assert not can_moderate_room(world.member, world.room)

    def test_manage_is_the_same_as_moderate(self, world):
        assert can_manage_room(world.owner, world.room) == can_moderate_room(
            world.owner, world.room
        )

    def test_non_viewer_cannot_moderate(self, world):
        assert not can_moderate_room(world.outsider, world.room)


class TestLegacyPolicyHelpers:
    def test_workspace_role_returns_none_for_anonymous(self, world):
        from django.contrib.auth.models import AnonymousUser

        assert workspace_role(AnonymousUser(), world.workspace) is None

    def test_workspace_role_and_admin_flag(self, world):
        assert workspace_role(world.owner, world.workspace) == WorkspaceMembership.Role.OWNER
        assert is_workspace_admin(world.admin, world.workspace)
        assert not is_workspace_admin(world.member, world.workspace)


# --- selectors ----------------------------------------------------------------


class TestSelectors:
    def test_anonymous_sees_no_rooms(self):
        from django.contrib.auth.models import AnonymousUser

        assert not visible_rooms_queryset(AnonymousUser()).exists()
        assert not rooms_for_user(AnonymousUser()).exists()

    def test_lists_public_and_joined_rooms_only(self, world):
        stranger = make_user("stranger")
        add_to_workspace(world.workspace, stranger)
        names = {room.name for room in rooms_for_user(stranger)}
        assert names == {"general"}

    def test_excludes_deleted_rooms(self, world):
        world.room.state = Room.State.DELETED
        world.room.save(update_fields=["state"])
        assert "general" not in {room.name for room in rooms_for_user(world.member)}

    def test_excludes_rooms_from_suspended_workspaces(self, world):
        world.workspace.status = Workspace.Status.SUSPENDED
        world.workspace.save(update_fields=["status"])
        assert not rooms_for_user(world.owner).exists()

    def test_unread_count_uses_the_read_cursor(self, world):
        for index in range(3):
            send_message(
                room=world.room,
                sender=world.owner,
                body=f"m{index}",
                client_message_id=f"c{index}",
            )
        room = rooms_for_user(world.member).get(pk=world.room.id)
        assert room.unread_count == 3

        from messages.services import mark_read

        mark_read(user=world.member, room=world.room, seq=2)
        room = rooms_for_user(world.member).get(pk=world.room.id)
        assert room.unread_count == 1

    def test_unread_count_never_goes_negative(self, world):
        from messages.services import mark_read

        mark_read(user=world.member, room=world.room, seq=999)
        room = rooms_for_user(world.member).get(pk=world.room.id)
        assert room.unread_count == 0

    def test_pinned_rooms_sort_first(self, world):
        services.set_pinned(actor=world.member, room=world.private, pinned=True)
        listed = list(rooms_for_user(world.member))
        assert listed[0].name == "secret"
        assert listed[0].is_pinned

    def test_sorting_is_case_insensitive(self, world):
        make_room(world.workspace, world.owner, name="Alpha")
        make_room(world.workspace, world.owner, name="beta")
        names = [room.name for room in rooms_for_user(world.owner)]
        assert names.index("Alpha") < names.index("beta")


# --- services -----------------------------------------------------------------


class TestCreateRoom:
    def test_creates_room_with_creator_as_owner(self, world):
        room = services.create_room(actor=world.member, workspace=world.workspace, name="planning")
        assert room.slug == "planning"
        assert RoomMembership.objects.get(room=room, user=world.member).role == (
            RoomMembership.Role.OWNER
        )

    def test_normalizes_whitespace_in_the_name(self, world):
        room = services.create_room(
            actor=world.owner, workspace=world.workspace, name="  team   updates  "
        )
        assert room.name == "team updates"

    def test_rejects_empty_name(self, world):
        with pytest.raises(ValidationError):
            services.create_room(actor=world.owner, workspace=world.workspace, name="   ")

    def test_rejects_overlong_name(self, world):
        with pytest.raises(ValidationError):
            services.create_room(actor=world.owner, workspace=world.workspace, name="x" * 200)

    def test_rejects_overlong_topic(self, world):
        with pytest.raises(ValidationError):
            services.create_room(
                actor=world.owner, workspace=world.workspace, name="ok", topic="t" * 500
            )

    def test_rejects_unknown_room_type(self, world):
        with pytest.raises(ValidationError):
            services.create_room(
                actor=world.owner, workspace=world.workspace, name="ok", room_type="telepathy"
            )

    def test_guests_cannot_create_rooms(self, world):
        guest = make_user("guest")
        add_to_workspace(world.workspace, guest, WorkspaceMembership.Role.GUEST)
        with pytest.raises(PermissionDenied):
            services.create_room(actor=guest, workspace=world.workspace, name="guest-room")

    def test_outsider_cannot_create_rooms(self, world):
        with pytest.raises(PermissionDenied):
            services.create_room(actor=world.outsider, workspace=world.workspace, name="nope")

    def test_suspended_workspace_rejects_creation(self, world):
        world.workspace.status = Workspace.Status.SUSPENDED
        world.workspace.save(update_fields=["status"])
        with pytest.raises(PermissionDenied):
            services.create_room(actor=world.owner, workspace=world.workspace, name="nope")


class TestDirectMessages:
    def test_creates_a_dm_with_both_participants(self, world):
        room, created = services.get_or_create_dm(
            actor=world.owner, workspace=world.workspace, other_user=world.member
        )
        assert created
        assert room.room_type == Room.Type.DM
        assert RoomMembership.objects.filter(room=room).count() == 2

    def test_is_idempotent_regardless_of_direction(self, world):
        first, _ = services.get_or_create_dm(
            actor=world.owner, workspace=world.workspace, other_user=world.member
        )
        second, created = services.get_or_create_dm(
            actor=world.member, workspace=world.workspace, other_user=world.owner
        )
        assert first.id == second.id
        assert not created

    def test_rejects_self_dm(self, world):
        with pytest.raises(ValidationError):
            services.get_or_create_dm(
                actor=world.owner, workspace=world.workspace, other_user=world.owner
            )

    def test_rejects_outsider(self, world):
        with pytest.raises(PermissionDenied):
            services.get_or_create_dm(
                actor=world.owner, workspace=world.workspace, other_user=world.outsider
            )


class TestJoinLeave:
    def test_member_can_join_a_public_room(self, world):
        stranger = make_user("stranger")
        add_to_workspace(world.workspace, stranger)
        _membership, created = services.join_room(actor=stranger, room=world.room)
        assert created

    def test_joining_twice_is_idempotent(self, world):
        _membership, created = services.join_room(actor=world.member, room=world.room)
        assert not created

    def test_private_rooms_are_invitation_only(self, world):
        stranger = make_user("stranger")
        add_to_workspace(world.workspace, stranger)
        with pytest.raises(PermissionDenied):
            services.join_room(actor=stranger, room=world.private)

    def test_cannot_join_an_archived_room(self, world):
        stranger = make_user("stranger")
        add_to_workspace(world.workspace, stranger)
        world.room.state = Room.State.ARCHIVED
        world.room.save(update_fields=["state"])
        with pytest.raises(ValidationError):
            services.join_room(actor=stranger, room=world.room)

    def test_leaving_removes_the_membership(self, world):
        assert services.leave_room(actor=world.member, room=world.room)
        assert not RoomMembership.objects.filter(room=world.room, user=world.member).exists()

    def test_leaving_when_not_a_member_is_a_no_op(self, world):
        stranger = make_user("stranger")
        add_to_workspace(world.workspace, stranger)
        assert not services.leave_room(actor=stranger, room=world.room)

    def test_last_owner_cannot_abandon_the_room(self, world):
        with pytest.raises(ValidationError):
            services.leave_room(actor=world.owner, room=world.room)

    def test_owner_may_leave_once_another_owner_exists(self, world):
        add_to_room(world.room, world.admin, RoomMembership.Role.OWNER)
        assert services.leave_room(actor=world.owner, room=world.room)


class TestRoomSettings:
    def test_moderator_can_rename_and_retopic(self, world):
        room = services.update_room(
            actor=world.owner, room=world.room, name="renamed", topic="new topic"
        )
        room.refresh_from_db()
        assert room.name == "renamed"
        assert room.topic == "new topic"

    def test_member_cannot_rename(self, world):
        with pytest.raises(PermissionDenied):
            services.update_room(actor=world.member, room=world.room, name="hijacked")

    def test_update_with_nothing_to_change_is_safe(self, world):
        room = services.update_room(actor=world.owner, room=world.room)
        assert room.name == "general"

    def test_state_can_be_changed_by_a_moderator(self, world):
        room = services.set_room_state(
            actor=world.owner, room=world.room, state=Room.State.ARCHIVED
        )
        assert room.state == Room.State.ARCHIVED

    def test_unknown_state_is_rejected(self, world):
        with pytest.raises(ValidationError):
            services.set_room_state(actor=world.owner, room=world.room, state="haunted")

    def test_only_workspace_admins_may_delete(self, world):
        room_owner = make_user("roomowner")
        add_to_workspace(world.workspace, room_owner)
        room = services.create_room(
            actor=room_owner, workspace=world.workspace, name="disposable"
        )
        with pytest.raises(PermissionDenied):
            services.set_room_state(actor=room_owner, room=room, state=Room.State.DELETED)
        assert services.set_room_state(
            actor=world.admin, room=room, state=Room.State.DELETED
        ).state == Room.State.DELETED


class TestMemberAdministration:
    def test_moderator_can_change_a_role(self, world):
        membership = services.set_member_role(
            actor=world.owner,
            room=world.room,
            target_user=world.member,
            role=RoomMembership.Role.ADMIN,
        )
        assert membership.role == RoomMembership.Role.ADMIN

    def test_unknown_role_is_rejected(self, world):
        with pytest.raises(ValidationError):
            services.set_member_role(
                actor=world.owner, room=world.room, target_user=world.member, role="overlord"
            )

    def test_member_cannot_promote_themselves(self, world):
        with pytest.raises(PermissionDenied):
            services.set_member_role(
                actor=world.member,
                room=world.room,
                target_user=world.member,
                role=RoomMembership.Role.OWNER,
            )

    def test_mute_sets_and_clears(self, world):
        membership = services.mute_member(
            actor=world.owner, room=world.room, target_user=world.member, minutes=30
        )
        assert membership.muted_until is not None

        membership = services.mute_member(
            actor=world.owner, room=world.room, target_user=world.member, minutes=0
        )
        assert membership.muted_until is None

    def test_mute_rejects_non_numeric_duration(self, world):
        with pytest.raises(ValidationError):
            services.mute_member(
                actor=world.owner, room=world.room, target_user=world.member, minutes="soon"
            )

    def test_mute_rejects_absurd_duration(self, world):
        with pytest.raises(ValidationError):
            services.mute_member(
                actor=world.owner, room=world.room, target_user=world.member, minutes=10**9
            )

    def test_cannot_mute_yourself(self, world):
        with pytest.raises(ValidationError):
            services.mute_member(
                actor=world.owner, room=world.room, target_user=world.owner, minutes=5
            )

    def test_cannot_mute_a_non_member(self, world):
        with pytest.raises(ValidationError):
            services.mute_member(
                actor=world.owner, room=world.room, target_user=world.outsider, minutes=5
            )

    def test_member_cannot_mute(self, world):
        with pytest.raises(PermissionDenied):
            services.mute_member(
                actor=world.member, room=world.room, target_user=world.reader, minutes=5
            )

    def test_pinning_requires_existing_membership(self, world):
        stranger = make_user("stranger")
        add_to_workspace(world.workspace, stranger)
        with pytest.raises(PermissionDenied):
            services.set_pinned(actor=stranger, room=world.room, pinned=True)
        services.join_room(actor=stranger, room=world.room)
        membership = services.set_pinned(actor=stranger, room=world.room, pinned=True)
        assert membership.pinned

    def test_cannot_demote_the_last_room_owner(self, world):
        with pytest.raises(ValidationError):
            services.set_member_role(
                actor=world.owner,
                room=world.room,
                target_user=world.owner,
                role=RoomMembership.Role.PARTICIPANT,
            )


# --- views --------------------------------------------------------------------


class TestRoomViews:
    def _login(self, client, user):
        client.login(username=user.username, password=TEST_PASSWORD)

    def test_home_redirects_to_the_first_room(self, client, world):
        self._login(client, world.member)
        response = client.get("/")
        assert response.status_code == 302
        assert response["Location"] == f"/rooms/{world.room.id}/"

    def test_home_shows_the_empty_state_without_rooms(self, client, world):
        stranger = make_user("stranger")
        add_to_workspace(world.workspace, stranger)
        world.room.state = Room.State.ARCHIVED
        world.room.room_type = Room.Type.PRIVATE
        world.room.save(update_fields=["state", "room_type"])
        self._login(client, stranger)
        response = client.get("/")
        assert response.status_code == 200
        assert b"No rooms" in response.content or b"first room" in response.content

    def test_room_detail_renders_for_a_member(self, client, world):
        send_message(
            room=world.room, sender=world.owner, body="hello there", client_message_id="c1"
        )
        self._login(client, world.member)
        response = client.get(reverse("room_detail", args=[world.room.id]))
        assert response.status_code == 200
        assert b"hello there" in response.content

    def test_room_detail_is_forbidden_for_outsiders(self, client, world):
        self._login(client, world.outsider)
        assert client.get(reverse("room_detail", args=[world.room.id])).status_code == 403

    def test_room_detail_requires_login(self, client, world):
        response = client.get(reverse("room_detail", args=[world.room.id]))
        assert response.status_code == 302
        assert "/accounts/login/" in response["Location"]

    def test_read_only_member_gets_disabled_composer_shell(self, client, world):
        self._login(client, world.reader)
        response = client.get(reverse("room_detail", args=[world.room.id]))
        assert response.status_code == 200
        # Composer shell stays in the DOM so a later role change can reveal it
        # without a full reload; status explains why send is blocked.
        assert b'id="composer"' in response.content
        assert b'data-send-capable="false"' in response.content
        assert b'id="composer-status"' in response.content
        assert b"read-only access" in response.content

    def test_muted_member_keeps_send_capable_flag(self, client, world):
        from rooms.services import mute_member

        mute_member(
            actor=world.owner,
            room=world.room,
            target_user=world.member,
            minutes=60,
        )
        self._login(client, world.member)
        response = client.get(reverse("room_detail", args=[world.room.id]))
        assert response.status_code == 200
        assert b'data-send-capable="true"' in response.content
        assert b'data-can-send="false"' in response.content
        assert b"You are muted until" in response.content
        assert b'data-muted-user-id="' in response.content

    def test_moderator_menu_only_renders_for_moderators(self, client, world):
        self._login(client, world.member)
        assert b"Mute member" not in client.get(
            reverse("room_detail", args=[world.room.id])
        ).content
        self._login(client, world.owner)
        assert b"Mute member" in client.get(
            reverse("room_detail", args=[world.room.id])
        ).content

    def test_history_paginates_and_anchors(self, client, world, settings):
        settings.MESSAGE_HISTORY_PAGE_SIZE = 5
        for index in range(8):
            send_message(
                room=world.room,
                sender=world.owner,
                body=f"line {index}",
                client_message_id=f"c{index}",
            )
        self._login(client, world.member)
        response = client.get(reverse("history_fragment", args=[world.room.id]))
        assert response.status_code == 200
        assert response.context["room_messages"][0].commit_seq == 4

    def test_history_tolerates_a_malformed_cursor(self, client, world):
        self._login(client, world.member)
        response = client.get(
            reverse("history_fragment", args=[world.room.id]), {"before": "not-a-number"}
        )
        assert response.status_code == 200

    def test_history_is_forbidden_for_outsiders(self, client, world):
        self._login(client, world.outsider)
        assert client.get(
            reverse("history_fragment", args=[world.room.id])
        ).status_code == 403

    def test_create_room_via_post(self, client, world):
        self._login(client, world.member)
        response = client.post(reverse("room_create"), {"name": "product", "topic": "roadmap"})
        assert response.status_code == 302
        assert Room.objects.filter(workspace=world.workspace, name="product").exists()

    def test_create_room_reports_validation_errors(self, client, world):
        self._login(client, world.member)
        response = client.post(reverse("room_create"), {"name": "  "})
        assert response.status_code == 302
        assert not Room.objects.filter(name="  ").exists()

    def test_join_and_leave_round_trip(self, client, world):
        stranger = make_user("stranger")
        add_to_workspace(world.workspace, stranger)
        self._login(client, stranger)

        client.post(reverse("room_join", args=[world.room.id]))
        assert RoomMembership.objects.filter(room=world.room, user=stranger).exists()

        client.post(reverse("room_leave", args=[world.room.id]))
        assert not RoomMembership.objects.filter(room=world.room, user=stranger).exists()

    def test_leave_reports_the_last_owner_guard(self, client, world):
        self._login(client, world.owner)
        client.post(reverse("room_leave", args=[world.room.id]))
        assert RoomMembership.objects.filter(room=world.room, user=world.owner).exists()

    def test_update_room_via_post(self, client, world):
        self._login(client, world.owner)
        client.post(reverse("room_update", args=[world.room.id]), {"name": "renamed"})
        world.room.refresh_from_db()
        assert world.room.name == "renamed"

    def test_update_room_rejects_a_bad_name(self, client, world):
        self._login(client, world.owner)
        client.post(reverse("room_update", args=[world.room.id]), {"name": "x" * 300})
        world.room.refresh_from_db()
        assert world.room.name == "general"

    def test_set_state_via_post(self, client, world):
        self._login(client, world.owner)
        client.post(reverse("room_set_state", args=[world.room.id]), {"state": "archived"})
        world.room.refresh_from_db()
        assert world.room.state == Room.State.ARCHIVED

    def test_deleting_a_room_redirects_home(self, client, world):
        self._login(client, world.admin)
        response = client.post(
            reverse("room_set_state", args=[world.room.id]), {"state": "deleted"}
        )
        assert response["Location"] == reverse("home")

    def test_pin_toggle_via_post(self, client, world):
        self._login(client, world.member)
        client.post(reverse("room_pin", args=[world.room.id]), {"pinned": "1"})
        assert RoomMembership.objects.get(room=world.room, user=world.member).pinned

        client.post(reverse("room_pin", args=[world.room.id]), {"pinned": "0"})
        assert not RoomMembership.objects.get(room=world.room, user=world.member).pinned

    def test_mute_member_via_post(self, client, world):
        self._login(client, world.owner)
        client.post(
            reverse("room_mute_member", args=[world.room.id]),
            {"user_id": world.member.id, "minutes": 15},
        )
        assert RoomMembership.objects.get(room=world.room, user=world.member).muted_until

    def test_mute_member_rejects_invalid_input(self, client, world):
        self._login(client, world.owner)
        client.post(
            reverse("room_mute_member", args=[world.room.id]),
            {"user_id": world.member.id, "minutes": "later"},
        )
        assert not RoomMembership.objects.get(room=world.room, user=world.member).muted_until

    def test_set_member_role_via_post(self, client, world):
        self._login(client, world.owner)
        client.post(
            reverse("room_set_member_role", args=[world.room.id]),
            {"user_id": world.member.id, "role": "admin"},
        )
        assert RoomMembership.objects.get(room=world.room, user=world.member).role == "admin"

    def test_get_is_rejected_on_mutating_endpoints(self, client, world):
        self._login(client, world.owner)
        for name in ("room_join", "room_leave", "room_update", "room_set_state", "room_pin"):
            assert client.get(reverse(name, args=[world.room.id])).status_code == 405
