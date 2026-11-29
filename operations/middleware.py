"""Request-scoped middleware."""

from django.conf import settings
from django.shortcuts import redirect
from django.urls import reverse

from operations.logging import new_request_id, reset_request_id, set_request_id
from operations.mfa_policy import mfa_enrollment_blocking

REQUEST_ID_HEADER = "HTTP_X_REQUEST_ID"
RESPONSE_HEADER = "X-Request-ID"

# Paths a user without required MFA may still hit while enrolling.
_MFA_SETUP_ALLOWED_PREFIXES = (
    "/accounts/login/",
    "/accounts/logout/",
    "/accounts/2fa/",
    "/accounts/password_change/",
    "/legal/",
    "/.well-known/",
    "/livez",
    "/readyz",
    "/healthz",
    "/static/",
)


class RequestIDMiddleware:
    """Bind an inbound or generated correlation id for the life of the request."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        incoming = (request.META.get(REQUEST_ID_HEADER) or "").strip()
        # Never echo unbounded client input into log lines.
        request_id = incoming[:64] if incoming.isascii() and incoming else new_request_id()
        request.request_id = request_id
        token = set_request_id(request_id)
        try:
            response = self.get_response(request)
        finally:
            reset_request_id(token)
        response[RESPONSE_HEADER] = request_id
        return response


class RequireMfaMiddleware:
    """Force enrollment when REQUIRE_MFA / REQUIRE_MFA_FOR_STAFF applies.

    Authenticated users who lack a confirmed device are redirected to setup
    until they finish. API bearer traffic is out of scope here (tokens are a
    separate surface); this guards the interactive session UI and admin.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and mfa_enrollment_blocking(user):
            path = request.path
            if not any(path.startswith(prefix) for prefix in _MFA_SETUP_ALLOWED_PREFIXES):
                return redirect(reverse("mfa_setup"))
        return self.get_response(request)


class ContentSecurityPolicyMiddleware:
    """Send a Content-Security-Policy on HTML responses.

    Everything the page loads is same-origin and vendored - htmx lives in
    `static/vendor/`, the client lives in `static/js/app.js`, and there are no
    inline scripts or inline event handlers - so `'self'` is achievable without
    `unsafe-inline` or `unsafe-eval`.

    Responses that already set their own policy (attachment downloads, which use
    a much stricter sandbox) are left alone.
    """

    HTML_TYPES = ("text/html", "application/xhtml+xml")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if "Content-Security-Policy" in response or "Content-Security-Policy-Report-Only" in response:
            return response

        content_type = (response.get("Content-Type") or "").split(";")[0].strip()
        if content_type not in self.HTML_TYPES:
            return response

        header = (
            "Content-Security-Policy-Report-Only"
            if settings.CSP_REPORT_ONLY
            else "Content-Security-Policy"
        )
        response[header] = settings.CONTENT_SECURITY_POLICY
        return response
