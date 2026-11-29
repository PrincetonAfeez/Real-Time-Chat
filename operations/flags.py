"""Feature flags.

Deliberately minimal: a flag is a boolean read from settings (and therefore from
the environment), so a surface can be switched off in seconds without shipping
code. There is no per-tenant targeting - that would be a percentage-rollout
system, and pretending a boolean is one is worse than not having it.
"""

from django.conf import settings
from django.core.exceptions import PermissionDenied


def enabled(name):
    return bool(settings.FEATURE_FLAGS.get(name, False))


def require(name, message=None):
    """Raise if the flag is off. Use at the entrance of a gated surface."""
    if not enabled(name):
        raise PermissionDenied(message or "That feature is not available right now.")


def all_flags():
    return dict(settings.FEATURE_FLAGS)
