"""Capacity evidence for the core path.

The load-test script (`scripts/loadtest.py`) measures wall-clock fan-out at scale
against a running server. These tests are the deterministic complement: they
prove in CI that the hot paths do a *constant* amount of database work regardless
of how large the room or the backlog gets. That constancy is what makes the
wall-clock numbers extrapolate - an O(1)-query send stays flat as a room grows;
an O(n) one silently degrades until a busy room falls over.

A regression here (an accidental N+1) is exactly the kind of capacity cliff that
is invisible in a small dev database and catastrophic in production.
"""

import json
import time

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from conftest import TEST_PASSWORD
from messages.services import send_message, toggle_reaction

pytestmark = pytest.mark.django_db


def _seed(room, sender, count, start=0):
    for index in range(start, start + count):
        send_message(
            room=room,
            sender=sender,
            body=f"backfill {index}",
            client_message_id=f"seed-{index}",
        )


def _send_query_count(room, sender, cid):
    with CaptureQueriesContext(connection) as ctx:
        send_message(room=room, sender=sender, body="probe", client_message_id=cid)
    return len(ctx.captured_queries)


class TestSendScales:
    def test_send_query_count_is_independent_of_room_size(self, world):
        """A send into a 1-message room and a 200-message room must cost the same.

        This is the load-bearing capacity invariant: sequence allocation takes a
        single locked row and the write is one insert, so neither scales with the
        backlog. If this assertion ever fails, a query started depending on room
        size and the room-lock hold time will grow under load.
        """
        small = world.room
        _send_query_count(small, world.owner, "warm-small")  # warm any lazy imports

        _seed(world.private, world.owner, 200)
        big = world.private

        baseline = _send_query_count(small, world.owner, "probe-small")
        at_scale = _send_query_count(big, world.owner, "probe-big")
        assert at_scale == baseline, (baseline, at_scale)

    def test_send_query_count_is_bounded(self, world):
        # A concrete ceiling, so a new query added to the send path is noticed
        # even if it happens not to scale with room size.
        assert _send_query_count(world.room, world.owner, "probe") <= 15


class TestRenderScales:
    def _render_query_count(self, client, room):
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(reverse("room_detail", args=[room.id]))
        assert response.status_code == 200
        return len(ctx.captured_queries)

    def test_room_page_queries_do_not_grow_with_message_count(self, client, world):
        client.login(username="owner", password=TEST_PASSWORD)

        _seed(world.room, world.owner, 5)
        few = self._render_query_count(client, world.room)

        _seed(world.room, world.owner, 45, start=5)
        many = self._render_query_count(client, world.room)

        # 10x the messages must not mean more queries - the row template reads
        # reactions from a prefetch, not one query per row.
        assert many == few, (few, many)

    def test_reactions_do_not_add_queries_per_row(self, client, world):
        client.login(username="owner", password=TEST_PASSWORD)
        messages = [
            send_message(
                room=world.room, sender=world.owner, body=f"m{i}", client_message_id=f"c{i}"
            ).message
            for i in range(10)
        ]
        before = self._render_query_count(client, world.room)

        for message in messages:
            toggle_reaction(actor=world.owner, message=message, emoji="👍")
            toggle_reaction(actor=world.member, message=message, emoji="🎉")
        after = self._render_query_count(client, world.room)

        assert after == before, (before, after)

    def test_history_fragment_is_constant_queries(self, client, world):
        client.login(username="owner", password=TEST_PASSWORD)
        _seed(world.room, world.owner, 60)

        with CaptureQueriesContext(connection) as first:
            client.get(reverse("history_fragment", args=[world.room.id]))
        with CaptureQueriesContext(connection) as second:
            client.get(reverse("history_fragment", args=[world.room.id]), {"before": 30})
        assert len(first.captured_queries) == len(second.captured_queries)


@pytest.mark.slow
class TestThroughputSample:
    def test_records_a_send_throughput_number(self, world, tmp_path):
        """A timed sample, written as an artifact.

        Not an assertion about absolute speed - hardware varies - but a recorded,
        machine-readable number and a generous ceiling that catches a 10x
        regression. Run with `-m slow` to include it.
        """
        iterations = 200
        started = time.monotonic()
        _seed(world.room, world.owner, iterations)
        elapsed = time.monotonic() - started

        per_message_ms = (elapsed / iterations) * 1000
        artifact = {
            "iterations": iterations,
            "total_seconds": round(elapsed, 3),
            "per_message_ms": round(per_message_ms, 3),
            "engine": connection.vendor,
        }
        (tmp_path / "throughput.json").write_text(json.dumps(artifact), encoding="utf-8")

        # A committed send doing < 50ms of work on dev SQLite leaves comfortable
        # headroom; anything above 50ms means the write path regressed badly.
        assert per_message_ms < 50, artifact
