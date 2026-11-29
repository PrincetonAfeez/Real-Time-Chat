"""Operational probes.

`livez`  - process is alive; never touches dependencies (safe for restart loops).
`healthz`- backwards-compatible alias of `livez`.
`readyz` - every dependency required to serve traffic is reachable.
"""

import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.cache import cache
from django.db import connections
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache

logger = logging.getLogger("pulseroom.operations")


LEGAL_DOCUMENTS = {"terms": "legal/terms.html", "privacy": "legal/privacy.html"}


def legal_page(request, document):
    """Terms and privacy, referenced from every account-creating surface."""
    template = LEGAL_DOCUMENTS.get(document)
    if template is None:  # pragma: no cover - URLconf only routes known names
        raise Http404
    return render(
        request,
        template,
        {
            "support_email": settings.SUPPORT_EMAIL,
            "operator_name": settings.OPERATOR_NAME,
            "legal_last_updated": settings.LEGAL_LAST_UPDATED,
        },
    )


@never_cache
def security_txt(_request):
    """RFC 9116 security.txt, so a researcher can find where to report.

    Served from /.well-known/security.txt. No `Expires` far in the future - the
    RFC wants a bounded, refreshed contact, and a stale security.txt is a trap.
    """
    contact = settings.SUPPORT_EMAIL
    body = (
        f"Contact: mailto:{contact}\n"
        f"Preferred-Languages: en\n"
        f"Policy: {_absolute(_request, '/legal/privacy/')}\n"
        "# Report vulnerabilities to the contact above. See SECURITY.md in the "
        "source repository for scope and disclosure expectations.\n"
    )
    return HttpResponse(body, content_type="text/plain; charset=utf-8")


def _absolute(request, path):
    try:
        return request.build_absolute_uri(path)
    except Exception:  # pragma: no cover - build_absolute_uri is robust
        return path


@never_cache
def livez(_request):
    return JsonResponse({"ok": True, "service": "pulseroom"})


# Kept for existing probes/dashboards that already point at /healthz.
healthz = livez


def _check_database():
    with connections["default"].cursor() as cursor:
        cursor.execute("select 1")
        return cursor.fetchone()[0] == 1


def _check_cache():
    cache.set("pulseroom:readyz", "1", 10)
    return cache.get("pulseroom:readyz") == "1"


def _check_channel_layer():
    layer = get_channel_layer()
    if layer is None:
        return False
    # group_add/discard round-trips against the real backend without publishing
    # anything to live consumers.
    async_to_sync(layer.group_add)("pulseroom.readyz", "pulseroom.readyz.probe")
    async_to_sync(layer.group_discard)("pulseroom.readyz", "pulseroom.readyz.probe")
    return True


@never_cache
def readyz(_request):
    checks = {}
    for name, probe in (
        ("database", _check_database),
        ("cache", _check_cache),
        ("channel_layer", _check_channel_layer),
    ):
        try:
            checks[name] = bool(probe())
        except Exception:
            logger.exception("readiness check failed", extra={"check": name})
            checks[name] = False

    ready = all(checks.values())
    payload = {"ok": ready, "checks": checks}
    # Never advertise DEBUG on a production probe surface.
    if settings.DEBUG:
        payload["debug"] = True
    return JsonResponse(payload, status=200 if ready else 503)
