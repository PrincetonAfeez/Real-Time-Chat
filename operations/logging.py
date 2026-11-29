"""Structured logging support with per-request correlation ids."""

import contextvars
import json
import logging
import uuid

_request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_RESERVED = frozenset(
    logging.LogRecord("", 0, "", 0, "", None, None).__dict__
) | {"asctime", "message", "request_id", "taskName"}


def new_request_id():
    return uuid.uuid4().hex[:16]


def set_request_id(value):
    """Bind a correlation id to the current context and return the reset token."""
    return _request_id.set(value or "-")


def get_request_id():
    return _request_id.get()


def reset_request_id(token):
    if token is not None:
        _request_id.reset(token)


class RequestIDFilter(logging.Filter):
    """Attach the ambient correlation id to every record."""

    def filter(self, record):
        if not hasattr(record, "request_id"):
            record.request_id = get_request_id()
        return True


class JSONFormatter(logging.Formatter):
    """Emit one JSON object per line so log shippers can index fields."""

    def format(self, record):
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", get_request_id()),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        for key, value in record.__dict__.items():
            if key in _RESERVED or key.startswith("_"):
                continue
            try:
                json.dumps(value)
            except (TypeError, ValueError):
                value = repr(value)
            payload[key] = value
        return json.dumps(payload, default=str)
