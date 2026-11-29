"""Tenant isolation, proved rather than asserted.

Workspace A must not be able to read, search, address, download, or API-fetch
anything belonging to workspace B - through *any* surface. Each test below picks
one surface and tries to cross the boundary.
"""

import json

import pytest
from django.core.exceptions import PermissionDenied
from django.urls import reverse

from conftest import (
    TEST_PASSWORD,
    add_to_room,
    add_to_workspace,
    make_room,
    make_user,
    make_workspace,
)
from messages.attachments import create_attachment
from messages.models import Attachment, Notification
from messages.search import search_messages
from messages.services import (
    delete_message,
    replay_for_cursor,
    send_message,
    set_pinned,
    thread_replies,
    toggle_reaction,
)
from operations.models import ApiToken
from operations.tests import png
from rooms.policies import can_moderate_room, can_send_message, can_view_room
from rooms.selectors import rooms_for_user, visible_rooms_queryset

pytestmark = pytest.mark.django_db


class TwoTenants:
    """Two complete, unrelated workspaces with no shared membership."""

    def __init__(self):
        self.alice = make_user("alice")
        self.acme = make_workspace(self.alice, name="Acme")
        self.acme_room = make_room(self.acme, self.alice, name="acme-general")
        self.acme_message = send_message(
            room=self.acme_room,
            sender=self.alice,
            body="acme confidential roadmap",
            client_message_id="acme-1",
        ).message
        self.acme_file = create_attachment(
            uploader=self.alice, room=self.acme_room, upload=png("acme.png")
        )

        self.bob = make_user("bob")
        self.globex = make_workspace(self.bob, name="Globex")
        self.globex_room = make_room(self.globex, self.bob, name="globex-general")
        self.globex_message = send_message(
            room=self.globex_room,
            sender=self.bob,
            body="globex confidential roadmap",
            client_message_id="globex-1",
        ).message


@pytest.fixture
def tenants(db):
    return TwoTenants()


class TestPolicyBoundary:
    def test_a_tenant_cannot_view_the_other_tenants_room(self, tenants):
        assert not can_view_room(tenants.bob, tenants.acme_room)
        assert not can_view_room(tenants.alice, tenants.globex_room)

    def test_a_tenant_cannot_write_to_the_other_tenants_room(self, tenants):
        assert not can_send_message(tenants.bob, tenants.acme_room)

    def test_a_tenant_cannot_moderate_the_other_tenants_room(self, tenants):
        assert not can_moderate_room(tenants.bob, tenants.acme_room)

    def test_owning_a_workspace_confers_nothing_elsewhere(self, tenants):
        # Bob is an *owner* - the highest role - in his own workspace.
        assert can_moderate_room(tenants.bob, tenants.globex_room)
        assert not can_view_room(tenants.bob, tenants.acme_room)


class TestSelectorBoundary:
    def test_room_listings_never_cross_the_boundary(self, tenants):
        assert [room.name for room in rooms_for_user(tenants.bob)] == ["globex-general"]
        assert [room.name for room in rooms_for_user(tenants.alice)] == ["acme-general"]

    def test_the_visible_queryset_is_the_single_scoping_point(self, tenants):
        ids = set(visible_rooms_queryset(tenants.bob).values_list("pk", flat=True))
        assert tenants.acme_room.pk not in ids


class TestServiceBoundary:
    def test_sending_into_the_other_tenants_room_is_denied(self, tenants):
        with pytest.raises(PermissionDenied):
            send_message(
                room=tenants.acme_room,
                sender=tenants.bob,
                body="hello neighbour",
                client_message_id="x",
            )

    def test_reacting_across_the_boundary_is_denied(self, tenants):
        with pytest.raises(PermissionDenied):
            toggle_reaction(actor=tenants.bob, message=tenants.acme_message, emoji="👍")

    def test_deleting_across_the_boundary_is_denied(self, tenants):
        with pytest.raises(PermissionDenied):
            delete_message(actor=tenants.bob, message=tenants.acme_message)

    def test_pinning_across_the_boundary_is_denied(self, tenants):
        with pytest.raises(PermissionDenied):
            set_pinned(actor=tenants.bob, message=tenants.acme_message, pinned=True)

    def test_replaying_the_other_tenants_room_is_denied(self, tenants):
        with pytest.raises(PermissionDenied):
            replay_for_cursor(user=tenants.bob, room=tenants.acme_room, session_key="s1")

    def test_opening_a_thread_across_the_boundary_is_denied(self, tenants):
        with pytest.raises(PermissionDenied):
            thread_replies(
                user=tenants.bob, room=tenants.acme_room, parent_id=tenants.acme_message.id
            )

    def test_search_never_returns_the_other_tenants_content(self, tenants):
        assert not search_messages(user=tenants.bob, query="acme confidential")
        assert search_messages(user=tenants.alice, query="acme confidential")

    def test_scoping_search_to_a_foreign_room_returns_nothing(self, tenants):
        results = search_messages(
            user=tenants.bob, query="confidential", room=tenants.acme_room
        )
        assert results.messages == []

    def test_a_mention_cannot_reach_across_the_boundary(self, tenants):
        send_message(
            room=tenants.acme_room,
            sender=tenants.alice,
            body="@bob take a look",
            client_message_id="acme-2",
        )
        assert not Notification.objects.filter(user=tenants.bob).exists()


class TestHttpBoundary:
    def _login(self, client, user):
        client.login(username=user.username, password=TEST_PASSWORD)

    def test_the_room_page_is_forbidden(self, client, tenants):
        self._login(client, tenants.bob)
        assert client.get(
            reverse("room_detail", args=[tenants.acme_room.id])
        ).status_code == 403

    def test_history_is_forbidden(self, client, tenants):
        self._login(client, tenants.bob)
        assert client.get(
            reverse("history_fragment", args=[tenants.acme_room.id])
        ).status_code == 403

    def test_the_pins_panel_is_forbidden(self, client, tenants):
        self._login(client, tenants.bob)
        assert client.get(reverse("room_pins", args=[tenants.acme_room.id])).status_code == 403

    def test_uploading_into_a_foreign_room_is_forbidden(self, client, tenants):
        self._login(client, tenants.bob)
        assert client.post(
            reverse("attachment_upload", args=[tenants.acme_room.id]), {"file": png()}
        ).status_code == 403

    def test_downloading_a_foreign_attachment_is_a_404(self, client, tenants):
        self._login(client, tenants.bob)
        assert client.get(
            reverse("attachment_download", args=[tenants.acme_file.id])
        ).status_code == 404

    def test_pinning_a_foreign_message_is_forbidden(self, client, tenants):
        self._login(client, tenants.bob)
        assert client.post(
            reverse("message_pin", args=[tenants.acme_message.id]), {"pinned": "1"}
        ).status_code == 403

    def test_joining_a_foreign_room_is_forbidden(self, client, tenants):
        self._login(client, tenants.bob)
        assert client.post(
            reverse("room_join", args=[tenants.acme_room.id])
        ).status_code == 403

    def test_foreign_workspace_admin_is_forbidden(self, client, tenants):
        self._login(client, tenants.bob)
        assert client.get(
            reverse("workspace_admin", args=[tenants.acme.slug])
        ).status_code == 403

    def test_the_inbox_never_shows_foreign_rooms(self, client, tenants):
        # Fabricate the worst case: a notification pointing across the boundary.
        Notification.objects.create(
            user=tenants.bob,
            workspace=tenants.acme,
            room=tenants.acme_room,
            message=tenants.acme_message,
            actor=tenants.alice,
        )
        self._login(client, tenants.bob)
        content = client.get(reverse("inbox")).content
        assert b"acme-general" not in content
        assert b"acme confidential" not in content


class TestApiBoundary:
    def _token(self, workspace, owner, scope=ApiToken.Scope.WRITE):
        _token, raw = ApiToken.issue(
            workspace=workspace, owner=owner, name="bot", scope=scope
        )
        return {"HTTP_AUTHORIZATION": f"Bearer {raw}"}

    def test_a_token_lists_only_its_own_workspace(self, client, tenants):
        auth = self._token(tenants.globex, tenants.bob)
        payload = json.loads(client.get("/api/v1/rooms/", **auth).content)
        assert [room["name"] for room in payload["rooms"]] == ["globex-general"]

    def test_reading_a_foreign_room_is_a_404(self, client, tenants):
        auth = self._token(tenants.globex, tenants.bob)
        assert (
            client.get(f"/api/v1/rooms/{tenants.acme_room.id}/messages/", **auth).status_code
            == 404
        )

    def test_posting_into_a_foreign_room_is_a_404(self, client, tenants):
        auth = self._token(tenants.globex, tenants.bob)
        response = client.post(
            f"/api/v1/rooms/{tenants.acme_room.id}/send/",
            data=json.dumps({"body": "hi", "client_message_id": "x"}),
            content_type="application/json",
            **auth,
        )
        assert response.status_code == 404

    def test_a_token_cannot_reach_its_owners_other_workspace(self, client, tenants):
        """The sharpest case: one person, two workspaces, one token.

        Membership alone must not widen a token - the scope is the workspace it
        was issued for, not the union of everything its owner can see.
        """
        add_to_workspace(tenants.acme, tenants.bob)
        add_to_room(tenants.acme_room, tenants.bob)
        assert can_view_room(tenants.bob, tenants.acme_room)

        auth = self._token(tenants.globex, tenants.bob)
        payload = json.loads(client.get("/api/v1/rooms/", **auth).content)
        assert [room["name"] for room in payload["rooms"]] == ["globex-general"]
        assert (
            client.get(f"/api/v1/rooms/{tenants.acme_room.id}/messages/", **auth).status_code
            == 404
        )


class TestSuspendedTenant:
    def test_suspending_a_workspace_revokes_every_surface(self, client, tenants):
        from workspaces.models import Workspace

        tenants.acme.status = Workspace.Status.SUSPENDED
        tenants.acme.save(update_fields=["status"])
        tenants.acme_room.refresh_from_db()

        assert not can_view_room(tenants.alice, tenants.acme_room)
        assert not rooms_for_user(tenants.alice).exists()
        assert not search_messages(user=tenants.alice, query="confidential")

        client.login(username="alice", password=TEST_PASSWORD)
        assert client.get(
            reverse("room_detail", args=[tenants.acme_room.id])
        ).status_code == 403
        assert client.get(
            reverse("attachment_download", args=[tenants.acme_file.id])
        ).status_code == 404

    def test_a_suspended_workspace_disables_its_tokens(self, client, tenants):
        from workspaces.models import Workspace

        _token, raw = ApiToken.issue(
            workspace=tenants.acme, owner=tenants.alice, name="bot"
        )
        assert (
            client.get("/api/v1/rooms/", HTTP_AUTHORIZATION=f"Bearer {raw}").status_code == 200
        )

        tenants.acme.status = Workspace.Status.SUSPENDED
        tenants.acme.save(update_fields=["status"])
        assert (
            client.get("/api/v1/rooms/", HTTP_AUTHORIZATION=f"Bearer {raw}").status_code == 401
        )


class TestAttachmentBoundary:
    def test_attachments_are_bound_to_their_room(self, tenants):
        # Bob tries to staple Alice's upload onto one of his own messages.
        from django.core.exceptions import ValidationError

        with pytest.raises(ValidationError):
            send_message(
                room=tenants.globex_room,
                sender=tenants.bob,
                body="see attached",
                client_message_id="g-2",
                attachment_ids=[tenants.acme_file.id],
            )
        tenants.acme_file.refresh_from_db()
        assert tenants.acme_file.message_id is None
        assert not Attachment.objects.filter(
            room=tenants.globex_room, message__isnull=False
        ).exists()
