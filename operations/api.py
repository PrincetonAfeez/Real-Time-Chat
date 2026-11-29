"""A small read/write JSON API for integrations.

Deliberately not a full REST framework: the surface is three endpoints, and
keeping it hand-written means the authorization path is the *same* policy code
the UI uses rather than a parallel implementation that can drift.

Auth: ``Authorization: Bearer prk_...``. Tokens are workspace-scoped, so a token
can never read a room outside the workspace it was issued for, no matter what
its owner can see in the UI.
"""

import json
import logging

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from messages.models import Message
from messages.services import send_message
from operations import flags
from operations import throttling
from operations.models import ApiToken
from rooms.models import Room
from rooms.policies import access_for, can_view_room
from rooms.selectors import visible_rooms_queryset
from workspaces.models import Workspace, WorkspaceMembership

logger = logging.getLogger("pulseroom.api")

MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 50
MAX_BODY_BYTES = 64 * 1024

API_VERSION = "2026-07-01"


def _error(message, status, code=None, retry_after=None):
    response = JsonResponse(
        {"error": {"code": code or status, "message": message}}, status=status
    )
    if retry_after is not None:
        # RFC 9110: a 429 without Retry-After leaves the caller guessing, which
        # in practice means retrying immediately and making it worse.
        response["Retry-After"] = str(retry_after)
    return response


def _rate_limited(key):
    """Cluster-wide fixed window via the shared cache (Redis in production)."""
    allowed, retry_after = throttling.hit(
        "api",
        key,
        limit=settings.API_RATE_LIMIT_PER_MINUTE,
        window_seconds=60,
    )
    return not allowed, retry_after


def _authenticate(request):
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise PermissionDenied("Missing bearer token.")
    raw = header[len("Bearer ") :].strip()
    if not raw:
        raise PermissionDenied("Missing bearer token.")

    token = (
        ApiToken.objects.select_related("workspace", "owner")
        .filter(token_hash=ApiToken.hash_token(raw))
        .first()
    )
    if token is None or not token.is_active:
        # Same message for "unknown" and "revoked": a caller must not be able to
        # probe which of their old tokens still exist.
        raise PermissionDenied("Invalid or expired token.")

    if not token.owner.is_active:
        raise PermissionDenied("Invalid or expired token.")

    # A token is only as valid as its owner's standing. Suspending someone in
    # the workspace UI must also stop the integrations they created.
    owner_active = WorkspaceMembership.objects.filter(
        workspace_id=token.workspace_id,
        user_id=token.owner_id,
        status=WorkspaceMembership.Status.ACTIVE,
    ).exists()
    if not owner_active or token.workspace.status != Workspace.Status.ACTIVE:
        raise PermissionDenied("Invalid or expired token.")
    return token


def api_view(*, scope=ApiToken.Scope.READ, methods=("GET",)):
    def decorator(view):
        def wrapped(request, *args, **kwargs):
            if not flags.enabled("public_api"):
                return _error("The API is currently disabled.", 503, "unavailable")
            try:
                token = _authenticate(request)
            except PermissionDenied as exc:
                return _error(str(exc), 401, "unauthorized")

            if scope == ApiToken.Scope.WRITE and token.scope != ApiToken.Scope.WRITE:
                return _error("This token is read-only.", 403, "forbidden")
            limited, retry_after = _rate_limited(token.token_hash)
            if limited:
                logger.info(
                    "rate limited",
                    extra={"event": "rate limited", "token_prefix": token.prefix},
                )
                return _error(
                    "Rate limit exceeded.",
                    429,
                    "rate_limited",
                    retry_after=retry_after or 60,
                )

            request.api_token = token
            request.api_user = token.owner
            try:
                response = view(request, *args, **kwargs)
            except PermissionDenied as exc:
                return _error(str(exc) or "Forbidden.", 403, "forbidden")
            except ValidationError as exc:
                return _error("; ".join(exc.messages), 400, "invalid")

            # Coarse on purpose: an exact timestamp per call would be a write per
            # read, which is the most expensive thing this endpoint could do.
            if token.last_used_at is None or (timezone.now() - token.last_used_at).total_seconds() > 300:
                ApiToken.objects.filter(pk=token.pk).update(last_used_at=timezone.now())

            # Version is advertised on every response so a client can detect a
            # change without parsing a body.
            response["X-PulseRoom-API-Version"] = API_VERSION
            response["X-RateLimit-Limit"] = str(settings.API_RATE_LIMIT_PER_MINUTE)
            return response

        wrapped.__name__ = view.__name__
        wrapped.__doc__ = view.__doc__
        return require_http_methods(list(methods))(csrf_exempt(wrapped))

    return decorator


def _serialize_room(room):
    return {
        "id": room.id,
        "name": room.name,
        "slug": room.slug,
        "topic": room.topic,
        "type": room.room_type,
        "state": room.state,
        "last_commit_seq": room.last_commit_seq,
    }


def _serialize_message(message):
    return {
        "id": message.id,
        "room_id": message.room_id,
        "parent_id": message.parent_id,
        "sender": message.sender.get_username(),
        "sender_id": message.sender_id,
        "body": "" if message.is_tombstone else message.body,
        "status": message.status,
        "commit_seq": message.commit_seq,
        "room_state_seq": message.room_state_seq,
        "reply_count": message.reply_count,
        "pinned": message.pinned_at is not None,
        "created_at": message.created_at.isoformat(),
        "attachments": [
            {
                "id": attachment.id,
                "name": attachment.original_name,
                "content_type": attachment.content_type,
                "size_bytes": attachment.size_bytes,
            }
            for attachment in message.attachments.all()
        ],
    }


def _page_size(request):
    raw = request.GET.get("limit")
    if not raw:
        return DEFAULT_PAGE_SIZE
    try:
        return max(1, min(MAX_PAGE_SIZE, int(raw)))
    except ValueError as exc:
        raise ValidationError("limit must be an integer.") from exc


def _token_rooms(request):
    """Rooms visible to the token owner *and* inside the token's workspace."""
    return visible_rooms_queryset(request.api_user).filter(
        workspace_id=request.api_token.workspace_id
    )


@api_view()
@require_GET
def list_rooms(request):
    qs = _token_rooms(request).order_by("name")
    total = qs.count()
    rooms = list(qs[:MAX_PAGE_SIZE])
    return JsonResponse(
        {
            "rooms": [_serialize_room(room) for room in rooms],
            "total": total,
            "truncated": total > len(rooms),
        }
    )


@api_view()
@require_GET
def list_messages(request, room_id):
    room = _token_rooms(request).filter(pk=room_id).first()
    if room is None:
        return _error("Room not found.", 404, "not_found")

    limit = _page_size(request)
    qs = (
        Message.objects.select_related("sender")
        .prefetch_related("attachments")
        .filter(room=room)
    )
    since = request.GET.get("since_seq")
    if since:
        try:
            since_seq = int(since)
        except ValueError:
            raise ValidationError("since_seq must be an integer.") from None
        if since_seq < 0:
            raise ValidationError("since_seq must not be negative.")
        qs = qs.filter(commit_seq__gt=since_seq)

    # Oldest-first contiguous pages so next_since_seq never skips unseen rows.
    rows = list(qs.order_by("commit_seq")[:limit])
    return JsonResponse(
        {
            "room": _serialize_room(room),
            "messages": [_serialize_message(message) for message in rows],
            "next_since_seq": rows[-1].commit_seq if rows else int(since or 0),
        }
    )


@api_view(scope=ApiToken.Scope.WRITE, methods=("POST",))
def post_message(request, room_id):
    if len(request.body) > MAX_BODY_BYTES:
        return _error("Request body is too large.", 413, "too_large")
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return _error("Body must be valid JSON.", 400, "invalid")
    if not isinstance(payload, dict):
        return _error("Body must be a JSON object.", 400, "invalid")

    room = (
        Room.objects.select_related("workspace")
        .filter(pk=room_id, workspace_id=request.api_token.workspace_id)
        .first()
    )
    if room is None:
        return _error("Room not found.", 404, "not_found")

    access = access_for(request.api_user, room)
    if not can_view_room(request.api_user, room, access):
        return _error("Room not found.", 404, "not_found")

    client_message_id = payload.get("client_message_id") or ""
    if not client_message_id:
        return _error("client_message_id is required for idempotent delivery.", 400, "invalid")

    result = send_message(
        room=room,
        sender=request.api_user,
        body=payload.get("body", ""),
        client_message_id=str(client_message_id),
        parent_id=payload.get("parent_id"),
        access=access,
    )
    return JsonResponse(
        {"message": _serialize_message(result.message), "created": result.created},
        status=201 if result.created else 200,
    )
