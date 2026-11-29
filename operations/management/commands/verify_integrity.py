"""Assert the invariants the realtime protocol depends on.

Run in CI and after any restore: a room whose ``last_commit_seq`` has drifted
below its messages will hand out duplicate sequence numbers on the next send.
"""

from django.core.management.base import BaseCommand
from django.db.models import Count, Max, Min

from messages.models import Message
from rooms.models import Room


class Command(BaseCommand):
    help = "Verify per-room sequence invariants."

    def add_arguments(self, parser):
        parser.add_argument(
            "--repair",
            action="store_true",
            help="Raise room counters to at least the observed maximum.",
        )

    def handle(self, *args, **options):
        problems = 0

        for room in Room.objects.all().iterator():
            observed = Message.objects.filter(room=room).aggregate(
                max_commit=Max("commit_seq"),
                min_commit=Min("commit_seq"),
                max_state=Max("room_state_seq"),
                total=Count("id"),
            )
            max_commit = observed["max_commit"] or 0
            min_commit = observed["min_commit"] or 0
            max_state = observed["max_state"] or 0

            if room.last_commit_seq < max_commit or room.state_seq < max_state:
                problems += 1
                self.stderr.write(
                    f"room {room.id} ({room.name}): counters behind data "
                    f"(last_commit_seq={room.last_commit_seq} < {max_commit} or "
                    f"state_seq={room.state_seq} < {max_state})"
                )
                if options["repair"]:
                    room.last_commit_seq = max(room.last_commit_seq, max_commit)
                    room.state_seq = max(room.state_seq, max_state)
                    room.save(update_fields=["last_commit_seq", "state_seq"])
                    self.stdout.write(self.style.WARNING(f"  repaired room {room.id}"))

            if observed["total"]:
                # Gap-free commit_seq is a protocol invariant. Soft-delete and
                # retention keep tombstones, so total must equal max_commit when
                # numbering starts at 1 with no holes.
                if min_commit != 1:
                    problems += 1
                    self.stderr.write(
                        f"room {room.id}: min commit_seq is {min_commit}, expected 1"
                    )
                if max_commit != observed["total"]:
                    problems += 1
                    self.stderr.write(
                        f"room {room.id}: {observed['total']} messages but max commit_seq "
                        f"{max_commit} (sequence has gaps)"
                    )

        duplicates = (
            Message.objects.values("room_id", "commit_seq")
            .annotate(count=Count("id"))
            .filter(count__gt=1)
        )
        for row in duplicates:
            problems += 1
            self.stderr.write(
                f"room {row['room_id']}: commit_seq {row['commit_seq']} used {row['count']} times"
            )

        if problems:
            self.stderr.write(self.style.ERROR(f"{problems} integrity problem(s) found."))
            raise SystemExit(1)
        self.stdout.write(self.style.SUCCESS("All room sequence invariants hold."))
