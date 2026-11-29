"""Operations: probes, structured logging, audit trail, API, and commands."""

import json
import logging
from datetime import timedelta
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.urls import reverse
from django.utils import timezone

from conftest import TEST_PASSWORD, make_user
from messages.attachments import create_attachment
from messages.models import Attachment, Message, MessageEdit, MessageReaction
from messages.services import send_message, toggle_reaction
from operations import audit
from django.core.cache import cache
from operations.logging import (
    JSONFormatter,
    RequestIDFilter,
    get_request_id,
    new_request_id,
    reset_request_id,
    set_request_id,
)
from operations.middleware import RequestIDMiddleware
from operations.models import ApiToken, AuditEvent
from workspaces.models import WorkspaceMembership

pytestmark = pytest.mark.django_db


def png(name="shot.png"):
    return SimpleUploadedFile(name, b"\x89PNG\r\n\x1a\n" + b"0" * 64, content_type="image/png")


# --- probes ---------------------------------------------------------------------


class TestProbes:
    def test_livez_never_touches_dependencies(self, client):
        response = client.get("/livez")
        assert response.status_code == 200
        assert json.loads(response.content)["ok"] is True

    def test_healthz_is_an_alias_of_livez(self, client):
        assert client.get("/healthz").status_code == 200

    def test_readyz_reports_every_dependency(self, client, settings):
        settings.DEBUG = False
        payload = json.loads(client.get("/readyz").content)
        assert payload["ok"] is True
        assert set(payload["checks"]) == {"database", "cache", "channel_layer"}
        assert "debug" not in payload

    def test_readyz_exposes_debug_only_when_debug_is_on(self, client, settings):
        settings.DEBUG = True
        payload = json.loads(client.get("/readyz").content)
        assert payload["debug"] is True

    def test_readyz_is_503_when_a_dependency_fails(self, client, monkeypatch):
        import operations.views as views

        monkeypatch.setattr(views, "_check_cache", lambda: (_ for _ in ()).throw(RuntimeError()))
        response = client.get("/readyz")
        assert response.status_code == 503
        assert json.loads(response.content)["checks"]["cache"] is False

    def test_probes_are_not_cached(self, client):
        assert "no-cache" in client.get("/livez")["Cache-Control"]


# --- logging --------------------------------------------------------------------


class TestRequestIdContext:
    def test_default_is_a_placeholder(self):
        assert get_request_id() == "-"

    def test_set_and_reset(self):
        token = set_request_id("abc123")
        assert get_request_id() == "abc123"
        reset_request_id(token)
        assert get_request_id() == "-"

    def test_reset_tolerates_none(self):
        reset_request_id(None)

    def test_new_ids_are_distinct_and_short(self):
        first, second = new_request_id(), new_request_id()
        assert first != second
        assert len(first) == 16


class TestRequestIDFilter:
    def test_attaches_the_ambient_id(self):
        record = logging.LogRecord("x", logging.INFO, "f", 1, "hello", None, None)
        token = set_request_id("req-1")
        try:
            assert RequestIDFilter().filter(record)
            assert record.request_id == "req-1"
        finally:
            reset_request_id(token)

    def test_does_not_overwrite_an_explicit_id(self):
        record = logging.LogRecord("x", logging.INFO, "f", 1, "hello", None, None)
        record.request_id = "explicit"
        RequestIDFilter().filter(record)
        assert record.request_id == "explicit"


class TestJSONFormatter:
    def test_emits_one_json_object(self):
        record = logging.LogRecord("x", logging.WARNING, "f", 1, "hello %s", ("world",), None)
        payload = json.loads(JSONFormatter().format(record))
        assert payload["message"] == "hello world"
        assert payload["level"] == "WARNING"
        assert payload["logger"] == "x"

    def test_includes_extra_fields(self):
        record = logging.LogRecord("x", logging.INFO, "f", 1, "hi", None, None)
        record.room_id = 7
        assert json.loads(JSONFormatter().format(record))["room_id"] == 7

    def test_falls_back_to_repr_for_unserialisable_extras(self):
        record = logging.LogRecord("x", logging.INFO, "f", 1, "hi", None, None)
        record.weird = object()
        assert "object object" in json.loads(JSONFormatter().format(record))["weird"]

    def test_includes_exception_text(self):
        try:
            raise ValueError("boom")
        except ValueError:
            import sys

            record = logging.LogRecord(
                "x", logging.ERROR, "f", 1, "failed", None, sys.exc_info()
            )
        assert "ValueError" in json.loads(JSONFormatter().format(record))["exception"]


class TestRequestIDMiddleware:
    def _call(self, meta=None):
        seen = {}

        def get_response(request):
            from django.http import HttpResponse

            seen["id"] = get_request_id()
            return HttpResponse("ok")

        from django.test import RequestFactory

        request = RequestFactory().get("/", **(meta or {}))
        response = RequestIDMiddleware(get_response)(request)
        return request, response, seen["id"]

    def test_generates_an_id_when_none_is_supplied(self):
        request, response, ambient = self._call()
        assert response["X-Request-ID"] == request.request_id
        assert ambient == request.request_id

    def test_honours_an_inbound_header(self):
        _request, response, _ = self._call({"HTTP_X_REQUEST_ID": "upstream-42"})
        assert response["X-Request-ID"] == "upstream-42"

    def test_truncates_an_absurd_inbound_header(self):
        _request, response, _ = self._call({"HTTP_X_REQUEST_ID": "x" * 500})
        assert len(response["X-Request-ID"]) == 64

    def test_falls_back_for_non_ascii_input(self):
        _request, response, _ = self._call({"HTTP_X_REQUEST_ID": "héllo"})
        assert response["X-Request-ID"] != "héllo"

    def test_context_is_reset_after_the_request(self):
        self._call()
        assert get_request_id() == "-"

    def test_context_is_reset_even_when_the_view_raises(self):
        def boom(_request):
            raise RuntimeError("nope")

        from django.test import RequestFactory

        with pytest.raises(RuntimeError):
            RequestIDMiddleware(boom)(RequestFactory().get("/"))
        assert get_request_id() == "-"


# --- audit -----------------------------------------------------------------------


class TestAudit:
    def test_records_an_event_with_snapshots(self, world):
        event = audit.record(
            action=AuditEvent.Action.ROOM_CREATED,
            actor=world.owner,
            workspace=world.workspace,
            target=world.room,
            metadata={"room_type": "public"},
        )
        assert event.actor_label == "owner"
        assert event.target_type == "room"
        assert event.target_id == str(world.room.id)
        assert event.metadata == {"room_type": "public"}

    def test_survives_a_missing_actor(self, world):
        event = audit.record(action=AuditEvent.Action.RETENTION_APPLIED, workspace=world.workspace)
        assert event.actor is None
        assert event.actor_label == ""

    def test_never_raises_when_the_write_fails(self, world, monkeypatch):
        def explode(**_kwargs):
            raise RuntimeError("database on fire")

        monkeypatch.setattr(AuditEvent.objects, "create", explode)
        assert (
            audit.record(action=AuditEvent.Action.ROOM_CREATED, workspace=world.workspace) is None
        )

    def test_labels_are_truncated(self, world):
        event = audit.record(
            action=AuditEvent.Action.ROOM_UPDATED,
            workspace=world.workspace,
            target_label="x" * 900,
        )
        assert len(event.target_label) == 255

    def test_captures_the_request_id(self, world):
        token = set_request_id("req-77")
        try:
            event = audit.record(
                action=AuditEvent.Action.ROOM_CREATED, workspace=world.workspace
            )
        finally:
            reset_request_id(token)
        assert event.request_id == "req-77"

    def test_str_is_readable(self, world):
        event = audit.record(
            action=AuditEvent.Action.ROOM_CREATED, actor=world.owner, workspace=world.workspace
        )
        assert "owner" in str(event)

    def test_moderation_is_audited_but_self_deletion_is_not(self, world):
        message = send_message(
            room=world.room, sender=world.member, body="spam", client_message_id="c1"
        ).message
        from messages.services import delete_message, moderate_message

        delete_message(actor=world.member, message=message)
        assert not AuditEvent.objects.filter(
            action=AuditEvent.Action.MESSAGE_MODERATED
        ).exists()

        other = send_message(
            room=world.room, sender=world.member, body="spam again", client_message_id="c2"
        ).message
        moderate_message(actor=world.admin, message=other)
        assert AuditEvent.objects.filter(action=AuditEvent.Action.MESSAGE_MODERATED).exists()


# --- api tokens ------------------------------------------------------------------


class TestApiTokenModel:
    def test_issue_returns_a_prefixed_secret(self, world):
        token, raw = ApiToken.issue(
            workspace=world.workspace, owner=world.owner, name="bot"
        )
        assert raw.startswith("prk_")
        assert token.prefix == raw[:8]
        assert token.token_hash == ApiToken.hash_token(raw)
        assert raw not in token.token_hash

    def test_is_active_respects_revocation_and_expiry(self, world):
        token, _raw = ApiToken.issue(workspace=world.workspace, owner=world.owner, name="bot")
        assert token.is_active

        token.expires_at = timezone.now() - timedelta(seconds=1)
        assert not token.is_active

        token.expires_at = None
        token.revoked_at = timezone.now()
        assert not token.is_active

    def test_str_shows_the_prefix_not_the_secret(self, world):
        token, raw = ApiToken.issue(workspace=world.workspace, owner=world.owner, name="bot")
        assert token.prefix in str(token)
        assert raw not in str(token)


# --- api endpoints ----------------------------------------------------------------


@pytest.fixture
def api_token(world):
    cache.clear()
    token, raw = ApiToken.issue(
        workspace=world.workspace, owner=world.owner, name="bot", scope=ApiToken.Scope.WRITE
    )
    return token, raw


def auth(raw):
    return {"HTTP_AUTHORIZATION": f"Bearer {raw}"}


class TestApiAuthentication:
    def test_missing_header_is_401(self, client):
        assert client.get("/api/v1/rooms/").status_code == 401

    def test_wrong_scheme_is_401(self, client, api_token):
        _token, raw = api_token
        assert client.get("/api/v1/rooms/", HTTP_AUTHORIZATION=f"Token {raw}").status_code == 401

    def test_unknown_token_is_401(self, client):
        assert client.get("/api/v1/rooms/", **auth("prk_nope")).status_code == 401

    def test_empty_bearer_token_is_401(self, client):
        assert client.get("/api/v1/rooms/", HTTP_AUTHORIZATION="Bearer ").status_code == 401

    def test_inactive_owner_disables_the_token(self, client, world, api_token):
        _token, raw = api_token
        world.owner.is_active = False
        world.owner.save(update_fields=["is_active"])
        assert client.get("/api/v1/rooms/", **auth(raw)).status_code == 401

    def test_revoked_token_is_401(self, client, api_token):
        token, raw = api_token
        token.revoked_at = timezone.now()
        token.save(update_fields=["revoked_at"])
        assert client.get("/api/v1/rooms/", **auth(raw)).status_code == 401

    def test_expired_token_is_401(self, client, api_token):
        token, raw = api_token
        token.expires_at = timezone.now() - timedelta(seconds=1)
        token.save(update_fields=["expires_at"])
        assert client.get("/api/v1/rooms/", **auth(raw)).status_code == 401

    def test_suspending_the_owner_disables_the_token(self, client, world, api_token):
        _token, raw = api_token
        membership = WorkspaceMembership.objects.get(
            workspace=world.workspace, user=world.owner
        )
        membership.status = WorkspaceMembership.Status.SUSPENDED
        membership.save(update_fields=["status"])
        assert client.get("/api/v1/rooms/", **auth(raw)).status_code == 401

    def test_last_used_is_recorded(self, client, api_token):
        token, raw = api_token
        client.get("/api/v1/rooms/", **auth(raw))
        token.refresh_from_db()
        assert token.last_used_at is not None

    def test_rate_limit_returns_429(self, client, api_token, settings):
        settings.API_RATE_LIMIT_PER_MINUTE = 2
        _token, raw = api_token
        for _ in range(2):
            assert client.get("/api/v1/rooms/", **auth(raw)).status_code == 200
        assert client.get("/api/v1/rooms/", **auth(raw)).status_code == 429


class TestApiRooms:
    def test_lists_visible_rooms(self, client, world, api_token):
        _token, raw = api_token
        payload = json.loads(client.get("/api/v1/rooms/", **auth(raw)).content)
        assert {room["name"] for room in payload["rooms"]} == {"general", "secret"}
        assert payload["total"] == 2
        assert payload["truncated"] is False

    def test_only_lists_rooms_in_the_token_workspace(self, client, world, api_token):
        from conftest import make_room, make_workspace

        other_owner = make_user("otherowner")
        other_workspace = make_workspace(other_owner, name="Other")
        make_room(other_workspace, other_owner, name="elsewhere")

        _token, raw = api_token
        payload = json.loads(client.get("/api/v1/rooms/", **auth(raw)).content)
        assert "elsewhere" not in {room["name"] for room in payload["rooms"]}

    def test_signals_truncation_when_over_page_size(self, client, world, api_token, monkeypatch):
        from conftest import make_room
        from operations import api as api_module

        monkeypatch.setattr(api_module, "MAX_PAGE_SIZE", 1)
        make_room(world.workspace, world.owner, name="extra")
        _token, raw = api_token
        payload = json.loads(client.get("/api/v1/rooms/", **auth(raw)).content)
        assert len(payload["rooms"]) == 1
        assert payload["total"] >= 2
        assert payload["truncated"] is True


class TestApiMessages:
    def _seed(self, world, count=3):
        return [
            send_message(
                room=world.room,
                sender=world.owner,
                body=f"m{index}",
                client_message_id=f"c{index}",
            ).message
            for index in range(count)
        ]

    def test_returns_messages_oldest_first(self, client, world, api_token):
        self._seed(world)
        _token, raw = api_token
        payload = json.loads(
            client.get(f"/api/v1/rooms/{world.room.id}/messages/", **auth(raw)).content
        )
        assert [m["body"] for m in payload["messages"]] == ["m0", "m1", "m2"]
        assert payload["next_since_seq"] == 3

    def test_since_seq_pages_forward(self, client, world, api_token):
        self._seed(world)
        _token, raw = api_token
        payload = json.loads(
            client.get(
                f"/api/v1/rooms/{world.room.id}/messages/?since_seq=2", **auth(raw)
            ).content
        )
        assert [m["body"] for m in payload["messages"]] == ["m2"]

    def test_limit_is_clamped(self, client, world, api_token):
        self._seed(world, count=5)
        _token, raw = api_token
        payload = json.loads(
            client.get(f"/api/v1/rooms/{world.room.id}/messages/?limit=2", **auth(raw)).content
        )
        assert len(payload["messages"]) == 2
        assert [m["body"] for m in payload["messages"]] == ["m0", "m1"]
        assert payload["next_since_seq"] == 2

    def test_limit_pages_are_contiguous(self, client, world, api_token):
        self._seed(world, count=5)
        _token, raw = api_token
        first = json.loads(
            client.get(f"/api/v1/rooms/{world.room.id}/messages/?limit=2", **auth(raw)).content
        )
        second = json.loads(
            client.get(
                f"/api/v1/rooms/{world.room.id}/messages/?limit=2&since_seq={first['next_since_seq']}",
                **auth(raw),
            ).content
        )
        assert [m["body"] for m in first["messages"]] == ["m0", "m1"]
        assert [m["body"] for m in second["messages"]] == ["m2", "m3"]

    def test_bad_limit_is_400(self, client, world, api_token):
        _token, raw = api_token
        assert (
            client.get(
                f"/api/v1/rooms/{world.room.id}/messages/?limit=lots", **auth(raw)
            ).status_code
            == 400
        )

    def test_bad_since_seq_is_400(self, client, world, api_token):
        _token, raw = api_token
        assert (
            client.get(
                f"/api/v1/rooms/{world.room.id}/messages/?since_seq=soon", **auth(raw)
            ).status_code
            == 400
        )

    def test_negative_since_seq_is_400(self, client, world, api_token):
        _token, raw = api_token
        assert (
            client.get(
                f"/api/v1/rooms/{world.room.id}/messages/?since_seq=-1", **auth(raw)
            ).status_code
            == 400
        )

    def test_unknown_room_is_404(self, client, api_token):
        _token, raw = api_token
        assert client.get("/api/v1/rooms/999999/messages/", **auth(raw)).status_code == 404

    def test_tombstoned_bodies_are_blank(self, client, world, api_token):
        message = self._seed(world, count=1)[0]
        from messages.services import moderate_message

        moderate_message(actor=world.admin, message=message)
        _token, raw = api_token
        payload = json.loads(
            client.get(f"/api/v1/rooms/{world.room.id}/messages/", **auth(raw)).content
        )
        assert payload["messages"][0]["body"] == ""

    def test_attachments_are_listed(self, client, world, api_token):
        attachment = create_attachment(uploader=world.owner, room=world.room, upload=png())
        send_message(
            room=world.room,
            sender=world.owner,
            body="see",
            client_message_id="c1",
            attachment_ids=[attachment.id],
        )
        _token, raw = api_token
        payload = json.loads(
            client.get(f"/api/v1/rooms/{world.room.id}/messages/", **auth(raw)).content
        )
        assert payload["messages"][0]["attachments"][0]["name"] == "shot.png"


class TestApiSend:
    def test_write_token_can_post(self, client, world, api_token):
        _token, raw = api_token
        response = client.post(
            f"/api/v1/rooms/{world.room.id}/send/",
            data=json.dumps({"body": "from ci", "client_message_id": "ci-1"}),
            content_type="application/json",
            **auth(raw),
        )
        assert response.status_code == 201
        assert json.loads(response.content)["created"] is True
        assert Message.objects.filter(body="from ci").exists()

    def test_replaying_the_same_client_id_is_idempotent(self, client, world, api_token):
        _token, raw = api_token
        body = json.dumps({"body": "from ci", "client_message_id": "ci-1"})
        client.post(
            f"/api/v1/rooms/{world.room.id}/send/",
            data=body,
            content_type="application/json",
            **auth(raw),
        )
        response = client.post(
            f"/api/v1/rooms/{world.room.id}/send/",
            data=body,
            content_type="application/json",
            **auth(raw),
        )
        assert response.status_code == 200
        assert json.loads(response.content)["created"] is False
        assert Message.objects.filter(body="from ci").count() == 1

    def test_read_only_token_is_403(self, client, world):
        _token, raw = ApiToken.issue(
            workspace=world.workspace, owner=world.owner, name="ro", scope=ApiToken.Scope.READ
        )
        response = client.post(
            f"/api/v1/rooms/{world.room.id}/send/",
            data=json.dumps({"body": "hi", "client_message_id": "x"}),
            content_type="application/json",
            **auth(raw),
        )
        assert response.status_code == 403

    def test_client_message_id_is_required(self, client, world, api_token):
        _token, raw = api_token
        response = client.post(
            f"/api/v1/rooms/{world.room.id}/send/",
            data=json.dumps({"body": "hi"}),
            content_type="application/json",
            **auth(raw),
        )
        assert response.status_code == 400

    def test_invalid_json_is_400(self, client, world, api_token):
        _token, raw = api_token
        response = client.post(
            f"/api/v1/rooms/{world.room.id}/send/",
            data="{oops",
            content_type="application/json",
            **auth(raw),
        )
        assert response.status_code == 400

    def test_a_json_array_body_is_400(self, client, world, api_token):
        _token, raw = api_token
        response = client.post(
            f"/api/v1/rooms/{world.room.id}/send/",
            data=json.dumps([1, 2]),
            content_type="application/json",
            **auth(raw),
        )
        assert response.status_code == 400

    def test_oversized_request_is_413(self, client, world, api_token):
        _token, raw = api_token
        response = client.post(
            f"/api/v1/rooms/{world.room.id}/send/",
            data=json.dumps({"body": "x" * 200_000, "client_message_id": "big"}),
            content_type="application/json",
            **auth(raw),
        )
        assert response.status_code == 413

    def test_a_room_the_owner_cannot_write_to_is_403(self, client, world):
        _token, raw = ApiToken.issue(
            workspace=world.workspace,
            owner=world.reader,
            name="reader-bot",
            scope=ApiToken.Scope.WRITE,
        )
        response = client.post(
            f"/api/v1/rooms/{world.room.id}/send/",
            data=json.dumps({"body": "hi", "client_message_id": "x"}),
            content_type="application/json",
            **auth(raw),
        )
        assert response.status_code == 403

    def test_a_room_outside_the_workspace_is_404(self, client, world, api_token):
        from conftest import make_room, make_workspace

        other_owner = make_user("otherowner")
        other_workspace = make_workspace(other_owner, name="Other")
        other_room = make_room(other_workspace, other_owner, name="elsewhere")

        _token, raw = api_token
        response = client.post(
            f"/api/v1/rooms/{other_room.id}/send/",
            data=json.dumps({"body": "hi", "client_message_id": "x"}),
            content_type="application/json",
            **auth(raw),
        )
        assert response.status_code == 404

    def test_a_private_room_the_owner_cannot_see_is_404(self, client, world):
        from conftest import add_to_workspace

        stranger = make_user("apitokenstranger")
        add_to_workspace(world.workspace, stranger)
        _token, raw = ApiToken.issue(
            workspace=world.workspace,
            owner=stranger,
            name="stranger-bot",
            scope=ApiToken.Scope.WRITE,
        )
        response = client.post(
            f"/api/v1/rooms/{world.private.id}/send/",
            data=json.dumps({"body": "hi", "client_message_id": "x"}),
            content_type="application/json",
            **auth(raw),
        )
        assert response.status_code == 404

    def test_wrong_method_is_405(self, client, world, api_token):
        _token, raw = api_token
        assert client.get(f"/api/v1/rooms/{world.room.id}/send/", **auth(raw)).status_code == 405


# --- workspace admin views ---------------------------------------------------------


class TestWorkspaceAdminViews:
    def _login(self, client, user):
        client.login(username=user.username, password=TEST_PASSWORD)

    def test_admin_page_renders(self, client, world):
        self._login(client, world.owner)
        response = client.get(reverse("workspace_admin", args=[world.workspace.slug]))
        assert response.status_code == 200
        assert b"Audit trail" in response.content

    def test_default_route_picks_a_workspace(self, client, world):
        self._login(client, world.owner)
        assert client.get(reverse("workspace_admin_default")).status_code == 200

    def test_member_is_forbidden(self, client, world):
        self._login(client, world.member)
        assert (
            client.get(reverse("workspace_admin", args=[world.workspace.slug])).status_code == 403
        )

    def test_outsider_is_forbidden(self, client, world):
        self._login(client, world.outsider)
        assert (
            client.get(reverse("workspace_admin", args=[world.workspace.slug])).status_code == 403
        )

    def test_creating_an_invitation_shows_the_link_once(self, client, world):
        self._login(client, world.owner)
        response = client.post(
            reverse("invitation_create", args=[world.workspace.slug]),
            {"email": "new@example.com", "role": "member"},
        )
        assert response.status_code == 200
        assert b"/invite/" in response.content
        # The secret must not be parked in the session store.
        assert "issued_invite_url" not in client.session

    def test_invalid_invitation_reports_an_error(self, client, world):
        self._login(client, world.owner)
        response = client.post(
            reverse("invitation_create", args=[world.workspace.slug]), {"email": "nope"}
        )
        assert response.status_code == 302

    def test_creating_a_token_shows_it_once_and_never_stores_it(self, client, world):
        self._login(client, world.owner)
        response = client.post(
            reverse("api_token_create", args=[world.workspace.slug]),
            {"name": "bot", "scope": "read"},
        )
        assert response.status_code == 200
        assert b"prk_" in response.content
        assert "issued_api_token" not in client.session

        token = ApiToken.objects.get(name="bot")
        assert token.token_hash not in response.content.decode()

    def test_token_name_is_required(self, client, world):
        self._login(client, world.owner)
        client.post(reverse("api_token_create", args=[world.workspace.slug]), {"name": "  "})
        assert not ApiToken.objects.exists()

    def test_token_scope_is_validated(self, client, world):
        self._login(client, world.owner)
        client.post(
            reverse("api_token_create", args=[world.workspace.slug]),
            {"name": "bot", "scope": "root"},
        )
        assert not ApiToken.objects.exists()

    def test_revoking_a_token(self, client, world):
        token, _raw = ApiToken.issue(
            workspace=world.workspace, owner=world.owner, name="bot"
        )
        self._login(client, world.owner)
        client.post(reverse("api_token_revoke", args=[world.workspace.slug, token.id]))
        token.refresh_from_db()
        assert token.revoked_at is not None
        assert AuditEvent.objects.filter(action=AuditEvent.Action.TOKEN_REVOKED).exists()

    def test_revoking_an_invitation(self, client, world):
        from workspaces import services

        invitation, _raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="new@example.com"
        )
        self._login(client, world.owner)
        client.post(
            reverse("invitation_revoke", args=[world.workspace.slug, invitation.id])
        )
        invitation.refresh_from_db()
        assert invitation.revoked_at is not None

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

    def test_accepting_an_invitation_over_http(self, client, world):
        from workspaces import services

        _invitation, raw = services.create_invitation(
            actor=world.owner, workspace=world.workspace, email="joiner@example.com"
        )
        joiner = make_user("joiner")
        self._login(client, joiner)
        preview = client.get(reverse("invitation_accept", args=[raw]))
        assert preview.status_code == 200
        assert not WorkspaceMembership.objects.filter(
            workspace=world.workspace, user=joiner
        ).exists()
        response = client.post(reverse("invitation_accept", args=[raw]))
        assert response.status_code == 302
        assert WorkspaceMembership.objects.filter(
            workspace=world.workspace, user=joiner
        ).exists()

    def test_accepting_a_bad_invitation_redirects_home(self, client, world):
        joiner = make_user("joiner")
        self._login(client, joiner)
        response = client.get(reverse("invitation_accept", args=["garbage"]))
        assert response.status_code == 302
        assert not WorkspaceMembership.objects.filter(user=joiner).exists()


# --- management commands -------------------------------------------------------------


class TestPurgeDeliveryCursors:
    def test_deletes_only_stale_rows(self, world):
        from messages.models import DeliveryCursor
        from messages.services import record_delivered

        record_delivered(
            user=world.member, room=world.room, session_key="fresh", seq=1, state_seq=1
        )
        stale = record_delivered(
            user=world.member, room=world.room, session_key="stale", seq=1, state_seq=1
        )
        DeliveryCursor.objects.filter(pk=stale.pk).update(
            updated_at=timezone.now() - timedelta(days=99)
        )

        out = StringIO()
        call_command("purge_delivery_cursors", "--days", "30", stdout=out)
        assert "Deleted 1" in out.getvalue()

    def test_rejects_a_nonsense_window(self):
        with pytest.raises(CommandError):
            call_command("purge_delivery_cursors", "--days", "0")


class TestPurgeOrphanAttachments:
    def test_dry_run_reports_without_deleting(self, world):
        create_attachment(uploader=world.member, room=world.room, upload=png())
        Attachment.objects.update(created_at=timezone.now() - timedelta(days=3))

        out = StringIO()
        call_command("purge_orphan_attachments", "--dry-run", stdout=out)
        assert "Would delete 1" in out.getvalue()
        assert Attachment.objects.count() == 1

    def test_deletes_unclaimed_uploads(self, world):
        create_attachment(uploader=world.member, room=world.room, upload=png())
        Attachment.objects.update(created_at=timezone.now() - timedelta(days=3))

        call_command("purge_orphan_attachments", stdout=StringIO())
        assert Attachment.objects.count() == 0

    def test_keeps_claimed_uploads(self, world):
        attachment = create_attachment(uploader=world.member, room=world.room, upload=png())
        send_message(
            room=world.room,
            sender=world.member,
            body="see",
            client_message_id="c1",
            attachment_ids=[attachment.id],
        )
        Attachment.objects.update(created_at=timezone.now() - timedelta(days=3))

        call_command("purge_orphan_attachments", stdout=StringIO())
        assert Attachment.objects.count() == 1

    def test_keeps_recent_uploads(self, world):
        create_attachment(uploader=world.member, room=world.room, upload=png())
        call_command("purge_orphan_attachments", stdout=StringIO())
        assert Attachment.objects.count() == 1


class TestApplyRetention:
    def _age(self, world, days=90):
        Message.objects.update(created_at=timezone.now() - timedelta(days=days))
        world.workspace.message_retention_days = 30
        world.workspace.save(update_fields=["message_retention_days"])

    def test_does_nothing_without_a_policy(self, world):
        send_message(room=world.room, sender=world.owner, body="keep", client_message_id="c1")
        Message.objects.update(created_at=timezone.now() - timedelta(days=999))
        call_command("apply_retention", stdout=StringIO())
        assert Message.objects.get().body == "keep"

    def test_dry_run_changes_nothing(self, world):
        send_message(room=world.room, sender=world.owner, body="old", client_message_id="c1")
        self._age(world)
        out = StringIO()
        call_command("apply_retention", "--dry-run", stdout=out)
        assert "would redact 1" in out.getvalue()
        assert Message.objects.get().body == "old"

    def test_redacts_expired_messages_but_keeps_the_sequence(self, world):
        message = send_message(
            room=world.room, sender=world.owner, body="old", client_message_id="c1"
        ).message
        toggle_reaction(actor=world.member, message=message, emoji="👍")
        self._age(world)

        prior_state = message.room_state_seq
        call_command("apply_retention", stdout=StringIO())
        message.refresh_from_db()
        assert message.body == ""
        assert message.status == Message.Status.DELETED
        assert message.commit_seq == 1
        assert message.room_state_seq > prior_state
        assert not MessageReaction.objects.exists()
        assert not MessageEdit.objects.exists()

    def test_removes_attachments_of_expired_messages(self, world):
        attachment = create_attachment(uploader=world.member, room=world.room, upload=png())
        send_message(
            room=world.room,
            sender=world.member,
            body="old",
            client_message_id="c1",
            attachment_ids=[attachment.id],
        )
        self._age(world)
        call_command("apply_retention", stdout=StringIO())
        assert not Attachment.objects.exists()

    def test_keeps_messages_inside_the_window(self, world):
        send_message(room=world.room, sender=world.owner, body="new", client_message_id="c1")
        world.workspace.message_retention_days = 30
        world.workspace.save(update_fields=["message_retention_days"])
        call_command("apply_retention", stdout=StringIO())
        assert Message.objects.get().body == "new"

    def test_can_be_scoped_to_one_workspace(self, world):
        send_message(room=world.room, sender=world.owner, body="old", client_message_id="c1")
        self._age(world)
        call_command("apply_retention", "--workspace", world.workspace.slug, stdout=StringIO())
        assert Message.objects.get().body == ""

    def test_unknown_workspace_is_an_error(self, world):
        with pytest.raises(CommandError):
            call_command("apply_retention", "--workspace", "nope")

    def test_writes_an_audit_event(self, world):
        send_message(room=world.room, sender=world.owner, body="old", client_message_id="c1")
        self._age(world)
        call_command("apply_retention", stdout=StringIO())
        assert AuditEvent.objects.filter(
            action=AuditEvent.Action.RETENTION_APPLIED
        ).exists()


class TestExportWorkspace:
    def test_exports_ndjson_without_bodies_by_default(self, world, tmp_path):
        send_message(room=world.room, sender=world.owner, body="secret", client_message_id="c1")
        path = tmp_path / "export.ndjson"
        call_command("export_workspace", world.workspace.slug, "--output", str(path))

        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        kinds = {record["type"] for record in records}
        assert {"workspace", "workspace_member", "room", "room_member", "message"} <= kinds
        assert all("body" not in r for r in records if r["type"] == "message")

    def test_include_bodies_opts_in(self, world, tmp_path):
        send_message(room=world.room, sender=world.owner, body="secret", client_message_id="c1")
        path = tmp_path / "export.ndjson"
        call_command(
            "export_workspace", world.workspace.slug, "--output", str(path), "--include-bodies"
        )
        assert "secret" in path.read_text(encoding="utf-8")

    def test_unknown_workspace_is_an_error(self):
        with pytest.raises(CommandError):
            call_command("export_workspace", "nope")

    def test_writes_an_audit_event(self, world, tmp_path):
        call_command(
            "export_workspace", world.workspace.slug, "--output", str(tmp_path / "e.ndjson")
        )
        assert AuditEvent.objects.filter(action=AuditEvent.Action.DATA_EXPORTED).exists()


class TestVerifyIntegrity:
    def test_passes_on_healthy_data(self, world):
        send_message(room=world.room, sender=world.owner, body="hi", client_message_id="c1")
        out = StringIO()
        call_command("verify_integrity", stdout=out)
        assert "invariants hold" in out.getvalue()

    def test_detects_commit_seq_gaps(self, world):
        first = send_message(
            room=world.room, sender=world.owner, body="hi", client_message_id="c1"
        ).message
        send_message(room=world.room, sender=world.owner, body="bye", client_message_id="c2")
        # Simulate a hole without deleting the row constraint path: bump seq.
        from messages.models import Message

        Message.objects.filter(pk=first.pk).update(commit_seq=99)
        world.room.last_commit_seq = 99
        world.room.save(update_fields=["last_commit_seq"])
        with pytest.raises(SystemExit):
            call_command("verify_integrity", stdout=StringIO(), stderr=StringIO())

    def test_detects_non_one_based_sequences(self, world):
        message = send_message(
            room=world.room, sender=world.owner, body="hi", client_message_id="c1"
        ).message
        from messages.models import Message

        Message.objects.filter(pk=message.pk).update(commit_seq=0)
        world.room.last_commit_seq = 0
        world.room.save(update_fields=["last_commit_seq"])
        with pytest.raises(SystemExit):
            call_command("verify_integrity", stdout=StringIO(), stderr=StringIO())

    def test_detects_counters_behind_the_data(self, world):
        send_message(room=world.room, sender=world.owner, body="hi", client_message_id="c1")
        world.room.last_commit_seq = 0
        world.room.state_seq = 0
        world.room.save(update_fields=["last_commit_seq", "state_seq"])

        with pytest.raises(SystemExit):
            call_command("verify_integrity", stdout=StringIO(), stderr=StringIO())

    def test_repair_fixes_the_counters(self, world):
        send_message(room=world.room, sender=world.owner, body="hi", client_message_id="c1")
        world.room.last_commit_seq = 0
        world.room.save(update_fields=["last_commit_seq"])

        with pytest.raises(SystemExit):
            call_command("verify_integrity", "--repair", stdout=StringIO(), stderr=StringIO())
        world.room.refresh_from_db()
        assert world.room.last_commit_seq == 1


class TestSeedDemo:
    def test_creates_a_usable_demo_workspace(self):
        call_command("seed_demo", stdout=StringIO())
        from workspaces.models import Workspace

        workspace = Workspace.objects.get(slug="acme-ops")
        assert workspace.rooms.count() == 3
        assert Message.objects.filter(room__slug="general").exists()
        owner = get_user_model().objects.get(username="owner")
        assert owner.check_password("password")
        assert not owner.is_superuser

    def test_superuser_flag_is_opt_in(self):
        call_command("seed_demo", "--superuser", stdout=StringIO())
        owner = get_user_model().objects.get(username="owner")
        assert owner.is_staff and owner.is_superuser

    def test_no_superuser_strips_prior_admin_flags(self):
        call_command("seed_demo", "--superuser", stdout=StringIO())
        call_command("seed_demo", "--no-superuser", stdout=StringIO())
        owner = get_user_model().objects.get(username="owner")
        assert not owner.is_staff and not owner.is_superuser

    def test_is_idempotent(self):
        call_command("seed_demo", stdout=StringIO())
        before = Message.objects.count()
        call_command("seed_demo", stdout=StringIO())
        assert Message.objects.count() == before

    def test_re_run_does_not_reset_an_existing_password(self):
        call_command("seed_demo", stdout=StringIO())
        owner = get_user_model().objects.get(username="owner")
        owner.set_password("changed-secret")
        owner.save()
        call_command("seed_demo", stdout=StringIO())
        owner.refresh_from_db()
        assert owner.check_password("changed-secret")
        assert not owner.check_password("password")

    def test_filler_messages_are_added_on_demand(self):
        call_command("seed_demo", "--messages", "5", stdout=StringIO())
        assert Message.objects.filter(body__startswith="Backfill").count() == 5


class TestAttachmentServiceEdgeCases:
    def test_claim_rejects_a_non_numeric_id(self, world):
        from messages.attachments import claim_attachments

        message = send_message(
            room=world.room, sender=world.member, body="hi", client_message_id="c1"
        ).message
        with pytest.raises(ValidationError):
            claim_attachments(message=message, uploader=world.member, attachment_ids=["x"])
