"""Mandatory MFA enrollment policy and middleware."""

import pytest
from django.urls import reverse

from conftest import TEST_PASSWORD, make_user
from operations.mfa_policy import mfa_enrollment_blocking, mfa_required_for
from operations.models import MfaDevice

pytestmark = pytest.mark.django_db


class TestMfaPolicy:
    def test_require_mfa_covers_every_user(self, settings, world):
        settings.REQUIRE_MFA = True
        settings.REQUIRE_MFA_FOR_STAFF = False
        assert mfa_required_for(world.member)
        assert mfa_enrollment_blocking(world.member)

    def test_staff_requirement_skips_ordinary_members(self, settings, world):
        settings.REQUIRE_MFA = False
        settings.REQUIRE_MFA_FOR_STAFF = True
        world.owner.is_staff = True
        world.owner.save(update_fields=["is_staff"])
        assert mfa_required_for(world.owner)
        assert not mfa_required_for(world.member)

    def test_confirmed_device_clears_the_block(self, settings, world):
        from django.utils import timezone

        settings.REQUIRE_MFA = True
        MfaDevice.objects.create(
            user=world.member,
            secret="ABCDEFGHIJKLMNOP",
            confirmed_at=timezone.now(),
        )
        assert not mfa_enrollment_blocking(world.member)


class TestRequireMfaMiddleware:
    def test_redirects_authenticated_users_without_mfa(self, client, settings, world):
        settings.REQUIRE_MFA = True
        client.login(username=world.member.username, password=TEST_PASSWORD)
        response = client.get("/")
        assert response.status_code == 302
        assert response["Location"] == reverse("mfa_setup")

    def test_allows_mfa_setup_routes(self, client, settings, world):
        settings.REQUIRE_MFA = True
        client.login(username=world.member.username, password=TEST_PASSWORD)
        assert client.get(reverse("mfa_setup")).status_code == 200

    def test_login_sends_required_users_to_setup(self, client, settings):
        settings.REQUIRE_MFA = True
        user = make_user("needs-mfa")
        response = client.post(
            reverse("login"),
            {"username": user.username, "password": TEST_PASSWORD},
        )
        assert response.status_code == 302
        assert response["Location"] == reverse("mfa_setup")

    def test_cannot_disable_when_required(self, client, settings, world):
        from operations import mfa
        import time

        settings.REQUIRE_MFA = True
        client.login(username=world.member.username, password=TEST_PASSWORD)
        client.post(reverse("mfa_setup"), {"action": "start"})
        device = MfaDevice.objects.get(user=world.member)
        code = mfa._hotp(device.secret, int(time.time() // 30))
        client.post(reverse("mfa_confirm"), {"token": code})
        response = client.post(
            reverse("mfa_disable"),
            {"token": mfa._hotp(device.secret, int(time.time() // 30))},
        )
        assert response.status_code == 403
        assert MfaDevice.objects.filter(user=world.member, confirmed_at__isnull=False).exists()
