"""Workspace tenant tombstone."""

from io import StringIO

import pytest
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.core.management.base import CommandError

from conftest import make_user
from operations.models import ApiToken, AuditEvent
from rooms.models import Room
from rooms.policies import can_view_room
from rooms.selectors import visible_rooms_queryset
from workspaces.models import Workspace, WorkspaceInvitation, WorkspaceMembership
from workspaces.services import create_invitation, soft_delete_workspace

pytestmark = pytest.mark.django_db


class TestSoftDeleteWorkspace:
    def test_owner_can_tombstone_tenant(self, world):
        ApiToken.issue(workspace=world.workspace, owner=world.owner, name="integr")
        create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )

        soft_delete_workspace(actor=world.owner, workspace=world.workspace)

        world.workspace.refresh_from_db()
        assert world.workspace.status == Workspace.Status.DELETED
        assert not can_view_room(world.member, world.room)
        assert world.room.id not in visible_rooms_queryset(world.member).values_list(
            "id", flat=True
        )
        assert not Room.objects.filter(
            workspace=world.workspace, state=Room.State.ACTIVE
        ).exists()
        assert not WorkspaceInvitation.objects.filter(
            workspace=world.workspace, revoked_at__isnull=True, accepted_at__isnull=True
        ).exists()
        assert not ApiToken.objects.filter(
            workspace=world.workspace, revoked_at__isnull=True
        ).exists()
        assert not WorkspaceMembership.objects.filter(
            workspace=world.workspace, status=WorkspaceMembership.Status.ACTIVE
        ).exists()
        assert AuditEvent.objects.filter(
            action=AuditEvent.Action.WORKSPACE_DELETED, workspace=world.workspace
        ).exists()

    def test_member_cannot_delete(self, world):
        with pytest.raises(PermissionDenied):
            soft_delete_workspace(actor=world.member, workspace=world.workspace)

    def test_idempotent(self, world):
        soft_delete_workspace(actor=world.owner, workspace=world.workspace)
        again = soft_delete_workspace(actor=world.owner, workspace=world.workspace)
        assert again.status == Workspace.Status.DELETED

    def test_staff_can_delete(self, world):
        staff = make_user("opsstaff")
        staff.is_staff = True
        staff.save()
        soft_delete_workspace(actor=staff, workspace=world.workspace)
        world.workspace.refresh_from_db()
        assert world.workspace.status == Workspace.Status.DELETED

    def test_management_command(self, world):
        call_command(
            "soft_delete_workspace",
            world.workspace.slug,
            actor=world.owner.username,
            stdout=StringIO(),
        )
        world.workspace.refresh_from_db()
        assert world.workspace.status == Workspace.Status.DELETED

    def test_command_rejects_unknown_slug(self, world):
        with pytest.raises(CommandError):
            call_command(
                "soft_delete_workspace",
                "no-such-slug",
                actor=world.owner.username,
                stdout=StringIO(),
            )

    def test_command_rejects_unknown_actor(self, world):
        with pytest.raises(CommandError):
            call_command(
                "soft_delete_workspace",
                world.workspace.slug,
                actor="ghost",
                stdout=StringIO(),
            )
