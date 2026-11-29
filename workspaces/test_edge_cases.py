"""HTTP edge cases and view coverage kept local to the workspaces package."""

import pytest
from django.urls import reverse

from conftest import TEST_PASSWORD, make_user
from operations.models import ApiToken, AuditEvent
from workspaces import services
from workspaces.models import WorkspaceMembership

pytestmark = pytest.mark.django_db


class TestInvitationViewEdges:
    def _login(self, client, user):
        assert client.login(username=user.username, password=TEST_PASSWORD)

    def test_revoking_an_accepted_invitation_flashes_an_error(self, client, world):
        invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        services.accept_invitation(user=make_user("joiner"), raw_token=raw)
        invitation.refresh_from_db()

        self._login(client, world.owner)
        response = client.post(
            reverse("invitation_revoke", args=[world.workspace.slug, invitation.id])
        )
        assert response.status_code == 302
        assert response.url == reverse("workspace_admin", args=[world.workspace.slug])

    def test_revoking_an_invitation_succeeds(self, client, world):
        invitation, _raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        self._login(client, world.owner)
        response = client.post(
            reverse("invitation_revoke", args=[world.workspace.slug, invitation.id])
        )
        assert response.status_code == 302
        invitation.refresh_from_db()
        assert invitation.revoked_at is not None

    def test_non_post_accept_redirects_home(self, client, world):
        _invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        joiner = make_user("joiner")
        self._login(client, joiner)
        response = client.put(reverse("invitation_accept", args=[raw]))
        assert response.status_code == 302
        assert response.url == reverse("home")
        assert not WorkspaceMembership.objects.filter(
            workspace=world.workspace, user=joiner
        ).exists()

    def test_posting_a_bad_token_flashes_and_redirects_home(self, client, world):
        joiner = make_user("joiner")
        self._login(client, joiner)
        response = client.post(reverse("invitation_accept", args=["garbage"]))
        assert response.status_code == 302
        assert response.url == reverse("home")
        assert not WorkspaceMembership.objects.filter(user=joiner).exists()

    def test_get_preview_and_post_accept(self, client, world):
        _invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="joiner@example.com"
        )
        joiner = make_user("joiner")
        self._login(client, joiner)
        preview = client.get(reverse("invitation_accept", args=[raw]))
        assert preview.status_code == 200
        response = client.post(reverse("invitation_accept", args=[raw]))
        assert response.status_code == 302
        assert WorkspaceMembership.objects.filter(
            workspace=world.workspace, user=joiner
        ).exists()

    def test_get_with_a_bad_token_redirects_home(self, client, world):
        self._login(client, make_user("joiner"))
        response = client.get(reverse("invitation_accept", args=["garbage"]))
        assert response.status_code == 302
        assert response.url == reverse("home")


class TestWorkspaceAdminViews:
    def _login(self, client, user):
        assert client.login(username=user.username, password=TEST_PASSWORD)

    def test_admin_page_renders(self, client, world):
        self._login(client, world.owner)
        response = client.get(reverse("workspace_admin", args=[world.workspace.slug]))
        assert response.status_code == 200

    def test_default_route_picks_a_workspace(self, client, world):
        self._login(client, world.owner)
        assert client.get(reverse("workspace_admin_default")).status_code == 200

    def test_outsider_is_forbidden(self, client, world):
        self._login(client, world.outsider)
        assert (
            client.get(reverse("workspace_admin", args=[world.workspace.slug])).status_code
            == 403
        )

    def test_creating_an_invitation_shows_the_link_once(self, client, world):
        self._login(client, world.owner)
        response = client.post(
            reverse("invitation_create", args=[world.workspace.slug]),
            {"email": "new@example.com", "role": "member"},
        )
        assert response.status_code == 200
        assert b"/invite/" in response.content

    def test_invalid_invitation_reports_an_error(self, client, world):
        self._login(client, world.owner)
        response = client.post(
            reverse("invitation_create", args=[world.workspace.slug]), {"email": "nope"}
        )
        assert response.status_code == 302

    def test_creating_and_revoking_a_token(self, client, world):
        self._login(client, world.owner)
        created = client.post(
            reverse("api_token_create", args=[world.workspace.slug]),
            {"name": "bot", "scope": "read"},
        )
        assert created.status_code == 200
        assert b"prk_" in created.content
        token = ApiToken.objects.get(name="bot")
        client.post(reverse("api_token_revoke", args=[world.workspace.slug, token.id]))
        token.refresh_from_db()
        assert token.revoked_at is not None
        assert AuditEvent.objects.filter(action=AuditEvent.Action.TOKEN_REVOKED).exists()

    def test_token_name_and_scope_are_validated(self, client, world):
        self._login(client, world.owner)
        client.post(reverse("api_token_create", args=[world.workspace.slug]), {"name": "  "})
        client.post(
            reverse("api_token_create", args=[world.workspace.slug]),
            {"name": "bot", "scope": "root"},
        )
        assert not ApiToken.objects.exists()

    def test_membership_status_endpoint(self, client, world):
        self._login(client, world.owner)
        client.post(
            reverse("membership_status", args=[world.workspace.slug]),
            {"user_id": world.member.id, "status": "suspended"},
        )
        assert (
            WorkspaceMembership.objects.get(
                workspace=world.workspace, user=world.member
            ).status
            == WorkspaceMembership.Status.SUSPENDED
        )

    def test_membership_status_rejects_a_bad_value(self, client, world):
        self._login(client, world.owner)
        client.post(
            reverse("membership_status", args=[world.workspace.slug]),
            {"user_id": world.member.id, "status": "banished"},
        )
        assert (
            WorkspaceMembership.objects.get(
                workspace=world.workspace, user=world.member
            ).status
            == WorkspaceMembership.Status.ACTIVE
        )
