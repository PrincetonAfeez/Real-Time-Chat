"""Write-side helper for the audit trail.

Auditing must never be the reason a legitimate action fails: every call is
best-effort and logs rather than raises. The trade-off is deliberate - a missing
audit row is recoverable from application logs, a failed moderation action is
not.
"""

import logging

from operations.logging import get_request_id
from operations.models import AuditEvent

logger = logging.getLogger("pulseroom.audit")

MAX_LABEL_CHARS = 255


def _label(value, limit=MAX_LABEL_CHARS):
    return ("" if value is None else str(value))[:limit]


def record(
    *,
    action,
    actor=None,
    workspace=None,
    target=None,
    target_type="",
    target_label="",
    metadata=None,
):
    """Append one event. Returns the row, or None if it could not be written."""
    try:
        if target is not None:
            target_type = target_type or target.__class__.__name__.lower()
            target_id = _label(getattr(target, "pk", ""), 64)
            target_label = target_label or _label(target)
        else:
            target_id = ""

        return AuditEvent.objects.create(
            workspace=workspace,
            actor=actor if getattr(actor, "pk", None) else None,
            actor_label=_label(getattr(actor, "get_username", lambda: "")(), 150),
            action=action,
            target_type=_label(target_type, 48),
            target_id=target_id,
            target_label=_label(target_label),
            metadata=metadata or {},
            request_id=_label(get_request_id(), 64),
        )
    except Exception:
        logger.exception("failed to write audit event", extra={"action": action})
        return None
