"""Settings guards, context processors, ASGI wiring, and URL surface."""

import importlib
import importlib.util
import os

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory
from django.urls import NoReverseMatch, reverse

from config import settings as settings_module
from config.context_processors import client_settings, navigation
from conftest import TEST_PASSWORD

pytestmark = pytest.mark.django_db

STRONG_KEY = "u" * 20 + "N7q_pLz3" * 6


def reload_settings(env):
    """Execute config/settings.py fresh under a controlled environment.

    A plain ``importlib.reload`` is wrong here twice over: it mutates the live
    settings module the rest of the process is using, and it *keeps* names that
    the new run never assigns (a production-only ``SESSION_COOKIE_SECURE`` would
    survive into a development reload and make the assertion lie).
    """
    previous = dict(os.environ)
    for key in (
        "DEBUG",
        "SECRET_KEY",
        "ALLOWED_HOSTS",
        "CSRF_TRUSTED_ORIGINS",
        "DATABASE_URL",
        "REDIS_URL",
        "SUPPORT_EMAIL",
        "REQUIRE_MFA",
        "REQUIRE_MFA_FOR_STAFF",
        "AWS_STORAGE_BUCKET_NAME",
        "ALLOW_SEED_IN_PRODUCTION",
    ):
        os.environ.pop(key, None)
    os.environ.update({key: str(value) for key, value in env.items()})

    spec = importlib.util.spec_from_file_location(
        "config._settings_probe", settings_module.__file__
    )
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
        return module
    finally:
        os.environ.clear()
        os.environ.update(previous)


BASE_PROD_ENV = {
    "DEBUG": "0",
    "SECRET_KEY": STRONG_KEY,
    "ALLOWED_HOSTS": "chat.example.com",
    "CSRF_TRUSTED_ORIGINS": "https://chat.example.com",
    "SUPPORT_EMAIL": "security@chat.example.com",
    "ALLOW_INMEMORY_CHANNEL_LAYER": "1",
    "DATABASE_URL": "postgres://u:p@db:5432/pulseroom",
    # Keep MFA staff default off in settings probes unless a test asserts it.
    "REQUIRE_MFA_FOR_STAFF": "0",
}


class TestEnvHelpers:
    @pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "on"])
    def test_truthy_values(self, raw, monkeypatch):
        monkeypatch.setenv("PULSE_TEST_FLAG", raw)
        assert settings_module.env_bool("PULSE_TEST_FLAG") is True

    @pytest.mark.parametrize("raw", ["0", "false", "no", "off", "banana"])
    def test_falsy_values(self, raw, monkeypatch):
        monkeypatch.setenv("PULSE_TEST_FLAG", raw)
        assert settings_module.env_bool("PULSE_TEST_FLAG") is False

    def test_default_is_used_when_unset(self, monkeypatch):
        monkeypatch.delenv("PULSE_TEST_FLAG", raising=False)
        assert settings_module.env_bool("PULSE_TEST_FLAG", True) is True

    def test_env_int_parses(self, monkeypatch):
        monkeypatch.setenv("PULSE_TEST_INT", "42")
        assert settings_module.env_int("PULSE_TEST_INT", 1) == 42

    def test_env_int_falls_back_on_blank(self, monkeypatch):
        monkeypatch.setenv("PULSE_TEST_INT", "   ")
        assert settings_module.env_int("PULSE_TEST_INT", 7) == 7

    def test_env_int_rejects_garbage(self, monkeypatch):
        monkeypatch.setenv("PULSE_TEST_INT", "lots")
        with pytest.raises(ImproperlyConfigured):
            settings_module.env_int("PULSE_TEST_INT", 1)

    def test_env_list_splits_and_strips(self, monkeypatch):
        monkeypatch.setenv("PULSE_TEST_LIST", " a , b ,, c ")
        assert settings_module.env_list("PULSE_TEST_LIST") == ["a", "b", "c"]


class TestProductionGuards:
    def test_production_refuses_the_development_key(self):
        with pytest.raises(ImproperlyConfigured, match="SECRET_KEY"):
            reload_settings({**BASE_PROD_ENV, "SECRET_KEY": ""})

    def test_production_refuses_a_weak_key(self):
        with pytest.raises(ImproperlyConfigured, match="50 characters"):
            reload_settings({**BASE_PROD_ENV, "SECRET_KEY": "short"})

    def test_production_refuses_a_low_entropy_key(self):
        with pytest.raises(ImproperlyConfigured, match="entropy"):
            reload_settings({**BASE_PROD_ENV, "SECRET_KEY": "ab" * 40})

    def test_production_requires_allowed_hosts(self):
        with pytest.raises(ImproperlyConfigured, match="ALLOWED_HOSTS"):
            reload_settings({**BASE_PROD_ENV, "ALLOWED_HOSTS": ""})

    def test_production_requires_csrf_trusted_origins(self):
        with pytest.raises(ImproperlyConfigured, match="CSRF_TRUSTED_ORIGINS"):
            reload_settings({**BASE_PROD_ENV, "CSRF_TRUSTED_ORIGINS": ""})

    def test_production_rejects_csrf_origins_without_a_scheme(self):
        with pytest.raises(ImproperlyConfigured, match="scheme"):
            reload_settings({**BASE_PROD_ENV, "CSRF_TRUSTED_ORIGINS": "chat.example.com"})

    def test_production_requires_a_real_support_email(self):
        with pytest.raises(ImproperlyConfigured, match="SUPPORT_EMAIL"):
            reload_settings({**BASE_PROD_ENV, "SUPPORT_EMAIL": "support@example.com"})

    def test_production_enables_staff_mfa_by_default(self):
        env = dict(BASE_PROD_ENV)
        env.pop("REQUIRE_MFA_FOR_STAFF")
        module = reload_settings(env)
        assert module.REQUIRE_MFA_FOR_STAFF is True

    def test_s3_bucket_switches_default_storage(self):
        module = reload_settings(
            {**BASE_PROD_ENV, "AWS_STORAGE_BUCKET_NAME": "pulseroom-media"}
        )
        assert "S3" in module.STORAGES["default"]["BACKEND"]

    def test_production_refuses_the_in_memory_channel_layer(self):
        env = dict(BASE_PROD_ENV)
        env.pop("ALLOW_INMEMORY_CHANNEL_LAYER")
        with pytest.raises(ImproperlyConfigured, match="REDIS_URL"):
            reload_settings({**env, "ALLOW_INMEMORY_CHANNEL_LAYER": "0"})

    def test_production_requires_database_url(self):
        env = dict(BASE_PROD_ENV)
        env.pop("DATABASE_URL")
        with pytest.raises(ImproperlyConfigured, match="DATABASE_URL"):
            reload_settings(env)

    def test_production_enables_transport_security(self):
        module = reload_settings(BASE_PROD_ENV)
        assert module.SESSION_COOKIE_SECURE
        assert module.CSRF_COOKIE_SECURE
        assert module.SECURE_HSTS_SECONDS > 0
        assert module.SECURE_HSTS_INCLUDE_SUBDOMAINS
        # Proxy trust is opt-in; direct-to-origin must not honour client XFF.
        assert not hasattr(module, "SECURE_PROXY_SSL_HEADER")
        assert module.TRUST_FORWARDED_FOR is False

    def test_plain_http_compose_disables_secure_cookies(self):
        # Mirrors docker-compose: SSL redirect off so localhost HTTP can session.
        module = reload_settings({**BASE_PROD_ENV, "SECURE_SSL_REDIRECT": "0"})
        assert module.SECURE_SSL_REDIRECT is False
        assert module.SESSION_COOKIE_SECURE is False
        assert module.CSRF_COOKIE_SECURE is False

    def test_proxy_headers_require_explicit_opt_in(self):
        module = reload_settings({**BASE_PROD_ENV, "BEHIND_TLS_PROXY": "1"})
        assert module.SECURE_PROXY_SSL_HEADER == ("HTTP_X_FORWARDED_PROTO", "https")
        assert module.TRUST_FORWARDED_FOR is True

    def test_production_uses_the_manifest_static_backend(self):
        module = reload_settings(BASE_PROD_ENV)
        assert "Manifest" in module.STORAGES["staticfiles"]["BACKEND"]

    def test_redis_url_selects_redis_backends(self):
        module = reload_settings(
            {**BASE_PROD_ENV, "REDIS_URL": "redis://localhost:6379/0"}
        )
        assert "channels_redis" in module.CHANNEL_LAYERS["default"]["BACKEND"]
        assert "RedisCache" in module.CACHES["default"]["BACKEND"]

    def test_database_url_is_parsed(self):
        module = reload_settings(
            {**BASE_PROD_ENV, "DATABASE_URL": "postgres://u:p@db:5432/pulseroom"}
        )
        assert module.DATABASES["default"]["ENGINE"].endswith("postgresql")

    def test_development_defaults_are_permissive(self):
        module = reload_settings({"DEBUG": "1", "SECRET_KEY": ""})
        assert module.DEBUG
        assert not getattr(module, "SESSION_COOKIE_SECURE", False)
        assert module.REQUIRE_MFA_FOR_STAFF is False

    def test_debug_defaults_to_off_when_unset(self):
        with pytest.raises(ImproperlyConfigured):
            reload_settings(
                {
                    "SECRET_KEY": STRONG_KEY,
                    "ALLOWED_HOSTS": "chat.example.com",
                    "CSRF_TRUSTED_ORIGINS": "https://chat.example.com",
                    "SUPPORT_EMAIL": "ops@chat.example.com",
                    "ALLOW_INMEMORY_CHANNEL_LAYER": "1",
                }
            )

    def test_hardening_is_always_on(self):
        module = reload_settings({"DEBUG": "1", "SECRET_KEY": ""})
        assert module.SESSION_COOKIE_HTTPONLY
        assert module.SECURE_CONTENT_TYPE_NOSNIFF
        assert module.X_FRAME_OPTIONS == "DENY"
        assert module.SECURE_REFERRER_POLICY == "same-origin"


class TestContextProcessors:
    def test_client_settings_exposes_server_limits(self, settings):
        settings.MESSAGE_MAX_BODY_CHARS = 123
        context = client_settings(RequestFactory().get("/"))
        assert context["MESSAGE_MAX_BODY_CHARS"] == 123
        assert "ATTACHMENT_MAX_BYTES" in context

    def test_navigation_is_empty_for_anonymous_requests(self):
        from django.contrib.auth.models import AnonymousUser

        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        assert navigation(request) == {}

    def test_navigation_is_empty_without_a_user_attribute(self):
        assert navigation(RequestFactory().get("/")) == {}

    def test_navigation_reports_admin_status(self, world):
        request = RequestFactory().get("/")
        request.user = world.owner
        context = navigation(request)
        assert context["workspace"] == world.workspace
        assert context["is_workspace_admin"] is True

        request.user = world.member
        assert navigation(request)["is_workspace_admin"] is False

    def test_navigation_handles_a_user_without_a_workspace(self, world):
        request = RequestFactory().get("/")
        request.user = world.outsider
        context = navigation(request)
        assert context["workspace"] is None
        assert context["is_workspace_admin"] is False


class TestUrls:
    def test_every_named_route_reverses(self, world):
        assert reverse("home") == "/"
        assert reverse("login") == "/accounts/login/"
        assert reverse("room_detail", args=[1]) == "/rooms/1/"
        assert reverse("search") == "/search/"
        assert reverse("inbox") == "/inbox/"
        assert reverse("api_rooms") == "/api/v1/rooms/"
        assert reverse("workspace_admin", args=["acme"]) == "/workspace/acme/"

    def test_the_debug_auth_backdoor_is_gone(self):
        with pytest.raises(NoReverseMatch):
            reverse("password_reset")

    def test_unauthenticated_users_are_sent_to_login(self, client):
        response = client.get("/")
        assert response.status_code == 302
        assert "/accounts/login/" in response["Location"]

    def test_login_page_renders(self, client):
        assert client.get("/accounts/login/").status_code == 200

    def test_password_change_is_available_to_members(self, client, world):
        client.login(username=world.owner.username, password=TEST_PASSWORD)
        assert client.get(reverse("password_change")).status_code == 200

    def test_admin_is_mounted(self, client):
        assert client.get("/admin/", follow=False).status_code in (302, 200)


class TestAsgiApplication:
    def test_protocol_router_handles_http_and_websocket(self):
        from config.asgi import application

        assert set(application.application_mapping) == {"http", "websocket"}

    def test_websocket_stack_validates_origin(self):
        from channels.security.websocket import OriginValidator

        from config.asgi import application

        assert isinstance(application.application_mapping["websocket"], OriginValidator)

    def test_wsgi_application_is_importable(self):
        from config.wsgi import application

        assert application is not None


class TestAdminRegistration:
    def test_core_models_are_registered(self):
        from django.contrib import admin

        from messages.models import DeliveryCursor, Message
        from operations.models import ApiToken, AuditEvent
        from rooms.models import Room
        from workspaces.models import Workspace

        for model in (Message, DeliveryCursor, Room, Workspace, AuditEvent, ApiToken):
            assert model in admin.site._registry

    def test_the_audit_trail_is_append_only_in_admin(self):
        from django.contrib import admin

        from operations.models import AuditEvent

        model_admin = admin.site._registry[AuditEvent]
        request = RequestFactory().get("/")
        assert not model_admin.has_add_permission(request)
        assert not model_admin.has_change_permission(request)
        assert not model_admin.has_delete_permission(request)

    def test_tokens_cannot_be_created_by_hand(self):
        from django.contrib import admin

        from operations.models import ApiToken

        model_admin = admin.site._registry[ApiToken]
        assert not model_admin.has_add_permission(RequestFactory().get("/"))

    def test_messages_cannot_be_created_by_hand(self):
        from django.contrib import admin

        from messages.models import Message

        model_admin = admin.site._registry[Message]
        assert not model_admin.has_add_permission(RequestFactory().get("/"))
