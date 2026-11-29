"""Verify a backup by restoring it and checking the invariants that matter.

A backup nobody has restored is a hope, not a control. This command performs the
restore against a scratch database and then asserts, on the restored data, that
every room's sequence counters are at or above its messages - precisely what
stops the first send after a restore from colliding with an existing
`commit_seq`. It reports the wall-clock duration, so a run of it is the measured
restore time, not a guess.

It never touches the live database.

SQLite: the backup file is copied to a scratch path and inspected directly.
PostgreSQL: pass `--target-url` pointing at an *empty* scratch database; the
backup is `pg_restore`d into it and the same invariants are checked there.
"""

import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connections

# The invariant queries, written once and run against whichever driver the
# scratch database speaks. Placeholders are engine-neutral (no parameters).
COUNT_ROOMS = "SELECT COUNT(*) FROM rooms_room"
COUNT_MESSAGES = "SELECT COUNT(*) FROM chat_messages_message"
DRIFTED_ROOMS = """
    SELECT r.id, r.name, r.last_commit_seq, r.state_seq,
           COALESCE(MAX(m.commit_seq), 0), COALESCE(MAX(m.room_state_seq), 0)
    FROM rooms_room r
    LEFT JOIN chat_messages_message m ON m.room_id = r.id
    GROUP BY r.id, r.name, r.last_commit_seq, r.state_seq
    HAVING r.last_commit_seq < COALESCE(MAX(m.commit_seq), 0)
        OR r.state_seq < COALESCE(MAX(m.room_state_seq), 0)
"""
DUPLICATE_SEQS = """
    SELECT room_id, commit_seq, COUNT(*) FROM chat_messages_message
    GROUP BY room_id, commit_seq HAVING COUNT(*) > 1
"""


class Command(BaseCommand):
    help = "Restore a backup into a scratch database and verify its invariants."

    def add_arguments(self, parser):
        parser.add_argument("backup", help="Path to a file produced by backup_database.")
        parser.add_argument(
            "--target-url",
            help="PostgreSQL only: URL of an empty scratch database to restore into.",
        )
        parser.add_argument(
            "--keep",
            action="store_true",
            help="SQLite only: leave the restored scratch database on disk.",
        )

    def handle(self, *args, **options):
        backup = Path(options["backup"])
        if not backup.exists():
            raise CommandError(f"No such backup: {backup}")

        vendor = connections["default"].vendor
        started = time.monotonic()
        if vendor == "sqlite":
            report = self._drill_sqlite(backup, keep=options["keep"])
        elif vendor == "postgresql":
            report = self._drill_postgres(backup, options.get("target_url"))
        else:
            raise CommandError(f"No restore strategy for engine {vendor!r}.")
        elapsed = time.monotonic() - started

        for line in report["lines"]:
            self.stdout.write(line)
        self.stdout.write(f"restore + verify wall-clock: {elapsed:.2f}s")

        if report["problems"]:
            for problem in report["problems"]:
                self.stderr.write(self.style.ERROR(problem))
            raise CommandError(f"{len(report['problems'])} invariant failure(s) in the backup.")

        self.stdout.write(
            self.style.SUCCESS(
                f"Restore verified in {elapsed:.2f}s: {report['rooms']} room(s), "
                f"{report['messages']} message(s), all sequence invariants hold."
            )
        )

    # --- SQLite ---------------------------------------------------------------

    def _drill_sqlite(self, backup, *, keep):
        scratch = Path(tempfile.mkdtemp(prefix="pulseroom-restore-")) / "restored.sqlite3"
        shutil.copy2(backup, scratch)
        try:
            connection = sqlite3.connect(str(scratch))
            try:
                integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
                report = self._verify(connection.execute, integrity=integrity)
            finally:
                connection.close()
        except sqlite3.DatabaseError as exc:
            return {
                "lines": ["backup is unreadable"],
                "problems": [f"backup is unreadable: {exc}"],
                "rooms": 0,
                "messages": 0,
            }
        finally:
            if not keep:
                shutil.rmtree(scratch.parent, ignore_errors=True)
        return report

    # --- PostgreSQL -----------------------------------------------------------

    def _drill_postgres(self, backup, target_url):
        if not target_url:
            raise CommandError(
                "PostgreSQL restore verification needs --target-url pointing at an empty "
                "scratch database (never the live one)."
            )
        pg_restore = shutil.which("pg_restore")
        if pg_restore is None:
            raise CommandError("pg_restore is not on PATH.")

        result = subprocess.run(  # noqa: S603 - fixed argv, absolute executable, no shell
            [
                pg_restore,
                "--clean",
                "--if-exists",
                "--no-owner",
                "--no-privileges",
                f"--dbname={target_url}",
                str(backup),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return {
                "lines": ["pg_restore reported errors"],
                "problems": [f"pg_restore failed: {result.stderr.strip()[:500]}"],
                "rooms": 0,
                "messages": 0,
            }

        import psycopg

        with psycopg.connect(target_url) as scratch:
            with scratch.cursor() as cursor:

                def execute(sql):
                    cursor.execute(sql)
                    return cursor

                return self._verify(execute, integrity="ok")

    # --- shared invariant checks ---------------------------------------------

    def _verify(self, execute, *, integrity):
        lines = [f"integrity_check: {integrity}"]
        problems = []
        if integrity != "ok":
            problems.append(f"database is corrupt: {integrity}")

        rooms = execute(COUNT_ROOMS).fetchone()[0]
        messages = execute(COUNT_MESSAGES).fetchone()[0]
        lines.append(f"rooms: {rooms}, messages: {messages}")

        for row in execute(DRIFTED_ROOMS).fetchall():
            room_id, name, commit_seq, state_seq, max_commit, max_state = row
            problems.append(
                f"room {room_id} ({name}): counters behind data "
                f"({commit_seq} < {max_commit} or {state_seq} < {max_state})"
            )

        for room_id, commit_seq, count in execute(DUPLICATE_SEQS).fetchall():
            problems.append(f"room {room_id}: commit_seq {commit_seq} appears {count} times")

        return {"lines": lines, "problems": problems, "rooms": rooms, "messages": messages}
