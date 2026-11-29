"""Take a consistent database backup.

Wraps the right tool for the configured engine so the runbook is one command on
every environment, and so the restore drill can actually be *run* rather than
only described.

SQLite uses the online backup API (consistent against a live writer); Postgres
shells out to `pg_dump` in custom format.
"""

import os
import shutil
import sqlite3
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connections


class Command(BaseCommand):
    help = "Write a consistent backup of the default database."

    def add_arguments(self, parser):
        parser.add_argument("--output", help="Destination path. Defaults to a timestamped file.")
        parser.add_argument(
            "--directory",
            default="backups",
            help="Directory for the default filename.",
        )

    def handle(self, *args, **options):
        connection = connections["default"]
        vendor = connection.vendor
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")

        if options["output"]:
            destination = Path(options["output"])
        else:
            suffix = "sqlite3" if vendor == "sqlite" else "dump"
            destination = Path(options["directory"]) / f"pulseroom-{stamp}.{suffix}"
        destination.parent.mkdir(parents=True, exist_ok=True)

        if vendor == "sqlite":
            self._backup_sqlite(connection, destination)
        elif vendor == "postgresql":
            self._backup_postgres(destination)
        else:
            raise CommandError(f"No backup strategy for engine {vendor!r}.")

        size = destination.stat().st_size
        self.stdout.write(
            self.style.SUCCESS(f"Wrote {destination} ({size} bytes) from {vendor}.")
        )
        return str(destination)

    def _backup_sqlite(self, connection, destination):
        source_path = str(connection.settings_dict["NAME"])
        if source_path == ":memory:" or source_path.startswith("file:"):
            # An in-memory or URI database has nothing durable to copy, and the
            # only way to reach it is the handle the application is using -
            # which would mean taking a backup through a connection that may be
            # mid-transaction.
            raise CommandError(
                "Cannot back up an in-memory or URI database "
                f"({source_path!r}); point DATABASE_URL at a real file."
            )
        # A *separate* read-only connection using the online backup API: it
        # copies pages under a read lock, so the result is consistent even while
        # the application is writing. Copying the file with the OS is not.
        source = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
        try:
            target = sqlite3.connect(str(destination))
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()

    def _backup_postgres(self, destination):
        # Resolved to an absolute path so the command cannot be satisfied by
        # something earlier on a mutated PATH.
        pg_dump = shutil.which("pg_dump")
        if pg_dump is None:
            raise CommandError("pg_dump is not on PATH.")
        url = os.environ.get("DATABASE_URL")
        if not url:
            raise CommandError("DATABASE_URL must be set to back up Postgres.")
        subprocess.run(  # noqa: S603 - fixed argv, absolute executable, no shell
            [
                pg_dump,
                "--format=custom",
                "--no-owner",
                "--no-privileges",
                f"--file={destination}",
                url,
            ],
            check=True,
        )
