"""HTTP views for search, the notification inbox, attachments, and pins."""

import logging

from django.contrib import messages as flash
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from messages.attachments import create_attachment
from messages.models import Attachment, Message, Notification
from messages.search import search_messages
from messages.services import (
    mark_notifications_read,
    pinned_messages,
    set_pinned,
    unread_notification_count,
)
from operations import audit, flags
from operations.models import AuditEvent
from rooms.models import Room
from rooms.policies import access_for, can_view_room
from rooms.selectors import rooms_for_user, visible_rooms_queryset

logger = logging.getLogger("pulseroom.messages")

INBOX_PAGE_SIZE = 50


@login_required
@require_GET
def search(request):
    flags.require("search", "Search is currently disabled.")
    room = None
    room_id = (request.GET.get("room") or "").strip()
    if room_id.isdigit():
        candidate = Room.objects.select_related("workspace").filter(pk=int(room_id)).first()
        # Scoping to a room the user cannot see must narrow the search to
        # nothing, never widen it - so an unauthorized id is simply dropped.
        if candidate and can_view_room(request.user, candidate, access_for(request.user, candidate)):
            room = candidate

    results = search_messages(user=request.user, query=request.GET.get("q", ""), room=room)
    template = (
        "chat/partials/search_results.html"
        if request.headers.get("HX-Request")
        else "chat/search.html"
    )
    return render(
        request,
        template,
        {
            "results": results,
            "room": room,
            "rooms": rooms_for_user(request.user),
            "unread_notifications": unread_notification_count(request.user),
        },
    )


@login_required
@require_GET
def inbox(request):
    notifications = (
        Notification.objects.filter(user=request.user)
        # Access can be revoked after the notification was raised. The inbox
        # renders a preview of the message body, so it must be re-scoped to what
        # this person can read *now*, not what they could read then.
        .filter(room__in=visible_rooms_queryset(request.user).values("pk"))
        .select_related("room", "workspace", "actor", "message", "message__sender")
        .order_by("-created_at")[:INBOX_PAGE_SIZE]
    )
    return render(
        request,
        "chat/inbox.html",
        {
            "notifications": notifications,
            "rooms": rooms_for_user(request.user),
            "unread_notifications": unread_notification_count(request.user),
        },
    )


@login_required
@require_POST
def inbox_mark_read(request):
    room = None
    room_id = (request.POST.get("room") or "").strip()
    if room_id.isdigit():
        room = get_object_or_404(Room, pk=int(room_id))
    mark_notifications_read(user=request.user, room=room)
    return redirect("inbox")


# --- attachments --------------------------------------------------------------


def _room_or_403(request, room_id):
    room = get_object_or_404(Room.objects.select_related("workspace"), pk=room_id)
    access = access_for(request.user, room)
    if not can_view_room(request.user, room, access):
        raise PermissionDenied("You cannot view this room.")
    return room, access


@login_required
@require_POST
def attachment_upload(request, room_id):
    flags.require("attachments", "File uploads are currently disabled.")
    room, access = _room_or_403(request, room_id)
    try:
        attachment = create_attachment(
            uploader=request.user,
            room=room,
            upload=request.FILES.get("file"),
            access=access,
        )
    except ValidationError as exc:
        return JsonResponse({"error": "; ".join(exc.messages)}, status=400)

    audit.record(
        action=AuditEvent.Action.ATTACHMENT_UPLOADED,
        actor=request.user,
        workspace=room.workspace,
        target=attachment,
        target_label=attachment.original_name,
        metadata={"room_id": room.id, "size_bytes": attachment.size_bytes},
    )
    return render(
        request,
        "chat/partials/attachment_chip.html",
        {"attachment": attachment},
        status=201,
    )


@login_required
@require_GET
def attachment_download(request, attachment_id):
    attachment = get_object_or_404(
        Attachment.objects.select_related("room", "room__workspace", "message"),
        pk=attachment_id,
    )
    access = access_for(request.user, attachment.room)
    if not can_view_room(request.user, attachment.room, access):
        # Files inherit room authorization: a private room's uploads are as
        # private as its messages.
        raise Http404
    # Pending (unclaimed) uploads are only visible to the uploader until send.
    if attachment.message_id is None and attachment.uploaded_by_id != request.user.id:
        raise Http404
    if attachment.message_id and attachment.message.is_tombstone:
        # Redacting a message must redact what it carried.
        raise Http404

    try:
        handle = attachment.file.open("rb")
    except (FileNotFoundError, OSError):
        # A row whose blob is gone (restored database, swept storage) is a 404,
        # not a 500.
        logger.warning("attachment blob missing", extra={"attachment_id": attachment.id})
        raise Http404 from None

    response = FileResponse(
        handle,
        content_type=attachment.content_type,
        # Images render inline; everything else downloads, so nothing uploaded
        # here can be navigated to as active content in our own origin.
        as_attachment=not attachment.is_image,
        filename=attachment.original_name,
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "sandbox; default-src 'none'"
    return response


# --- pins ---------------------------------------------------------------------


def _safe_next(request, fallback):
    candidate = request.POST.get("next") or ""
    if candidate and url_has_allowed_host_and_scheme(
        candidate, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return candidate
    return fallback


@login_required
@require_POST
def message_pin(request, message_id):
    message = get_object_or_404(
        Message.objects.select_related("room", "room__workspace"), pk=message_id
    )
    room, access = _room_or_403(request, message.room_id)
    try:
        set_pinned(
            actor=request.user,
            message=message,
            pinned=request.POST.get("pinned") == "1",
            access=access,
        )
    except ValidationError as exc:
        flash.error(request, "; ".join(exc.messages))
    return redirect(_safe_next(request, f"/rooms/{room.id}/"))


@login_required
@require_GET
def room_pins(request, room_id):
    room, access = _room_or_403(request, room_id)
    return render(
        request,
        "chat/partials/pins.html",
        {"room": room, "pins": pinned_messages(user=request.user, room=room, access=access)},
    )
