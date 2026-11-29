"""Slug generation that never yields an empty or colliding value."""

import secrets

from django.utils.text import slugify

MAX_SLUG_CHARS = 150


def build_slug(value, *, max_length=MAX_SLUG_CHARS):
    """Slugify ``value``, falling back to a random token.

    ``slugify`` returns an empty string for input that is entirely non-ASCII
    (e.g. a room named "会議"), which would then collide with every other
    such name under a unique constraint.
    """
    slug = slugify(value or "")[:max_length].strip("-")
    if not slug:
        slug = f"r-{secrets.token_hex(4)}"
    return slug


def unique_slug(value, *, queryset, field="slug", max_length=MAX_SLUG_CHARS, instance=None):
    """Return a slug unique within ``queryset``."""
    base = build_slug(value, max_length=max_length)
    candidate = base
    if instance is not None and instance.pk:
        queryset = queryset.exclude(pk=instance.pk)
    suffix = 2
    while queryset.filter(**{field: candidate}).exists():
        tail = f"-{suffix}"
        candidate = f"{base[: max_length - len(tail)]}{tail}"
        suffix += 1
        if suffix > 50:  # pathological contention; stop guessing sequentially
            candidate = f"{base[: max_length - 9]}-{secrets.token_hex(4)}"
            break
    return candidate
