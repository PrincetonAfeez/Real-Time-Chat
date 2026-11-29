"""Attachment intake.

Two rules drive everything here:

1. The browser's ``Content-Type`` is a hint, not a fact. The stored type is
   derived from the filename extension against an allow-list, so a ``.exe``
   renamed to ``.png`` still lands as ``application/octet-stream`` and is never
   served back as something a browser will execute inline.
2. Files are never served from ``MEDIA_URL``. Every download goes through an
   authorization-checked view, because room membership decides who may read a
   file just as much as it decides who may read a message.
"""

import logging
import os
import re
import shlex
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError

from messages.models import Attachment
from rooms.policies import access_for, can_send_message

logger = logging.getLogger("pulseroom.attachments")

DEFAULT_MAX_BYTES = 10 * 1024 * 1024
MAX_ATTACHMENTS_PER_MESSAGE = 10
MAX_FILENAME_CHARS = 200

# Extension -> served content type. Nothing executable, nothing that a browser
# will treat as active content in our origin.
ALLOWED_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".log": "text/plain",
    ".json": "application/json",
    ".md": "text/markdown",
    ".zip": "application/zip",
}

_UNSAFE_NAME = re.compile(r"[^\w.\- ]+")


def max_bytes():
    return getattr(settings, "ATTACHMENT_MAX_BYTES", DEFAULT_MAX_BYTES)


def sanitize_filename(name):
    """Strip directory components and anything that could confuse a client."""
    name = Path(str(name or "")).name
    name = _UNSAFE_NAME.sub("_", name).strip(". ")
    if not name:
        name = "upload"
    return name[:MAX_FILENAME_CHARS]


def resolve_content_type(filename):
    return ALLOWED_TYPES.get(Path(filename).suffix.lower(), "")


def scan_upload(upload):
    """Run ATTACHMENT_SCAN_COMMAND against the upload when configured.

    The command receives the absolute path to a temporary copy as its final
    argument and must exit 0 for a clean file. Non-zero exits reject the upload.
    """
    command = (getattr(settings, "ATTACHMENT_SCAN_COMMAND", "") or "").strip()
    if not command:
        return

    suffix = Path(getattr(upload, "name", "") or "").suffix[:16]
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = Path(tmp.name)
            if hasattr(upload, "chunks"):
                for chunk in upload.chunks():
                    tmp.write(chunk)
            else:
                tmp.write(upload.read())
            tmp.flush()

        if hasattr(upload, "seek"):
            upload.seek(0)

        # Operator-configured scanner: executable plus fixed flags only.
        parts = shlex.split(command, posix=os.name != "nt")
        if not parts:
            return
        completed = subprocess.run(  # noqa: S603 - operator-configured scanner
            [*parts, str(tmp_path)],
            check=False,
            capture_output=True,
            timeout=60,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or b"").decode("utf-8", "replace")[:200]
            logger.warning(
                "attachment rejected by scanner",
                extra={"returncode": completed.returncode, "detail": detail},
            )
            raise ValidationError("That file failed the malware scan and was rejected.")
    except subprocess.TimeoutExpired as exc:
        raise ValidationError("The malware scan timed out. Try again shortly.") from exc
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def create_attachment(*, uploader, room, upload, access=None):
    access = access_for(uploader, room) if access is None else access
    if not can_send_message(uploader, room, access):
        raise PermissionDenied("You cannot upload files to this room.")

    if upload is None:
        raise ValidationError("No file was uploaded.")

    size = getattr(upload, "size", 0) or 0
    if size <= 0:
        raise ValidationError("The uploaded file is empty.")
    limit = max_bytes()
    if size > limit:
        raise ValidationError(f"Files must be {limit // (1024 * 1024)} MB or smaller.")

    original_name = sanitize_filename(getattr(upload, "name", ""))
    content_type = resolve_content_type(original_name)
    if not content_type:
        raise ValidationError(
            "That file type is not supported. Allowed: "
            + ", ".join(sorted(ALLOWED_TYPES))
        )

    scan_upload(upload)

    attachment = Attachment.objects.create(
        workspace_id=room.workspace_id,
        room=room,
        uploaded_by=uploader,
        file=upload,
        original_name=original_name,
        content_type=content_type,
        size_bytes=size,
    )
    logger.info(
        "attachment stored",
        extra={"attachment_id": attachment.id, "room_id": room.id, "size": size},
    )
    return attachment


def claim_attachments(*, message, uploader, attachment_ids):
    """Bind pending uploads to a freshly committed message.

    Only rows that this uploader created, in this room, and that are not already
    attached to something can be claimed - otherwise one person could staple
    someone else's private upload onto their own message.
    """
    if not attachment_ids:
        return []
    ids = []
    for raw in list(attachment_ids)[:MAX_ATTACHMENTS_PER_MESSAGE]:
        try:
            ids.append(int(raw))
        except (TypeError, ValueError) as exc:
            raise ValidationError("attachment_ids must be integers.") from exc

    claimable = Attachment.objects.filter(
        pk__in=ids,
        room_id=message.room_id,
        uploaded_by=uploader,
        message__isnull=True,
    )
    claimed = list(claimable.values_list("pk", flat=True))
    if sorted(claimed) != sorted(set(ids)):
        raise ValidationError("One or more attachments could not be claimed.")
    claimable.update(message=message)
    return claimed
