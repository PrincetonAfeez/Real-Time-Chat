"""Governance surfaces: throttling, feature flags, legal pages, DSAR tooling."""

import json
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import RequestFactory
from django.urls import reverse

from conftest import TEST_PASSWORD, make_user
from messages.attachments import create_attachment
from messages.models import Attachment, Message, MessageReaction, Notification
from messages.services import send_message, toggle_reaction
from operations import flags, throttling
from operations.models import ApiToken
from operations.tests import png

pytestmark = pytest.mark.django_db


# --- throttling -------------------------------------------------------------------


class TestThrottleHelper:
    def test_allows_up_to_the_limit_then_blocks(self):
        for _ in range(3):
            allowed, retry_after = throttling.hit("t", "id", limit=3, window_seconds=60)
            assert allowed
            assert retry_after == 0

        allowed, retry_after = throttling.hit("t", "id", limit=3, window_seconds=60)
        assert not allowed
        assert retry_after > 0

    def test_identifiers_are_isolated(self):
        throttling.hit("t", "a", limit=1, window_seconds=60)
        allowed, _ = throttling.hit("t", "b", limit=1, window_seconds=60)
        assert allowed

    def test_scopes_are_isolated(self):
        throttling.hit("scope-a", "id", limit=1, window_seconds=60)
        allowed, _ = throttling.hit("scope-b", "id", limit=1, window_seconds=60)
        assert allowed

    def test_reset_clears_the_counter(self):
        throttling.hit("t", "id", limit=1, window_seconds=60)
        assert not throttling.hit("t", "id", limit=1, window_seconds=60)[0]
        throttling.reset("t", "id", window_seconds=60)
        assert throttling.hit("t", "id", limit=1, window_seconds=60)[0]

    def test_the_cache_never_holds_the_raw_identifier(self):
        throttling.hit("t", "alice@example.com", limit=5, window_seconds=60)
        key = throttling._key("t", "alice@example.com", 0)
        assert "alice" not in key

    def test_client_ip_uses_remote_addr_by_default(self, settings):
        settings.TRUST_FORWARDED_FOR = False
        request = RequestFactory().get(
            "/", REMOTE_ADDR="10.0.0.5", HTTP_X_FORWARDED_FOR="1.2.3.4"
        )
        assert throttling.client_ip(request) == "10.0.0.5"

    def test_client_ip_honours_the_proxy_when_trusted(self, settings):
        settings.TRUST_FORWARDED_FOR = True
        request = RequestFactory().get(
            "/", REMOTE_ADDR="10.0.0.5", HTTP_X_FORWARDED_FOR="1.2.3.4, 10.0.0.1"
        )
        assert throttling.client_ip(request) == "1.2.3.4"

    def test_client_ip_falls_back_when_unknown(self, settings):
        settings.TRUST_FORWARDED_FOR = False
        request = RequestFactory().get("/")
        request.META.pop("REMOTE_ADDR", None)
        assert throttling.client_ip(request) == "unknown"

    def test_hit_recovers_when_incr_loses_the_key(self, monkeypatch):
        monkeypatch.setattr(throttling.cache, "add", lambda *a, **k: False)

        def boom(*a, **k):
            raise ValueError("Key does not exist")

        monkeypatch.setattr(throttling.cache, "incr", boom)
        sets = []
        monkeypatch.setattr(
            throttling.cache, "set", lambda key, val, timeout=None: sets.append(val)
        )

        allowed, retry_after = throttling.hit("t", "id", limit=5, window_seconds=60)
        assert allowed
        assert retry_after == 0
        assert sets == [1]


class TestLoginThrottling:
    def test_a_correct_password_still_works(self, client, world):
        response = client.post(
            reverse("login"), {"username": "owner", "password": TEST_PASSWORD}
        )
        assert response.status_code == 302

    def test_repeated_failures_are_throttled(self, client, world, settings):
        settings.LOGIN_RATE_LIMIT_PER_USER = 3
        settings.LOGIN_RATE_LIMIT_PER_IP = 100

        for _ in range(3):
            assert (
                client.post(reverse("login"), {"username": "owner", "password": "wrong"}).status_code
                == 200
            )

        response = client.post(reverse("login"), {"username": "owner", "password": "wrong"})
        assert response.status_code == 429
        assert int(response["Retry-After"]) > 0
        assert b"Too many sign-in attempts" in response.content

    def test_the_throttle_is_per_username(self, client, world, settings):
        settings.LOGIN_RATE_LIMIT_PER_USER = 1
        settings.LOGIN_RATE_LIMIT_PER_IP = 100

        client.post(reverse("login"), {"username": "owner", "password": "wrong"})
        assert (
            client.post(reverse("login"), {"username": "owner", "password": "wrong"}).status_code
            == 429
        )
        assert (
            client.post(reverse("login"), {"username": "member", "password": "wrong"}).status_code
            == 200
        )

    def test_a_source_spraying_many_accounts_is_throttled(self, client, world, settings):
        settings.LOGIN_RATE_LIMIT_PER_USER = 100
        settings.LOGIN_RATE_LIMIT_PER_IP = 2

        for name in ("a", "b"):
            client.post(reverse("login"), {"username": name, "password": "wrong"})
        assert (
            client.post(reverse("login"), {"username": "c", "password": "wrong"}).status_code
            == 429
        )

    def test_a_successful_login_clears_the_counter(self, client, world, settings):
        settings.LOGIN_RATE_LIMIT_PER_USER = 3
        settings.LOGIN_RATE_LIMIT_PER_IP = 100

        client.post(reverse("login"), {"username": "owner", "password": "wrong"})
        client.post(reverse("login"), {"username": "owner", "password": TEST_PASSWORD})
        client.logout()

        for _ in range(3):
            assert (
                client.post(
                    reverse("login"), {"username": "owner", "password": "wrong"}
                ).status_code
                == 200
            )

    def test_a_blank_username_does_not_throttle_everyone(self, client, world, settings):
        settings.LOGIN_RATE_LIMIT_PER_USER = 1
        settings.LOGIN_RATE_LIMIT_PER_IP = 100
        client.post(reverse("login"), {"username": "", "password": "wrong"})
        assert (
            client.post(reverse("login"), {"username": "owner", "password": "wrong"}).status_code
            == 200
        )

    def test_get_is_not_throttled(self, client, settings):
        settings.LOGIN_RATE_LIMIT_PER_IP = 1
        for _ in range(5):
            assert client.get(reverse("login")).status_code == 200


# --- feature flags ------------------------------------------------------------------


class TestFeatureFlags:
    def test_enabled_reads_settings(self, settings):
        settings.FEATURE_FLAGS = {"demo": True, "off": False}
        assert flags.enabled("demo")
        assert not flags.enabled("off")
        assert not flags.enabled("unknown")

    def test_require_raises_when_off(self, settings):
        from django.core.exceptions import PermissionDenied

        settings.FEATURE_FLAGS = {"demo": False}
        with pytest.raises(PermissionDenied):
            flags.require("demo")

    def test_all_flags_is_a_copy(self, settings):
        settings.FEATURE_FLAGS = {"demo": True}
        snapshot = flags.all_flags()
        snapshot["demo"] = False
        assert settings.FEATURE_FLAGS["demo"] is True

    def test_disabling_attachments_closes_the_upload_endpoint(self, client, world, settings):
        settings.FEATURE_FLAGS = {**settings.FEATURE_FLAGS, "attachments": False}
        client.login(username="member", password=TEST_PASSWORD)
        response = client.post(
            reverse("attachment_upload", args=[world.room.id]), {"file": png()}
        )
        assert response.status_code == 403

    def test_disabling_search_closes_the_search_page(self, client, world, settings):
        settings.FEATURE_FLAGS = {**settings.FEATURE_FLAGS, "search": False}
        client.login(username="member", password=TEST_PASSWORD)
        assert client.get(reverse("search"), {"q": "hello"}).status_code == 403

    def test_disabling_threads_rejects_replies_but_not_messages(self, world, settings):
        from django.core.exceptions import ValidationError

        root = send_message(
            room=world.room, sender=world.owner, body="root", client_message_id="r"
        ).message
        settings.FEATURE_FLAGS = {**settings.FEATURE_FLAGS, "threads": False}

        with pytest.raises(ValidationError):
            send_message(
                room=world.room,
                sender=world.member,
                body="reply",
                client_message_id="a",
                parent_id=root.id,
            )
        assert send_message(
            room=world.room, sender=world.member, body="plain", client_message_id="b"
        ).created

    def test_disabling_the_api_returns_503(self, client, world, settings):
        _token, raw = ApiToken.issue(
            workspace=world.workspace, owner=world.owner, name="bot"
        )
        settings.FEATURE_FLAGS = {**settings.FEATURE_FLAGS, "public_api": False}
        response = client.get("/api/v1/rooms/", HTTP_AUTHORIZATION=f"Bearer {raw}")
        assert response.status_code == 503

    def test_disabling_invitations_blocks_issuance(self, world, settings):
        from django.core.exceptions import PermissionDenied

        from workspaces import services

        settings.FEATURE_FLAGS = {**settings.FEATURE_FLAGS, "invitations": False}
        with pytest.raises(PermissionDenied):
            services.create_invitation(
                actor=world.owner, workspace=world.workspace, email="x@example.com"
            )


# --- api contract ---------------------------------------------------------------------


class TestApiContractHeaders:
    def test_responses_advertise_the_version_and_limit(self, client, world):
        _token, raw = ApiToken.issue(
            workspace=world.workspace, owner=world.owner, name="bot"
        )
        response = client.get("/api/v1/rooms/", HTTP_AUTHORIZATION=f"Bearer {raw}")
        assert response["X-PulseRoom-API-Version"]
        assert response["X-RateLimit-Limit"]

    def test_a_429_tells_the_caller_when_to_retry(self, client, world, settings):
        settings.API_RATE_LIMIT_PER_MINUTE = 1
        from django.core.cache import cache

        cache.clear()
        _token, raw = ApiToken.issue(
            workspace=world.workspace, owner=world.owner, name="bot"
        )
        client.get("/api/v1/rooms/", HTTP_AUTHORIZATION=f"Bearer {raw}")
        response = client.get("/api/v1/rooms/", HTTP_AUTHORIZATION=f"Bearer {raw}")
        assert response.status_code == 429
        assert int(response["Retry-After"]) >= 1
        cache.clear()


# --- legal pages -------------------------------------------------------------------------


class TestLegalPages:
    def test_terms_render_without_a_session(self, client):
        response = client.get(reverse("terms"))
        assert response.status_code == 200
        assert b"Terms of Service" in response.content

    def test_privacy_renders_without_a_session(self, client):
        response = client.get(reverse("privacy"))
        assert response.status_code == 200
        assert b"Privacy Policy" in response.content

    def test_the_login_page_links_to_both(self, client):
        content = client.get(reverse("login")).content
        assert reverse("terms").encode() in content
        assert reverse("privacy").encode() in content


# --- data subject requests -----------------------------------------------------------------


class TestExportUserData:
    def test_exports_everything_about_one_person(self, world, tmp_path):
        message = send_message(
            room=world.room, sender=world.member, body="mine", client_message_id="c1"
        ).message
        toggle_reaction(actor=world.member, message=message, emoji="👍")
        create_attachment(uploader=world.member, room=world.room, upload=png())

        path = tmp_path / "dsar.json"
        call_command("export_user_data", "member", "--output", str(path), stdout=StringIO())
        payload = json.loads(path.read_text(encoding="utf-8"))

        assert payload["account"]["username"] == "member"
        assert payload["messages"][0]["body"] == "mine"
        assert payload["reactions"][0]["emoji"] == "👍"
        assert payload["attachments"][0]["name"] == "shot.png"
        assert payload["workspaces"][0]["role"] == "member"

    def test_writes_to_stdout_by_default(self, world, capsys):
        call_command("export_user_data", "member")
        assert '"username": "member"' in capsys.readouterr().out

    def test_unknown_user_is_an_error(self):
        with pytest.raises(CommandError):
            call_command("export_user_data", "nobody")

    def test_redacted_bodies_stay_redacted_in_the_export(self, world, tmp_path):
        from messages.services import delete_message

        message = send_message(
            room=world.room, sender=world.member, body="regret", client_message_id="c1"
        ).message
        delete_message(actor=world.member, message=message)

        path = tmp_path / "dsar.json"
        call_command("export_user_data", "member", "--output", str(path), stdout=StringIO())
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["messages"][0]["body"] == ""


class TestEraseUser:
    def test_requires_explicit_confirmation(self, world):
        with pytest.raises(CommandError):
            call_command("erase_user", "member")

    def test_unknown_user_is_an_error(self):
        with pytest.raises(CommandError):
            call_command("erase_user", "nobody", "--yes")

    def test_anonymises_the_account_without_breaking_the_room(self, world):
        message = send_message(
            room=world.room, sender=world.member, body="still here", client_message_id="c1"
        ).message
        toggle_reaction(actor=world.member, message=message, emoji="👍")
        create_attachment(uploader=world.member, room=world.room, upload=png())
        send_message(
            room=world.room, sender=world.owner, body="@member ping", client_message_id="c2"
        )

        call_command("erase_user", "member", "--yes", stdout=StringIO())

        User = get_user_model()
        erased = User.objects.get(pk=world.member.pk)
        assert erased.username.startswith("deleted-user-")
        assert erased.email == ""
        assert not erased.is_active
        assert not erased.has_usable_password()

        assert not MessageReaction.objects.filter(user=erased).exists()
        assert not Attachment.objects.filter(uploaded_by=erased).exists()
        assert not Notification.objects.filter(user=erased).exists()

        # The room's own record survives intact.
        message.refresh_from_db()
        assert message.body == "still here"
        assert message.commit_seq == 1
        assert Message.objects.filter(room=world.room).count() == 2

    def test_purge_messages_redacts_content_but_keeps_the_sequence(self, world):
        message = send_message(
            room=world.room, sender=world.member, body="sensitive", client_message_id="c1"
        ).message
        call_command("erase_user", "member", "--yes", "--purge-messages", stdout=StringIO())

        message.refresh_from_db()
        assert message.body == ""
        assert message.status == Message.Status.DELETED
        assert message.commit_seq == 1

    def test_notifications_raised_by_the_erased_user_lose_the_actor(self, world):
        send_message(
            room=world.room, sender=world.member, body="@owner ping", client_message_id="c1"
        )
        assert Notification.objects.filter(actor=world.member).exists()

        call_command("erase_user", "member", "--yes", stdout=StringIO())
        assert not Notification.objects.filter(actor=world.member).exists()
        assert Notification.objects.filter(user=world.owner, actor__isnull=True).exists()

    def test_writes_an_audit_event(self, world):
        call_command("erase_user", "member", "--yes", stdout=StringIO())
        from operations.models import AuditEvent

        event = AuditEvent.objects.filter(metadata__operation="erase_user").first()
        assert event is not None

    def test_erasing_a_user_with_nothing_to_erase(self, world):
        make_user("ghost")
        call_command("erase_user", "ghost", "--yes", stdout=StringIO())
        User = get_user_model()
        assert not User.objects.get(username__startswith="deleted-user-").is_active

    def test_sole_owner_requires_a_successor(self, world):
        with pytest.raises(CommandError, match="sole owner"):
            call_command("erase_user", "owner", "--yes", stdout=StringIO())

    def test_sole_owner_transfers_to_successor(self, world):
        call_command(
            "erase_user",
            "owner",
            "--yes",
            "--successor",
            "wsadmin",
            stdout=StringIO(),
        )
        from workspaces.models import WorkspaceMembership

        assert WorkspaceMembership.objects.filter(
            workspace=world.workspace,
            user=world.admin,
            role=WorkspaceMembership.Role.OWNER,
            status=WorkspaceMembership.Status.ACTIVE,
        ).exists()
        User = get_user_model()
        assert not User.objects.get(pk=world.owner.pk).is_active
