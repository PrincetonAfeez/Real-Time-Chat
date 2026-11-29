"""Authentication views: brute-force-throttled login and a TOTP second factor.

Django's stock `LoginView` has no throttling and no MFA. This module adds both:

* `ThrottledLoginView` rejects password guessing before the credentials are
  checked, and - when the account has a confirmed authenticator - stops at a
  half-authenticated state and hands off to the challenge instead of logging in.
* `mfa_challenge` completes the second step.
* `mfa_setup` / `mfa_confirm` / `mfa_disable` / `mfa_regenerate_recovery` manage
  enrollment.

MFA enrollment is optional unless ``REQUIRE_MFA`` / ``REQUIRE_MFA_FOR_STAFF``
is on. Once enrolled it is always enforced at login, and the
password-verified-but-not-yet-logged-in window is bounded by
``MFA_CHALLENGE_TTL_SECONDS``.
"""

import logging
import time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login as auth_login
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from operations import throttling
from operations.mfa import generate_secret
from operations.mfa_policy import mfa_required_for
from operations.models import MfaDevice

logger = logging.getLogger("pulseroom.auth")

LOGIN_SCOPE_USER = "login-user"
LOGIN_SCOPE_IP = "login-ip"
MFA_SCOPE = "mfa-challenge"
DEFAULT_BACKEND = "django.contrib.auth.backends.ModelBackend"
PENDING_KEY = "mfa_pending"


def _confirmed_device(user):
    return MfaDevice.objects.filter(user=user, confirmed_at__isnull=False).first()


class ThrottledLoginView(auth_views.LoginView):
    template_name = "registration/login.html"

    def post(self, request, *args, **kwargs):
        username = (request.POST.get("username") or "")[:150]
        ip = throttling.client_ip(request)
        for scope, identifier, limit in (
            (LOGIN_SCOPE_USER, username.lower(), settings.LOGIN_RATE_LIMIT_PER_USER),
            (LOGIN_SCOPE_IP, ip, settings.LOGIN_RATE_LIMIT_PER_IP),
        ):
            if not identifier:
                continue
            allowed, retry_after = throttling.hit(
                scope,
                identifier,
                limit=limit,
                window_seconds=settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS,
            )
            if not allowed:
                logger.warning(
                    "login throttled", extra={"scope": scope, "retry_after": retry_after}
                )
                return self._throttled(request, retry_after)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        """Credentials are correct. If MFA is enrolled, stop here and challenge.

        Deliberately does *not* call super().form_valid (which would log the
        user in): the second factor has not been presented yet.
        """
        user = form.get_user()
        if _confirmed_device(user) is not None:
            self.request.session[PENDING_KEY] = {
                "user_id": user.pk,
                "backend": getattr(user, "backend", DEFAULT_BACKEND),
                "at": time.time(),
                "next": self.get_success_url(),
            }
            return redirect("mfa_challenge")

        response = super().form_valid(form)
        self._reset_login_throttles(user.get_username())
        if mfa_required_for(user):
            messages.warning(
                self.request,
                _("Two-factor authentication is required. Set it up to continue."),
            )
            return redirect("mfa_setup")
        return response

    def _reset_login_throttles(self, username):
        window = settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS
        throttling.reset(LOGIN_SCOPE_USER, username.lower(), window_seconds=window)
        throttling.reset(
            LOGIN_SCOPE_IP, throttling.client_ip(self.request), window_seconds=window
        )

    def _throttled(self, request, retry_after):
        form = self.get_form()
        form.errors.setdefault("__all__", form.error_class()).append(
            _("Too many sign-in attempts. Please wait a moment and try again.")
        )
        response = self.render_to_response(self.get_context_data(form=form), status=429)
        response["Retry-After"] = str(retry_after)
        return response


def _pending_user(request):
    """Resolve and validate the half-authenticated session state."""
    from django.contrib.auth import get_user_model

    pending = request.session.get(PENDING_KEY)
    if not pending:
        return None, None
    if time.time() - pending.get("at", 0) > settings.MFA_CHALLENGE_TTL_SECONDS:
        request.session.pop(PENDING_KEY, None)
        return None, None
    user = get_user_model().objects.filter(pk=pending["user_id"], is_active=True).first()
    if user is None:
        request.session.pop(PENDING_KEY, None)
        return None, None
    return user, pending


@require_http_methods(["GET", "POST"])
def mfa_challenge(request):
    user, pending = _pending_user(request)
    if user is None:
        return redirect("login")

    if request.method == "GET":
        return render(request, "registration/mfa_challenge.html", {})

    allowed, retry_after = throttling.hit(
        MFA_SCOPE,
        str(user.pk),
        limit=settings.MFA_RATE_LIMIT_ATTEMPTS,
        window_seconds=settings.MFA_RATE_LIMIT_WINDOW_SECONDS,
    )
    if not allowed:
        response = render(
            request,
            "registration/mfa_challenge.html",
            {"error": _("Too many attempts. Please wait and try again.")},
            status=429,
        )
        response["Retry-After"] = str(retry_after)
        return response

    device = _confirmed_device(user)
    if device is None:
        # The device was removed between password and code; treat as no MFA.
        request.session.pop(PENDING_KEY, None)
        return redirect("login")

    submitted = (request.POST.get("token") or "").strip()
    is_recovery = request.POST.get("mode") == "recovery"
    verified = (
        device.consume_recovery_code(submitted) if is_recovery else device.verify(submitted)
    )
    if not verified:
        logger.warning("mfa challenge failed", extra={"user_id": user.pk, "recovery": is_recovery})
        return render(
            request,
            "registration/mfa_challenge.html",
            {"error": _("That code was not valid."), "recovery": is_recovery},
            status=401,
        )

    if is_recovery:
        device.last_used_at = timezone.now()
        device.save(update_fields=["last_used_at"])
    user.backend = pending.get("backend", DEFAULT_BACKEND)
    auth_login(request, user)
    request.session.pop(PENDING_KEY, None)
    throttling.reset(
        MFA_SCOPE, str(user.pk), window_seconds=settings.MFA_RATE_LIMIT_WINDOW_SECONDS
    )
    throttling.reset(
        LOGIN_SCOPE_USER,
        user.get_username().lower(),
        window_seconds=settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS,
    )
    throttling.reset(
        LOGIN_SCOPE_IP,
        throttling.client_ip(request),
        window_seconds=settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS,
    )
    logger.info("mfa challenge passed", extra={"user_id": user.pk, "recovery": is_recovery})
    return redirect(pending.get("next") or settings.LOGIN_REDIRECT_URL)


# --- enrollment ---------------------------------------------------------------


@login_required
@require_http_methods(["GET", "POST"])
def mfa_setup(request):
    device = MfaDevice.objects.filter(user=request.user).first()

    if device and device.is_confirmed:
        return render(
            request,
            "registration/mfa_setup.html",
            {"device": device, "enabled": True},
        )

    if request.method == "POST" and request.POST.get("action") == "start":
        # (Re)issue an unconfirmed secret. Replacing any stale pending device
        # means a half-finished enrollment cannot be resumed with an old secret.
        from django.db import IntegrityError, transaction

        with transaction.atomic():
            pending = (
                MfaDevice.objects.select_for_update()
                .filter(user=request.user, confirmed_at__isnull=True)
                .first()
            )
            if pending is not None:
                pending.delete()
            try:
                with transaction.atomic():
                    device = MfaDevice.objects.create(
                        user=request.user, secret=generate_secret()
                    )
            except IntegrityError:
                device = MfaDevice.objects.filter(user=request.user).first()

    if device is None:
        return render(request, "registration/mfa_setup.html", {"enabled": False})

    return render(
        request,
        "registration/mfa_setup.html",
        {
            "enabled": False,
            "device": device,
            "provisioning_uri": device.provisioning_uri(),
            "secret": device.secret,
        },
    )


@login_required
@require_http_methods(["POST"])
def mfa_confirm(request):
    device = MfaDevice.objects.filter(user=request.user, confirmed_at__isnull=True).first()
    if device is None:
        return redirect("mfa_setup")

    if not device.verify(request.POST.get("token", "")):
        return render(
            request,
            "registration/mfa_setup.html",
            {
                "enabled": False,
                "device": device,
                "provisioning_uri": device.provisioning_uri(),
                "secret": device.secret,
                "error": _("That code was not valid. Check your authenticator and try again."),
            },
            status=400,
        )

    device.confirmed_at = timezone.now()
    device.save(update_fields=["confirmed_at"])
    recovery_codes = device.issue_recovery_codes()
    logger.info("mfa enrolled", extra={"user_id": request.user.pk})
    return render(
        request,
        "registration/mfa_recovery_codes.html",
        {"recovery_codes": recovery_codes, "heading": _("Two-factor authentication is on")},
    )


@login_required
@require_http_methods(["POST"])
def mfa_disable(request):
    device = MfaDevice.objects.filter(user=request.user, confirmed_at__isnull=False).first()
    if device is None:
        return redirect("mfa_setup")

    if mfa_required_for(request.user):
        return render(
            request,
            "registration/mfa_setup.html",
            {
                "device": device,
                "enabled": True,
                "error": _("Two-factor authentication is required on this account and cannot be turned off."),
            },
            status=403,
        )

    # Disabling a security control must itself require the control - otherwise a
    # hijacked session could quietly turn MFA off.
    submitted = request.POST.get("token", "")
    if not (device.verify(submitted) or device.consume_recovery_code(submitted)):
        return render(
            request,
            "registration/mfa_setup.html",
            {"device": device, "enabled": True, "error": _("Enter a current code to turn MFA off.")},
            status=400,
        )
    device.delete()
    logger.info("mfa disabled", extra={"user_id": request.user.pk})
    return redirect("mfa_setup")


@login_required
@require_http_methods(["POST"])
def mfa_regenerate_recovery(request):
    device = MfaDevice.objects.filter(user=request.user, confirmed_at__isnull=False).first()
    if device is None:
        return redirect("mfa_setup")
    if not device.verify(request.POST.get("token", "")):
        return render(
            request,
            "registration/mfa_setup.html",
            {"device": device, "enabled": True, "error": _("Enter a current code to regenerate codes.")},
            status=400,
        )
    recovery_codes = device.issue_recovery_codes()
    return render(
        request,
        "registration/mfa_recovery_codes.html",
        {"recovery_codes": recovery_codes, "heading": _("New recovery codes")},
    )
