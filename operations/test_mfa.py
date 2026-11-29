"""TOTP second factor: the primitive, enrollment, and the login challenge."""

import time

import pytest
from django.urls import reverse

from conftest import TEST_PASSWORD, make_user
from operations import mfa
from operations.auth_views import PENDING_KEY
from operations.models import MfaDevice, MfaRecoveryCode

pytestmark = pytest.mark.django_db


# --- the primitive ------------------------------------------------------------


class TestTotpPrimitive:
    def test_a_generated_secret_verifies_its_own_current_code(self):
        secret = mfa.generate_secret()
        counter = int(time.time() // mfa.TOTP_STEP_SECONDS)
        code = mfa._hotp(secret, counter)
        assert mfa.verify(secret, code)

    def test_rejects_a_wrong_code(self):
        secret = mfa.generate_secret()
        assert not mfa.verify(secret, "000000")

    def test_accepts_one_step_of_drift(self):
        secret = mfa.generate_secret()
        now = 1_700_000_000
        previous = mfa._hotp(secret, int(now // 30) - 1)
        following = mfa._hotp(secret, int(now // 30) + 1)
        assert mfa.verify(secret, previous, at=now)
        assert mfa.verify(secret, following, at=now)

    def test_rejects_two_steps_of_drift(self):
        secret = mfa.generate_secret()
        now = 1_700_000_000
        stale = mfa._hotp(secret, int(now // 30) - 2)
        assert not mfa.verify(secret, stale, at=now)

    def test_rejects_malformed_input(self):
        secret = mfa.generate_secret()
        for bad in ("", "abc", "12345", "1234567", None, "12 34 56"):
            assert not mfa.verify(secret, bad)

    def test_tolerates_spaces_in_a_pasted_code(self):
        secret = mfa.generate_secret()
        counter = int(time.time() // 30)
        code = mfa._hotp(secret, counter)
        spaced = f"{code[:3]} {code[3:]}"
        assert mfa.verify(secret, spaced)

    def test_provisioning_uri_is_well_formed(self):
        uri = mfa.provisioning_uri("ABC234", "alice", issuer="PulseRoom")
        assert uri.startswith("otpauth://totp/")
        assert "secret=ABC234" in uri
        assert "issuer=PulseRoom" in uri

    def test_recovery_codes_are_distinct_and_hash_stably(self):
        codes = mfa.generate_recovery_codes(5)
        assert len(set(codes)) == 5
        assert mfa.hash_recovery_code("AB-CD-EF") == mfa.hash_recovery_code("abcdef")
        assert mfa.hash_recovery_code("ab-cd-ef") != mfa.hash_recovery_code("ab-cd-e0")


# --- model --------------------------------------------------------------------


class TestMfaDeviceModel:
    def _confirmed(self, user):
        from django.utils import timezone

        device = MfaDevice.objects.create(user=user, secret=mfa.generate_secret())
        device.confirmed_at = timezone.now()
        device.save(update_fields=["confirmed_at"])
        return device

    def test_recovery_codes_are_single_use(self, world):
        device = self._confirmed(world.owner)
        codes = device.issue_recovery_codes()
        assert MfaRecoveryCode.objects.filter(device=device).count() == len(codes)

        assert device.consume_recovery_code(codes[0])
        assert not device.consume_recovery_code(codes[0])  # already spent
        assert device.unused_recovery_code_count == len(codes) - 1

    def test_regenerating_replaces_the_old_codes(self, world):
        device = self._confirmed(world.owner)
        first = device.issue_recovery_codes()
        device.issue_recovery_codes()
        assert not device.consume_recovery_code(first[0])

    def test_current_code_verifies(self, world):
        device = self._confirmed(world.owner)
        code = mfa._hotp(device.secret, int(time.time() // 30))
        assert device.verify(code)

    def test_a_used_totp_code_cannot_be_replayed(self, world):
        device = self._confirmed(world.owner)
        code = mfa._hotp(device.secret, int(time.time() // 30))
        assert device.verify(code)
        device.refresh_from_db()
        assert not device.verify(code)


# --- enrollment ---------------------------------------------------------------


class TestEnrollment:
    def _login(self, client, user):
        client.login(username=user.username, password=TEST_PASSWORD)

    def _current_code(self, secret):
        return mfa._hotp(secret, int(time.time() // 30))

    def test_setup_page_offers_to_start(self, client, world):
        self._login(client, world.owner)
        response = client.get(reverse("mfa_setup"))
        assert response.status_code == 200
        assert b"Set up two-factor" in response.content

    def test_starting_creates_an_unconfirmed_device_and_shows_the_secret(self, client, world):
        self._login(client, world.owner)
        response = client.post(reverse("mfa_setup"), {"action": "start"})
        assert response.status_code == 200
        device = MfaDevice.objects.get(user=world.owner)
        assert not device.is_confirmed
        assert device.secret.encode() in response.content

    def test_confirming_with_a_valid_code_enables_mfa_and_shows_recovery(self, client, world):
        self._login(client, world.owner)
        client.post(reverse("mfa_setup"), {"action": "start"})
        device = MfaDevice.objects.get(user=world.owner)

        response = client.post(reverse("mfa_confirm"), {"token": self._current_code(device.secret)})
        assert response.status_code == 200
        device.refresh_from_db()
        assert device.is_confirmed
        assert device.recovery_codes.count() == mfa.RECOVERY_CODE_COUNT
        assert b"recovery" in response.content.lower()

    def test_confirming_with_a_bad_code_does_not_enable(self, client, world):
        self._login(client, world.owner)
        client.post(reverse("mfa_setup"), {"action": "start"})
        response = client.post(reverse("mfa_confirm"), {"token": "000000"})
        assert response.status_code == 400
        assert not MfaDevice.objects.get(user=world.owner).is_confirmed

    def test_disabling_requires_a_current_code(self, client, world):
        self._login(client, world.owner)
        client.post(reverse("mfa_setup"), {"action": "start"})
        device = MfaDevice.objects.get(user=world.owner)
        client.post(reverse("mfa_confirm"), {"token": self._current_code(device.secret)})

        # A hijacked session with no code cannot switch the control off.
        assert client.post(reverse("mfa_disable"), {"token": "000000"}).status_code == 400
        assert MfaDevice.objects.filter(user=world.owner).exists()

        client.post(reverse("mfa_disable"), {"token": self._current_code(device.secret)})
        assert not MfaDevice.objects.filter(user=world.owner).exists()

    def test_setup_requires_login(self, client):
        response = client.get(reverse("mfa_setup"))
        assert response.status_code == 302
        assert "/accounts/login/" in response["Location"]


# --- login challenge ----------------------------------------------------------


class TestLoginChallenge:
    def _enroll(self, client, user):
        client.login(username=user.username, password=TEST_PASSWORD)
        client.post(reverse("mfa_setup"), {"action": "start"})
        device = MfaDevice.objects.get(user=user)
        code = mfa._hotp(device.secret, int(time.time() // 30))
        client.post(reverse("mfa_confirm"), {"token": code})
        client.logout()
        return device

    def _current_code(self, secret):
        return mfa._hotp(secret, int(time.time() // 30))

    def test_a_user_without_mfa_logs_in_directly(self, client, world):
        response = client.post(
            reverse("login"), {"username": "owner", "password": TEST_PASSWORD}
        )
        assert response.status_code == 302
        assert PENDING_KEY not in client.session

    def test_correct_password_stops_at_the_challenge(self, client, world):
        self._enroll(client, world.owner)
        response = client.post(
            reverse("login"), {"username": "owner", "password": TEST_PASSWORD}
        )
        assert response.status_code == 302
        assert response["Location"] == reverse("mfa_challenge")
        # Not yet authenticated.
        assert "_auth_user_id" not in client.session
        assert PENDING_KEY in client.session

    def test_a_valid_code_completes_the_login(self, client, world):
        device = self._enroll(client, world.owner)
        client.post(reverse("login"), {"username": "owner", "password": TEST_PASSWORD})
        response = client.post(
            reverse("mfa_challenge"), {"token": self._current_code(device.secret)}
        )
        assert response.status_code == 302
        assert client.session.get("_auth_user_id") == str(world.owner.pk)
        assert PENDING_KEY not in client.session

    def test_a_wrong_code_does_not_authenticate(self, client, world):
        self._enroll(client, world.owner)
        client.post(reverse("login"), {"username": "owner", "password": TEST_PASSWORD})
        response = client.post(reverse("mfa_challenge"), {"token": "000000"})
        assert response.status_code == 401
        assert "_auth_user_id" not in client.session

    def test_a_recovery_code_completes_the_login_once(self, client, world):
        device = self._enroll(client, world.owner)
        codes = device.issue_recovery_codes()

        client.post(reverse("login"), {"username": "owner", "password": TEST_PASSWORD})
        response = client.post(
            reverse("mfa_challenge"), {"token": codes[0], "mode": "recovery"}
        )
        assert response.status_code == 302
        assert client.session.get("_auth_user_id") == str(world.owner.pk)

        # The same recovery code cannot be reused.
        client.logout()
        client.post(reverse("login"), {"username": "owner", "password": TEST_PASSWORD})
        reused = client.post(
            reverse("mfa_challenge"), {"token": codes[0], "mode": "recovery"}
        )
        assert reused.status_code == 401

    def test_the_challenge_without_a_pending_login_redirects(self, client, world):
        assert client.get(reverse("mfa_challenge")).status_code == 302

    def test_the_pending_window_expires(self, client, world, settings):
        settings.MFA_CHALLENGE_TTL_SECONDS = 0
        device = self._enroll(client, world.owner)
        client.post(reverse("login"), {"username": "owner", "password": TEST_PASSWORD})
        # The window has already lapsed (TTL 0).
        response = client.post(
            reverse("mfa_challenge"), {"token": self._current_code(device.secret)}
        )
        assert response.status_code == 302
        assert response["Location"] == reverse("login")
        assert "_auth_user_id" not in client.session

    def test_the_challenge_is_throttled(self, client, world, settings):
        settings.MFA_RATE_LIMIT_ATTEMPTS = 3
        self._enroll(client, world.owner)
        client.post(reverse("login"), {"username": "owner", "password": TEST_PASSWORD})
        for _ in range(3):
            assert client.post(reverse("mfa_challenge"), {"token": "000000"}).status_code == 401
        throttled = client.post(reverse("mfa_challenge"), {"token": "000000"})
        assert throttled.status_code == 429
        assert int(throttled["Retry-After"]) > 0

    def test_a_removed_device_falls_back_to_no_mfa(self, client, world):
        self._enroll(client, world.owner)
        client.post(reverse("login"), {"username": "owner", "password": TEST_PASSWORD})
        MfaDevice.objects.filter(user=world.owner).delete()
        response = client.post(
            reverse("mfa_challenge"), {"token": "000000"}
        )
        assert response.status_code == 302
        assert response["Location"] == reverse("login")


class TestOtherUsersUnaffected:
    def test_a_second_user_without_mfa_is_not_challenged(self, client, world):
        # owner enrolls; member must still log in normally.
        client.login(username="owner", password=TEST_PASSWORD)
        client.post(reverse("mfa_setup"), {"action": "start"})
        device = MfaDevice.objects.get(user=world.owner)
        client.post(reverse("mfa_confirm"), {"token": mfa._hotp(device.secret, int(time.time() // 30))})
        client.logout()

        loner = make_user("loner")
        response = client.post(
            reverse("login"), {"username": loner.username, "password": TEST_PASSWORD}
        )
        assert response.status_code == 302
        assert response["Location"] != reverse("mfa_challenge")


class TestMfaEnrollmentEdges:
    def _login(self, client, user):
        client.login(username=user.username, password=TEST_PASSWORD)

    def _current_code(self, secret):
        return mfa._hotp(secret, int(time.time() // 30))

    def _enroll(self, client, user):
        self._login(client, user)
        client.post(reverse("mfa_setup"), {"action": "start"})
        device = MfaDevice.objects.get(user=user)
        client.post(reverse("mfa_confirm"), {"token": self._current_code(device.secret)})
        return device

    def test_setup_shows_enabled_state_when_already_confirmed(self, client, world):
        self._enroll(client, world.owner)
        response = client.get(reverse("mfa_setup"))
        assert response.status_code == 200
        assert response.context["enabled"] is True

    def test_starting_again_replaces_a_pending_device(self, client, world):
        self._login(client, world.owner)
        client.post(reverse("mfa_setup"), {"action": "start"})
        first_secret = MfaDevice.objects.get(user=world.owner).secret
        client.post(reverse("mfa_setup"), {"action": "start"})
        second = MfaDevice.objects.get(user=world.owner)
        assert second.secret != first_secret
        assert not second.is_confirmed

    def test_start_recovers_from_a_create_race(self, client, world, monkeypatch):
        from django.db import IntegrityError

        self._login(client, world.owner)

        def boom(**kwargs):
            raise IntegrityError("simulated concurrent create")

        monkeypatch.setattr(MfaDevice.objects, "create", boom)
        response = client.post(reverse("mfa_setup"), {"action": "start"})
        assert response.status_code == 200

    def test_confirm_without_a_pending_device_redirects(self, client, world):
        self._login(client, world.owner)
        response = client.post(reverse("mfa_confirm"), {"token": "000000"})
        assert response.status_code == 302
        assert response["Location"] == reverse("mfa_setup")

    def test_disable_without_a_confirmed_device_redirects(self, client, world):
        self._login(client, world.owner)
        response = client.post(reverse("mfa_disable"), {"token": "000000"})
        assert response.status_code == 302
        assert response["Location"] == reverse("mfa_setup")

    def test_regenerate_recovery_requires_enrollment(self, client, world):
        self._login(client, world.owner)
        response = client.post(reverse("mfa_regenerate_recovery"), {"token": "000000"})
        assert response.status_code == 302
        assert response["Location"] == reverse("mfa_setup")

    def test_regenerate_recovery_rejects_a_bad_code(self, client, world):
        device = self._enroll(client, world.owner)
        response = client.post(reverse("mfa_regenerate_recovery"), {"token": "000000"})
        assert response.status_code == 400
        assert MfaDevice.objects.filter(pk=device.pk).exists()

    def test_regenerate_recovery_issues_new_codes(self, client, world):
        device = self._enroll(client, world.owner)
        old = device.issue_recovery_codes()
        response = client.post(
            reverse("mfa_regenerate_recovery"),
            {"token": self._current_code(device.secret)},
        )
        assert response.status_code == 200
        assert b"recovery" in response.content.lower()
        assert not device.consume_recovery_code(old[0])


class TestLoginChallengeEdges:
    def _enroll(self, client, user):
        client.login(username=user.username, password=TEST_PASSWORD)
        client.post(reverse("mfa_setup"), {"action": "start"})
        device = MfaDevice.objects.get(user=user)
        code = mfa._hotp(device.secret, int(time.time() // 30))
        client.post(reverse("mfa_confirm"), {"token": code})
        client.logout()
        return device

    def test_challenge_get_renders_the_form(self, client, world):
        self._enroll(client, world.owner)
        client.post(reverse("login"), {"username": "owner", "password": TEST_PASSWORD})
        response = client.get(reverse("mfa_challenge"))
        assert response.status_code == 200

    def test_pending_user_missing_from_db_clears_the_session(self, client, world):
        session = client.session
        session[PENDING_KEY] = {
            "user_id": 9_999_999,
            "backend": "django.contrib.auth.backends.ModelBackend",
            "at": time.time(),
            "next": "/",
        }
        session.save()
        response = client.get(reverse("mfa_challenge"))
        assert response.status_code == 302
        assert response["Location"] == reverse("login")
        assert PENDING_KEY not in client.session


class TestMfaDeviceModelEdges:
    def test_verify_returns_false_when_the_row_vanishes(self, world):
        device = MfaDevice.objects.create(user=world.owner, secret=mfa.generate_secret())
        MfaDevice.objects.filter(pk=device.pk).delete()
        assert device.verify("123456") is False

    def test_issue_recovery_codes_returns_empty_when_the_row_vanishes(self, world):
        device = MfaDevice.objects.create(user=world.owner, secret=mfa.generate_secret())
        MfaDevice.objects.filter(pk=device.pk).delete()
        assert device.issue_recovery_codes() == []

    def test_str_reflects_confirmation_state(self, world):
        from django.utils import timezone

        pending = MfaDevice.objects.create(user=world.owner, secret=mfa.generate_secret())
        assert "pending" in str(pending)
        pending.confirmed_at = timezone.now()
        pending.save(update_fields=["confirmed_at"])
        assert "confirmed" in str(pending)

    def test_recovery_code_str(self, world):
        from django.utils import timezone

        device = MfaDevice.objects.create(user=world.owner, secret=mfa.generate_secret())
        device.confirmed_at = timezone.now()
        device.save(update_fields=["confirmed_at"])
        codes = device.issue_recovery_codes()
        row = MfaRecoveryCode.objects.get(device=device, code_hash=mfa.hash_recovery_code(codes[0]))
        assert str(device.pk) in str(row) or "recovery code" in str(row)
