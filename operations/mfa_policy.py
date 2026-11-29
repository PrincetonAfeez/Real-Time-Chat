"""When MFA enrollment is mandatory for an account."""

from django.conf import settings

from operations.models import MfaDevice


def has_confirmed_mfa(user):
    if not getattr(user, "is_authenticated", False):
        return False
    return MfaDevice.objects.filter(user=user, confirmed_at__isnull=False).exists()


def mfa_required_for(user):
    """True when this account must have a confirmed authenticator."""
    if not getattr(user, "is_authenticated", False) or not user.is_active:
        return False
    if getattr(settings, "REQUIRE_MFA", False):
        return True
    if getattr(settings, "REQUIRE_MFA_FOR_STAFF", False) and (
        user.is_staff or user.is_superuser
    ):
        return True
    return False


def mfa_enrollment_blocking(user):
    """True when the user must finish MFA setup before using the app."""
    return mfa_required_for(user) and not has_confirmed_mfa(user)
