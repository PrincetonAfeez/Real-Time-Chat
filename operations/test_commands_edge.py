"""Edge branches in operational management commands."""

from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from messages.attachments import create_attachment
from messages.models import Attachment
from operations.management.commands.restore_drill import (
    COUNT_MESSAGES,
    COUNT_ROOMS,
    DRIFTED_ROOMS,
    DUPLICATE_SEQS,
)
from operations.management.commands.restore_drill import Command as RestoreDrill
from operations.tests import png
from rooms.models import RoomMembership

pytestmark = pytest.mark.django_db


def _patch_default_connection(monkeypatch, mod, *, vendor, settings_dict=None):
    """Replace module-level `connections` so `connections['default']` is a stub.

    Patching ``__getitem__`` on the live ConnectionHandler does not work: special
    methods are resolved on the type, not the instance.
    """
    fake = MagicMock()
    fake.vendor = vendor
    fake.settings_dict = settings_dict or {"NAME": "db"}
    monkeypatch.setattr(mod, "connections", {"default": fake})
    return fake


# --- backup_database --------------------------------------------------------------


class TestBackupDatabaseEdges:
    def test_rejects_in_memory_sqlite(self, monkeypatch, tmp_path):
        from operations.management.commands import backup_database as mod

        _patch_default_connection(
            monkeypatch, mod, vendor="sqlite", settings_dict={"NAME": ":memory:"}
        )

        with pytest.raises(CommandError, match="in-memory or URI"):
            call_command("backup_database", "--output", str(tmp_path / "x.sqlite3"))

    def test_rejects_uri_sqlite(self, monkeypatch, tmp_path):
        from operations.management.commands import backup_database as mod

        _patch_default_connection(
            monkeypatch,
            mod,
            vendor="sqlite",
            settings_dict={"NAME": "file:memdb1?mode=memory"},
        )

        with pytest.raises(CommandError, match="in-memory or URI"):
            call_command("backup_database", "--output", str(tmp_path / "x.sqlite3"))

    def test_rejects_unsupported_engine(self, monkeypatch, tmp_path):
        from operations.management.commands import backup_database as mod

        _patch_default_connection(monkeypatch, mod, vendor="mysql")

        with pytest.raises(CommandError, match="No backup strategy"):
            call_command("backup_database", "--output", str(tmp_path / "x.dump"))

    def test_postgres_requires_pg_dump(self, monkeypatch, tmp_path):
        from operations.management.commands import backup_database as mod

        _patch_default_connection(monkeypatch, mod, vendor="postgresql")
        monkeypatch.setattr(mod.shutil, "which", lambda name: None)

        with pytest.raises(CommandError, match="pg_dump is not on PATH"):
            call_command("backup_database", "--output", str(tmp_path / "x.dump"))

    def test_postgres_requires_database_url(self, monkeypatch, tmp_path):
        from operations.management.commands import backup_database as mod

        _patch_default_connection(monkeypatch, mod, vendor="postgresql")
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/pg_dump")
        monkeypatch.delenv("DATABASE_URL", raising=False)

        with pytest.raises(CommandError, match="DATABASE_URL"):
            call_command("backup_database", "--output", str(tmp_path / "x.dump"))

    def test_postgres_runs_pg_dump(self, monkeypatch, tmp_path):
        from operations.management.commands import backup_database as mod

        _patch_default_connection(monkeypatch, mod, vendor="postgresql")
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/pg_dump")
        monkeypatch.setenv("DATABASE_URL", "postgres://u:p@localhost/db")

        target = tmp_path / "x.dump"

        def fake_run(argv, check):
            Path(argv[4].removeprefix("--file=")).write_bytes(b"pg-dump-bytes")

        monkeypatch.setattr(mod.subprocess, "run", fake_run)

        out = StringIO()
        call_command("backup_database", "--output", str(target), stdout=out)
        assert target.exists()
        assert "postgresql" in out.getvalue()


# --- restore_drill ----------------------------------------------------------------


class TestRestoreDrillEdges:
    def test_rejects_unsupported_engine(self, monkeypatch, tmp_path):
        from operations.management.commands import restore_drill as mod

        backup = tmp_path / "b.dump"
        backup.write_bytes(b"x")
        _patch_default_connection(monkeypatch, mod, vendor="mysql")

        with pytest.raises(CommandError, match="No restore strategy"):
            call_command("restore_drill", str(backup))

    def test_postgres_requires_target_url(self, monkeypatch, tmp_path):
        from operations.management.commands import restore_drill as mod

        backup = tmp_path / "b.dump"
        backup.write_bytes(b"x")
        _patch_default_connection(monkeypatch, mod, vendor="postgresql")

        with pytest.raises(CommandError, match="--target-url"):
            call_command("restore_drill", str(backup))

    def test_postgres_requires_pg_restore(self, monkeypatch, tmp_path):
        from operations.management.commands import restore_drill as mod

        backup = tmp_path / "b.dump"
        backup.write_bytes(b"x")
        _patch_default_connection(monkeypatch, mod, vendor="postgresql")
        monkeypatch.setattr(mod.shutil, "which", lambda name: None)

        with pytest.raises(CommandError, match="pg_restore is not on PATH"):
            call_command("restore_drill", str(backup), "--target-url", "postgres://scratch")

    def test_postgres_restore_failure_is_reported(self, monkeypatch, tmp_path):
        from operations.management.commands import restore_drill as mod

        backup = tmp_path / "b.dump"
        backup.write_bytes(b"x")
        _patch_default_connection(monkeypatch, mod, vendor="postgresql")
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/pg_restore")

        result = MagicMock(returncode=1, stderr="bad dump\n")
        monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: result)

        with pytest.raises(CommandError, match="invariant failure"):
            call_command(
                "restore_drill",
                str(backup),
                "--target-url",
                "postgres://scratch",
                stdout=StringIO(),
                stderr=StringIO(),
            )

    def test_postgres_happy_path_verifies(self, monkeypatch, tmp_path):
        from operations.management.commands import restore_drill as mod

        backup = tmp_path / "b.dump"
        backup.write_bytes(b"x")
        _patch_default_connection(monkeypatch, mod, vendor="postgresql")
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/pg_restore")
        monkeypatch.setattr(
            mod.subprocess, "run", lambda *a, **k: MagicMock(returncode=0, stderr="")
        )

        class FakeCursor:
            def execute(self, sql):
                self._sql = sql

            def fetchone(self):
                return (0,)

            def fetchall(self):
                return []

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class FakeConn:
            def cursor(self):
                return FakeCursor()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        fake_psycopg = MagicMock()
        fake_psycopg.connect.return_value = FakeConn()
        monkeypatch.setitem(__import__("sys").modules, "psycopg", fake_psycopg)

        out = StringIO()
        call_command(
            "restore_drill",
            str(backup),
            "--target-url",
            "postgres://scratch",
            stdout=out,
        )
        assert "Restore verified" in out.getvalue()

    def test_verify_flags_corrupt_integrity_and_duplicate_seqs(self):
        cmd = RestoreDrill()

        def execute(sql):
            result = MagicMock()
            if sql == COUNT_ROOMS or sql == COUNT_MESSAGES:
                result.fetchone.return_value = (1,)
                result.fetchall.return_value = []
            elif sql == DRIFTED_ROOMS:
                result.fetchall.return_value = []
            elif sql == DUPLICATE_SEQS:
                result.fetchall.return_value = [(9, 1, 2)]
            else:
                result.fetchone.return_value = (0,)
                result.fetchall.return_value = []
            return result

        report = cmd._verify(execute, integrity="wrong page size")
        assert any("corrupt" in p for p in report["problems"])
        assert any("appears 2 times" in p for p in report["problems"])


# --- erase_user -------------------------------------------------------------------


class TestEraseUserEdges:
    def test_inactive_successor_is_rejected(self, world):
        world.admin.is_active = False
        world.admin.save(update_fields=["is_active"])
        with pytest.raises(CommandError, match="No active successor"):
            call_command(
                "erase_user",
                "owner",
                "--yes",
                "--successor",
                "wsadmin",
                stdout=StringIO(),
            )

    def test_successor_must_be_a_different_user(self, world):
        with pytest.raises(CommandError, match="different user"):
            call_command(
                "erase_user",
                "owner",
                "--yes",
                "--successor",
                "owner",
                stdout=StringIO(),
            )

    def test_successor_existing_room_membership_is_promoted(self, world):
        # member already participates in the room; erasure must promote, not create.
        assert (
            RoomMembership.objects.get(room=world.room, user=world.member).role
            == RoomMembership.Role.PARTICIPANT
        )
        call_command(
            "erase_user",
            "owner",
            "--yes",
            "--successor",
            "member",
            stdout=StringIO(),
        )
        assert (
            RoomMembership.objects.get(room=world.room, user=world.member).role
            == RoomMembership.Role.OWNER
        )


# --- purge_orphan_attachments -----------------------------------------------------


class TestPurgeOrphanAttachmentsRace:
    def test_skips_rows_claimed_between_list_and_lock(self, world, monkeypatch):
        create_attachment(uploader=world.member, room=world.room, upload=png())
        Attachment.objects.update(created_at=timezone.now() - timedelta(days=3))

        class EmptyLockQS:
            def filter(self, **kwargs):
                return self

            def first(self):
                return None

        monkeypatch.setattr(
            Attachment.objects, "select_for_update", lambda *a, **k: EmptyLockQS()
        )
        call_command("purge_orphan_attachments", stdout=StringIO())
        assert Attachment.objects.count() == 1


# --- verify_integrity -------------------------------------------------------------


class TestVerifyIntegrityDuplicates:
    def test_detects_duplicate_commit_seqs(self, world, monkeypatch):
        from operations.management.commands import verify_integrity as mod

        class FakeValues:
            def annotate(self, **kwargs):
                return self

            def filter(self, **kwargs):
                return [{"room_id": world.room.id, "commit_seq": 1, "count": 2}]

        monkeypatch.setattr(mod.Message.objects, "values", lambda *a, **k: FakeValues())

        stderr = StringIO()
        with pytest.raises(SystemExit):
            call_command("verify_integrity", stdout=StringIO(), stderr=stderr)
        assert "used 2 times" in stderr.getvalue()
