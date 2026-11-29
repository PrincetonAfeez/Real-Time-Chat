"""Django admin guards for the last-active-owner invariant."""

from types import SimpleNamespace

import pytest
from django.contrib.admin.sites import AdminSite
from django.core.exceptions import ValidationError
from django.test import RequestFactory

from conftest import TEST_PASSWORD, add_to_workspace, make_user
from workspaces.admin import WorkspaceAdmin, WorkspaceMembershipAdmin
from workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db


class _FakeFormset:
    def __init__(self, *, deleted_objects=None, instances=None):
        self.deleted_objects = list(deleted_objects or [])
        self._instances = list(instances or [])
        self.saved_m2m = False

    def save(self, commit=True):
        if commit:
            for instance in self._instances:
                instance.save()
            return self._instances
        return self._instances

    def save_m2m(self):
        self.saved_m2m = True


@pytest.fixture
def staff_request(world):
    staff = make_user("staffadmin", is_staff=True, is_superuser=True)
    request = RequestFactory().post("/admin/")
    request.user = staff
    return request


@pytest.fixture
def workspace_admin():
    return WorkspaceAdmin(Workspace, AdminSite())


@pytest.fixture
def membership_admin():
    return WorkspaceMembershipAdmin(WorkspaceMembership, AdminSite())


class TestWorkspaceAdminSaveFormset:
    def test_rejects_deleting_the_last_active_owner(
        self, world, staff_request, workspace_admin
    ):
        owner_membership = WorkspaceMembership.objects.get(
            workspace=world.workspace, user=world.owner
        )
        formset = _FakeFormset(deleted_objects=[owner_membership])
        with pytest.raises(ValidationError, match="at least one active owner"):
            workspace_admin.save_formset(
                staff_request, form=None, formset=formset, change=True
            )

    def test_deletes_a_non_critical_membership(
        self, world, staff_request, workspace_admin
    ):
        member_membership = WorkspaceMembership.objects.get(
            workspace=world.workspace, user=world.member
        )
        formset = _FakeFormset(deleted_objects=[member_membership])
        workspace_admin.save_formset(
            staff_request, form=None, formset=formset, change=True
        )
        assert not WorkspaceMembership.objects.filter(pk=member_membership.pk).exists()
        assert formset.saved_m2m

    def test_deletes_an_owner_when_another_remains(
        self, world, staff_request, workspace_admin
    ):
        coowner = make_user("coowner")
        add_to_workspace(world.workspace, coowner, WorkspaceMembership.Role.OWNER)
        owner_membership = WorkspaceMembership.objects.get(
            workspace=world.workspace, user=world.owner
        )
        formset = _FakeFormset(deleted_objects=[owner_membership])
        workspace_admin.save_formset(
            staff_request, form=None, formset=formset, change=True
        )
        assert not WorkspaceMembership.objects.filter(pk=owner_membership.pk).exists()

    def test_full_cleans_and_saves_inline_instances(
        self, world, staff_request, workspace_admin
    ):
        newbie = make_user("inline")
        instance = WorkspaceMembership(
            workspace=world.workspace,
            user=newbie,
            role=WorkspaceMembership.Role.MEMBER,
        )
        formset = _FakeFormset(instances=[instance])
        workspace_admin.save_formset(
            staff_request, form=None, formset=formset, change=True
        )
        assert WorkspaceMembership.objects.filter(
            workspace=world.workspace, user=newbie
        ).exists()
        assert formset.saved_m2m


class TestWorkspaceMembershipAdmin:
    def test_save_model_runs_full_clean(self, world, staff_request, membership_admin):
        membership = WorkspaceMembership.objects.get(
            workspace=world.workspace, user=world.member
        )
        membership.status = WorkspaceMembership.Status.SUSPENDED
        membership_admin.save_model(
            staff_request, membership, form=SimpleNamespace(), change=True
        )
        membership.refresh_from_db()
        assert membership.status == WorkspaceMembership.Status.SUSPENDED

    def test_save_model_rejects_demoting_the_last_owner(
        self, world, staff_request, membership_admin
    ):
        membership = WorkspaceMembership.objects.get(
            workspace=world.workspace, user=world.owner
        )
        membership.role = WorkspaceMembership.Role.ADMIN
        with pytest.raises(ValidationError, match="at least one active owner"):
            membership_admin.save_model(
                staff_request, membership, form=SimpleNamespace(), change=True
            )

    def test_delete_model_rejects_the_last_active_owner(
        self, world, staff_request, membership_admin
    ):
        membership = WorkspaceMembership.objects.get(
            workspace=world.workspace, user=world.owner
        )
        with pytest.raises(ValidationError, match="at least one active owner"):
            membership_admin.delete_model(staff_request, membership)
        assert WorkspaceMembership.objects.filter(pk=membership.pk).exists()

    def test_delete_model_allows_non_last_owner(
        self, world, staff_request, membership_admin
    ):
        coowner = make_user("coowner")
        add_to_workspace(world.workspace, coowner, WorkspaceMembership.Role.OWNER)
        membership = WorkspaceMembership.objects.get(
            workspace=world.workspace, user=world.owner
        )
        membership_admin.delete_model(staff_request, membership)
        assert not WorkspaceMembership.objects.filter(pk=membership.pk).exists()

    def test_admin_change_view_is_reachable_for_staff(self, client, world):
        staff = make_user("staffadmin", is_staff=True, is_superuser=True)
        assert client.login(username=staff.username, password=TEST_PASSWORD)
        response = client.get(
            f"/admin/workspaces/workspacemembership/"
            f"{WorkspaceMembership.objects.get(workspace=world.workspace, user=world.member).pk}/change/"
        )
        assert response.status_code == 200
