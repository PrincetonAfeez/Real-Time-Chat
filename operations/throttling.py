"""Cache-backed throttling shared by the auth and API surfaces.

Fixed-window counters in the cache rather than rows in the database: a login
flood must not turn into a write flood, and the counter losing its state on a
cache restart is a far better failure mode than the login page falling over.

Counters use atomic ``incr`` so multi-worker deployments cannot each observe a
stale count and multiply the effective quota. With Redis configured this is
cluster-wide; on the development locmem cache it degrades to per-process, which
is documented in `docs/policies/security.md`.
"""

import hashlib
import time

from django.core.cache import cache


def _key(scope, identifier, bucket):
    # Identifiers include usernames and IPs; hash them so the cache never holds
    # a readable directory of who tried to sign in.
    digest = hashlib.sha256(str(identifier).encode("utf-8")).hexdigest()[:32]
    return f"pulseroom:throttle:{scope}:{digest}:{bucket}"


def hit(scope, identifier, *, limit, window_seconds):
    """Record one attempt. Returns ``(allowed, retry_after_seconds)``."""
    now = time.time()
    bucket = int(now // window_seconds)
    key = _key(scope, identifier, bucket)
    remaining_window = max(1, int((bucket + 1) * window_seconds - now))

    # add+incr is the portable atomic pattern across Redis and LocMem.
    if cache.add(key, 1, timeout=remaining_window + 1):
        count = 1
    else:
        try:
            count = cache.incr(key)
        except ValueError:
            # Key expired between add failure and incr; start a fresh window.
            cache.set(key, 1, timeout=remaining_window + 1)
            count = 1

    if count > limit:
        return False, remaining_window
    return True, 0


def reset(scope, identifier, *, window_seconds):
    """Clear a counter - called on a successful login so one bad password
    followed by the right one does not leave a user throttled.

    ``window_seconds`` must match the window used by :func:`hit` for this scope.
    """
    now = time.time()
    # Clear the current and previous buckets so a just-succeeded login is not
    # still blocked by a window that has not yet rolled over.
    for offset in (0, -1):
        bucket = int(now // window_seconds) + offset
        cache.delete(_key(scope, identifier, bucket))


def client_ip(request):
    """Best-effort client address.

    ``X-Forwarded-For`` is only consulted when the deployment declares it is
    behind a trusted proxy, because a client can otherwise set it freely and
    give itself a fresh throttle bucket per request.
    """
    from django.conf import settings

    if getattr(settings, "TRUST_FORWARDED_FOR", False):
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if forwarded:
            return forwarded.split(",")[0].strip()[:64]
    return (request.META.get("REMOTE_ADDR") or "unknown")[:64]
