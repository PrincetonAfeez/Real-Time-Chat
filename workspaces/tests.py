"""Workspace models, slug generation, and administration services."""

from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from conftest import add_to_workspace, make_room, make_user, make_workspace
from workspaces import services
from workspaces.models import Workspace, WorkspaceInvitation, WorkspaceMembership
from workspaces.slugs import build_slug, unique_slug

pytestmark = pytest.mark.django_db


# --- slugs --------------------------------------------------------------------


class TestSlugs:
    def test_slugifies_plain_text(self):
        assert build_slug("Launch Plan 2026") == "launch-plan-2026"

    def test_falls_back_when_input_has_no_ascii(self):
        slug = build_slug("会議")
        assert slug.startswith("r-")
        assert len(slug) > 2

    def test_falls_back_on_empty_input(self):
        assert build_slug("").startswith("r-")
        assert build_slug(None).startswith("r-")

    def test_truncates_to_max_length(self):
        assert len(build_slug("a" * 400, max_length=20)) <= 20

    def test_unique_slug_appends_suffix_on_collision(self):
        owner = make_user("owner")
        make_workspace(owner, name="Acme")
        assert unique_slug("Acme", queryset=Workspace.objects.all()) == "acme-2"

    def test_unique_slug_ignores_the_instance_being_saved(self):
        owner = make_user("owner")
        workspace = make_workspace(owner, name="Acme")
        assert unique_slug("Acme", queryset=Workspace.objects.all(), instance=workspace) == "acme"

    def test_two_non_ascii_rooms_do_not_collide(self):
        owner = make_user("owner")
        workspace = make_workspace(owner)
        first = make_room(workspace, owner, name="会議")
        second = make_room(workspace, owner, name="議論")
        assert first.slug != second.slug

    def test_unique_slug_falls_back_after_pathological_contention(self):
        class AlwaysTaken:
            def filter(self, **_kwargs):
                return self

            def exists(self):
                return True

        # Every sequential candidate collides; after 50 tries the generator must
        # stop appending numeric suffixes and mint a random token instead.
        slug = unique_slug("Acme", queryset=AlwaysTaken())
        assert slug.startswith("acme-")
        suffix = slug.split("-", 1)[1]
        assert len(suffix) == 8
        assert all(c in "0123456789abcdef" for c in suffix)


# --- models -------------------------------------------------------------------


class TestWorkspaceMembershipClean:
    def test_active_owner_is_always_valid(self, world):
        membership = WorkspaceMembership.objects.get(
            workspace=world.workspace, user=world.owner
        )
        membership.clean()  # must not raise

    def test_unsaved_row_skips_the_owner_invariant(self, world):
        WorkspaceMembership(
            workspace=world.workspace,
            user=make_user("fresh"),
            role=WorkspaceMembership.Role.MEMBER,
        ).clean()

    def test_vanished_row_is_treated_as_already_gone(self, world):
        membership = WorkspaceMembership.objects.get(
            workspace=world.workspace, user=world.member
        )
        membership.pk = 999_999_999
        membership.role = WorkspaceMembership.Role.GUEST
        membership.clean()

    def test_non_owner_edits_are_unrestricted(self, world):
        membership = WorkspaceMembership.objects.get(
            workspace=world.workspace, user=world.member
        )
        membership.status = WorkspaceMembership.Status.SUSPENDED
        membership.clean()

    def test_demoting_the_last_active_owner_is_rejected(self, world):
        membership = WorkspaceMembership.objects.get(
            workspace=world.workspace, user=world.owner
        )
        membership.role = WorkspaceMembership.Role.ADMIN
        with pytest.raises(ValidationError, match="at least one active owner"):
            membership.clean()

    def test_demoting_an_owner_is_allowed_when_another_remains(self, world):
        add_to_workspace(world.workspace, make_user("coowner"), WorkspaceMembership.Role.OWNER)
        membership = WorkspaceMembership.objects.get(
            workspace=world.workspace, user=world.owner
        )
        membership.role = WorkspaceMembership.Role.ADMIN
        membership.clean()


class TestWorkspaceModel:
    def test_slug_is_derived_from_name(self):
        owner = make_user("owner")
        workspace = make_workspace(owner, name="Acme Operations")
        assert workspace.slug == "acme-operations"

    def test_explicit_slug_is_kept(self):
        owner = make_user("owner")
        workspace = Workspace.objects.create(name="Acme", slug="custom", created_by=owner)
        assert workspace.slug == "custom"

    def test_is_active_reflects_status(self):
        owner = make_user("owner")
        workspace = make_workspace(owner)
        assert workspace.is_active
        workspace.status = Workspace.Status.SUSPENDED
        assert not workspace.is_active

    def test_str_is_the_name(self):
        owner = make_user("owner")
        assert str(make_workspace(owner, name="Acme")) == "Acme"

    def test_membership_str_mentions_both_sides(self):
        owner = make_user("owner")
        workspace = make_workspace(owner)
        membership = WorkspaceMembership.objects.get(workspace=workspace, user=owner)
        assert "owner" in str(membership)
        assert "Acme" in str(membership)


class TestInvitationModel:
    def test_hash_is_stable_and_not_the_token(self):
        assert WorkspaceInvitation.hash_token("abc") == WorkspaceInvitation.hash_token("abc")
        assert WorkspaceInvitation.hash_token("abc") != "abc"

    def test_pending_requires_unaccepted_unrevoked_and_unexpired(self, world):
        invitation, _raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        assert invitation.is_pending

        invitation.expires_at = timezone.now() - timedelta(seconds=1)
        assert not invitation.is_pending

        invitation.expires_at = timezone.now() + timedelta(days=1)
        invitation.revoked_at = timezone.now()
        assert not invitation.is_pending

        invitation.revoked_at = None
        invitation.accepted_at = timezone.now()
        assert not invitation.is_pending

    def test_str_is_descriptive(self, world):
        invitation, _ = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        assert "new@example.com" in str(invitation)


# --- invitation service -------------------------------------------------------


class TestCreateInvitation:
    def test_admin_can_invite(self, world):
        invitation, raw = services.create_invitation(
            actor=world.admin, workspace=world.workspace, email="New@Example.com"
        )
        assert invitation.email == "new@example.com"
        assert invitation.token_hash == WorkspaceInvitation.hash_token(raw)
        assert raw not in invitation.token_hash

    def test_plain_member_cannot_invite(self, world):
        with pytest.raises(PermissionDenied):
            services.create_invitation(
                actor=world.member, workspace=world.workspace, email="new@example.com"
            )

    def test_outsider_cannot_invite(self, world):
        with pytest.raises(PermissionDenied):
            services.create_invitation(
                actor=world.outsider, workspace=world.workspace, email="new@example.com"
            )

    def test_rejects_invalid_email(self, world):
        with pytest.raises(ValidationError):
            services.create_invitation(
                actor=world.owner, workspace=world.workspace, email="not-an-email"
            )

    def test_owner_role_cannot_be_granted_by_link(self, world):
        with pytest.raises(ValidationError):
            services.create_invitation(
                actor=world.owner,
                workspace=world.workspace,
                email="new@example.com",
                role=WorkspaceMembership.Role.OWNER,
            )

    def test_rejects_inactive_workspace(self, world):
        world.workspace.status = Workspace.Status.SUSPENDED
        world.workspace.save(update_fields=["status"])
        with pytest.raises(ValidationError):
            services.create_invitation(
                actor=world.owner, workspace=world.workspace, email="new@example.com"
            )

    def test_new_invitation_supersedes_the_previous_one(self, world):
        first, first_raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        first.refresh_from_db()
        assert first.revoked_at is not None

        joiner = make_user("joiner")
        with pytest.raises(ValidationError):
            services.accept_invitation(user=joiner, raw_token=first_raw)


class TestPeekInvitation:
    def test_returns_a_redeemable_invitation(self, world):
        invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        assert services.peek_invitation(raw) == invitation

    def test_rejects_unknown_token(self, world):
        with pytest.raises(ValidationError, match="not valid"):
            services.peek_invitation("nonsense")

    def test_rejects_already_used_token(self, world):
        _invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        services.accept_invitation(user=make_user("joiner"), raw_token=raw)
        with pytest.raises(ValidationError, match="already been used"):
            services.peek_invitation(raw)

    def test_rejects_revoked_token(self, world):
        invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        services.revoke_invitation(actor=world.owner, invitation=invitation)
        with pytest.raises(ValidationError, match="revoked"):
            services.peek_invitation(raw)

    def test_rejects_expired_token(self, world):
        invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        invitation.expires_at = timezone.now() - timedelta(seconds=1)
        invitation.save(update_fields=["expires_at"])
        with pytest.raises(ValidationError, match="expired"):
            services.peek_invitation(raw)

    def test_rejects_inactive_workspace(self, world):
        _invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        world.workspace.status = Workspace.Status.SUSPENDED
        world.workspace.save(update_fields=["status"])
        with pytest.raises(ValidationError, match="not active"):
            services.peek_invitation(raw)


class TestAcceptInvitation:
    def test_accepting_creates_an_active_membership(self, world):
        _invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        joiner = make_user("joiner")
        workspace, created = services.accept_invitation(user=joiner, raw_token=raw)

        assert workspace == world.workspace
        assert created
        membership = WorkspaceMembership.objects.get(workspace=workspace, user=joiner)
        assert membership.role == WorkspaceMembership.Role.MEMBER
        assert membership.status == WorkspaceMembership.Status.ACTIVE

    def test_is_idempotent_for_the_same_user(self, world):
        _invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        joiner = make_user("joiner")
        services.accept_invitation(user=joiner, raw_token=raw)
        _workspace, created = services.accept_invitation(user=joiner, raw_token=raw)
        assert not created

    def test_cannot_be_replayed_by_a_second_user(self, world):
        _invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        services.accept_invitation(user=make_user("joiner"), raw_token=raw)
        with pytest.raises(ValidationError):
            services.accept_invitation(user=make_user("thief"), raw_token=raw)

    def test_rejects_unknown_token(self, world):
        with pytest.raises(ValidationError):
            services.accept_invitation(user=make_user("joiner"), raw_token="nonsense")

    def test_rejects_expired_token(self, world):
        invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        invitation.expires_at = timezone.now() - timedelta(seconds=1)
        invitation.save(update_fields=["expires_at"])
        with pytest.raises(ValidationError):
            services.accept_invitation(user=make_user("joiner"), raw_token=raw)

    def test_rejects_revoked_token(self, world):
        invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        services.revoke_invitation(actor=world.owner, invitation=invitation)
        with pytest.raises(ValidationError):
            services.accept_invitation(user=make_user("joiner"), raw_token=raw)

    def test_rejects_inactive_workspace(self, world):
        _invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        world.workspace.status = Workspace.Status.SUSPENDED
        world.workspace.save(update_fields=["status"])
        with pytest.raises(ValidationError, match="not active"):
            services.accept_invitation(user=make_user("joiner"), raw_token=raw)

    def test_reactivates_a_suspended_membership(self, world):
        returning = make_user("returning")
        add_to_workspace(
            world.workspace, returning, status=WorkspaceMembership.Status.SUSPENDED
        )
        _invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="returning@example.com"
        )
        services.accept_invitation(user=returning, raw_token=raw)
        membership = WorkspaceMembership.objects.get(workspace=world.workspace, user=returning)
        assert membership.status == WorkspaceMembership.Status.ACTIVE

    def test_elevates_an_existing_membership_role(self, world):
        guest = make_user("guest")
        add_to_workspace(world.workspace, guest, WorkspaceMembership.Role.GUEST)
        _invitation, raw = services.create_invitation(
            actor=world.owner,
            workspace=world.workspace,
            email="guest@example.com",
            role=WorkspaceMembership.Role.ADMIN,
        )
        services.accept_invitation(user=guest, raw_token=raw)
        membership = WorkspaceMembership.objects.get(workspace=world.workspace, user=guest)
        assert membership.role == WorkspaceMembership.Role.ADMIN
        assert membership.status == WorkspaceMembership.Status.ACTIVE


class TestRevokeInvitation:
    def test_admin_can_revoke(self, world):
        invitation, _raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        services.revoke_invitation(actor=world.admin, invitation=invitation)
        invitation.refresh_from_db()
        assert invitation.revoked_at is not None

    def test_cannot_revoke_an_accepted_invitation(self, world):
        invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        services.accept_invitation(user=make_user("joiner"), raw_token=raw)
        invitation.refresh_from_db()
        with pytest.raises(ValidationError):
            services.revoke_invitation(actor=world.owner, invitation=invitation)

    def test_member_cannot_revoke(self, world):
        invitation, _raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        with pytest.raises(PermissionDenied):
            services.revoke_invitation(actor=world.member, invitation=invitation)


class TestMembershipStatus:
    def test_admin_can_suspend_a_member(self, world):
        membership = services.set_membership_status(
            actor=world.owner,
            workspace=world.workspace,
            target_user=world.member,
            status=WorkspaceMembership.Status.SUSPENDED,
        )
        assert membership.status == WorkspaceMembership.Status.SUSPENDED

    def test_rejects_unknown_status(self, world):
        with pytest.raises(ValidationError):
            services.set_membership_status(
                actor=world.owner,
                workspace=world.workspace,
                target_user=world.member,
                status="banished",
            )

    def test_rejects_unknown_member(self, world):
        with pytest.raises(ValidationError):
            services.set_membership_status(
                actor=world.owner,
                workspace=world.workspace,
                target_user=world.outsider,
                status=WorkspaceMembership.Status.SUSPENDED,
            )

    def test_last_active_owner_cannot_be_suspended(self, world):
        with pytest.raises(ValidationError):
            services.set_membership_status(
                actor=world.owner,
                workspace=world.workspace,
                target_user=world.owner,
                status=WorkspaceMembership.Status.SUSPENDED,
            )

    def test_owner_can_be_suspended_when_another_owner_remains(self, world):
        second_owner = make_user("coowner")
        add_to_workspace(world.workspace, second_owner, WorkspaceMembership.Role.OWNER)
        membership = services.set_membership_status(
            actor=world.owner,
            workspace=world.workspace,
            target_user=world.owner,
            status=WorkspaceMembership.Status.SUSPENDED,
        )
        assert membership.status == WorkspaceMembership.Status.SUSPENDED


class TestRequireWorkspaceAdmin:
    def test_returns_membership_for_admin(self, world):
        assert services.require_workspace_admin(world.admin, world.workspace) is not None

    def test_raises_for_suspended_admin(self, world):
        membership = WorkspaceMembership.objects.get(workspace=world.workspace, user=world.admin)
        membership.status = WorkspaceMembership.Status.SUSPENDED
        membership.save(update_fields=["status"])
        with pytest.raises(PermissionDenied):
            services.require_workspace_admin(world.admin, world.workspace)
