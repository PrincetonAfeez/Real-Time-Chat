"""Hard-to-reach branches in rooms services and policies."""

import pytest
from django.core.exceptions import PermissionDenied, ValidationError

from conftest import add_to_room, add_to_workspace, make_user
from rooms import services
from rooms.models import Room, RoomMembership
from rooms.policies import access_for, can_moderate_room
from workspaces.models import WorkspaceMembership

pytestmark = pytest.mark.django_db


class TestDmCreateRace:
    def test_concurrent_dm_create_returns_the_peer_room(self, world, monkeypatch):
        from rooms.models import dm_key_for

        key = dm_key_for([world.owner.id, world.member.id])
        # Peer commits first (outside our savepoint). The pre-check is forced to
        # miss it so we exercise the IntegrityError recovery path.
        winner = Room.objects.create(
            workspace=world.workspace,
            name="peer-dm",
            room_type=Room.Type.DM,
            dm_key=key,
            created_by=world.member,
        )
        seen = {"precheck": False}
        real_filter = Room.objects.filter

        def filter_proxy(*args, **kwargs):
            qs = real_filter(*args, **kwargs)
            if kwargs.get("dm_key") == key and not seen["precheck"]:
                seen["precheck"] = True
                return qs.none()
            return qs

        monkeypatch.setattr(Room.objects, "filter", filter_proxy)
        room, created = services.get_or_create_dm(
            actor=world.owner, workspace=world.workspace, other_user=world.member
        )
        assert not created
        assert room.id == winner.id


class TestJoinPrivateVisible:
    def test_workspace_admin_still_needs_an_invitation(self, world):
        # Admins can view private rooms, but join remains invitation-only.
        assert access_for(world.admin, world.private).is_workspace_admin
        with pytest.raises(PermissionDenied, match="invitation"):
            services.join_room(actor=world.admin, room=world.private)


class TestRoomStateBroadcast:
    def test_broadcasts_room_state_html(self, world):
        services._broadcast_room_state(world.room)

    def test_broadcast_failure_is_logged(self, world, monkeypatch, caplog):
        import channels.layers

        class BrokenLayer:
            async def group_send(self, *_args, **_kwargs):
                raise RuntimeError("redis is down")

        monkeypatch.setattr(channels.layers, "get_channel_layer", BrokenLayer)
        services._broadcast_room_state(world.room)
        assert "room state broadcast failed" in caplog.text


class TestSetRoomStateRace:
    def test_manage_permission_revoked_under_lock(self, world, monkeypatch):
        room_admin = make_user("staterace")
        add_to_workspace(world.workspace, room_admin)
        add_to_room(world.room, room_admin, RoomMembership.Role.ADMIN)
        original_lock = services._lock_room

        def demote_then_lock(room_id):
            RoomMembership.objects.filter(room_id=room_id, user=room_admin).update(
                role=RoomMembership.Role.PARTICIPANT
            )
            return original_lock(room_id)

        monkeypatch.setattr(services, "_lock_room", demote_then_lock)
        with pytest.raises(PermissionDenied, match="cannot change"):
            services.set_room_state(
                actor=room_admin, room=world.room, state=Room.State.ARCHIVED
            )


class TestSetMemberRoleEdges:
    def test_dm_memberships_cannot_be_changed(self, world):
        dm, _ = services.get_or_create_dm(
            actor=world.owner, workspace=world.workspace, other_user=world.member
        )
        with pytest.raises(ValidationError, match="Direct-message"):
            services.set_member_role(
                actor=world.owner,
                room=dm,
                target_user=world.member,
                role=RoomMembership.Role.ADMIN,
            )

    def test_workspace_guests_cannot_be_room_admins(self, world):
        guest = make_user("guestrole")
        add_to_workspace(world.workspace, guest, WorkspaceMembership.Role.GUEST)
        add_to_room(world.room, guest)
        with pytest.raises(ValidationError, match="guests"):
            services.set_member_role(
                actor=world.owner,
                room=world.room,
                target_user=guest,
                role=RoomMembership.Role.ADMIN,
            )

    def test_adds_a_workspace_member_who_is_not_yet_in_the_room(self, world):
        stranger = make_user("newmember")
        add_to_workspace(world.workspace, stranger)
        membership = services.set_member_role(
            actor=world.owner,
            room=world.room,
            target_user=stranger,
            role=RoomMembership.Role.PARTICIPANT,
        )
        assert membership.user_id == stranger.id
        assert membership.role == RoomMembership.Role.PARTICIPANT

    def test_setting_the_same_role_is_a_no_op(self, world):
        membership = services.set_member_role(
            actor=world.owner,
            room=world.room,
            target_user=world.member,
            role=RoomMembership.Role.PARTICIPANT,
        )
        assert membership.role == RoomMembership.Role.PARTICIPANT


class TestSetPinnedEdges:
    def test_cannot_pin_an_inactive_room(self, world):
        world.room.state = Room.State.ARCHIVED
        world.room.save(update_fields=["state"])
        with pytest.raises(ValidationError, match="active"):
            services.set_pinned(actor=world.member, room=world.room, pinned=True)

    def test_cannot_pin_a_room_you_cannot_view(self, world):
        with pytest.raises(PermissionDenied, match="cannot view"):
            services.set_pinned(actor=world.outsider, room=world.private, pinned=True)


class TestGuestModerationPolicy:
    def test_workspace_guest_cannot_moderate_even_as_room_owner(self, world):
        guest = make_user("guestmod")
        add_to_workspace(world.workspace, guest, WorkspaceMembership.Role.GUEST)
        add_to_room(world.room, guest, RoomMembership.Role.OWNER)
        access = access_for(guest, world.room)
        assert access.is_room_admin
        assert not can_moderate_room(guest, world.room, access)
