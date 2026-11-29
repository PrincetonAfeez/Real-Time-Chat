"""Message search scoped to what the searcher is allowed to read.

Portability note: this uses ``icontains`` so the same code runs on SQLite and
Postgres. On Postgres, add a GIN trigram index on ``chat_messages_message.body``
and swap the predicate for ``SearchVector``/``trigram_similar`` - the scoping
below is the part that must not change.
"""

from dataclasses import dataclass

from django.db.models import Q

from messages.models import Message
from rooms.models import Room
from rooms.selectors import visible_rooms_queryset

MAX_QUERY_CHARS = 200
DEFAULT_LIMIT = 50


@dataclass(frozen=True)
class SearchResults:
    query: str
    messages: list
    truncated: bool

    def __bool__(self):
        return bool(self.messages)


def normalize_query(raw):
    return (raw or "").strip()[:MAX_QUERY_CHARS]


def search_messages(*, user, query, room=None, limit=DEFAULT_LIMIT, sender=None):
    query = normalize_query(query)
    if len(query) < 2:
        return SearchResults(query=query, messages=[], truncated=False)

    scope = visible_rooms_queryset(user)
    if room is not None:
        # Re-derive the room from the authorized scope; never trust the caller's
        # object to already be in it.
        scope = scope.filter(pk=room.pk)

    qs = (
        Message.objects.select_related("sender", "room", "room__workspace")
        .filter(room__in=scope.values("pk"))
        .exclude(status__in=Message.TOMBSTONE_STATUSES)
        .exclude(room__state=Room.State.DELETED)
        .filter(Q(body__icontains=query))
    )
    if sender is not None:
        qs = qs.filter(sender=sender)

    rows = list(qs.order_by("-created_at")[: limit + 1])
    truncated = len(rows) > limit
    return SearchResults(query=query, messages=rows[:limit], truncated=truncated)
