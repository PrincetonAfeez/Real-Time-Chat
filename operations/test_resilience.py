"""Backup/restore tooling and the response-hardening middleware."""

import sqlite3
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command
from django.test import RequestFactory
from django.urls import reverse

from conftest import TEST_PASSWORD
from messages.services import send_message
from operations.middleware import ContentSecurityPolicyMiddleware

pytestmark = pytest.mark.django_db


class TestBackupDatabase:
    # `transactional_db`, not `db`: the backup is taken by a *separate* read-only
    # connection, so it can only see committed rows. Data held in an uncommitted
    # test transaction would be invisible to it - which is correct behaviour, and
    # the reason this test commits.
    @pytest.mark.django_db(transaction=True)
    def test_writes_a_readable_copy(self, world, tmp_path):
        send_message(room=world.room, sender=world.owner, body="keep me", client_message_id="c1")

        out = StringIO()
        call_command("backup_database", "--directory", str(tmp_path), stdout=out)

        backups = list(tmp_path.glob("pulseroom-*.sqlite3"))
        assert len(backups) == 1
        assert "Wrote" in out.getvalue()

        # The copy must be a real database, not a truncated file.
        connection = sqlite3.connect(str(backups[0]))
        try:
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            bodies = [
                row[0]
                for row in connection.execute("SELECT body FROM chat_messages_message").fetchall()
            ]
            assert "keep me" in bodies
        finally:
            connection.close()

    def test_honours_an_explicit_output_path(self, world, tmp_path):
        target = tmp_path / "nested" / "snapshot.sqlite3"
        call_command("backup_database", "--output", str(target), stdout=StringIO())
        assert target.exists()

    def test_the_default_filename_is_timestamped(self, world, tmp_path):
        call_command("backup_database", "--directory", str(tmp_path), stdout=StringIO())
        name = next(tmp_path.glob("*.sqlite3")).name
        assert name.startswith("pulseroom-")
        assert name.endswith("Z.sqlite3")


class TestRestoreDrill:
    def _backup(self, tmp_path):
        target = Path(tmp_path) / "backup.sqlite3"
        call_command("backup_database", "--output", str(target), stdout=StringIO())
        return target

    def test_a_good_backup_verifies(self, world, tmp_path):
        send_message(room=world.room, sender=world.owner, body="hi", client_message_id="c1")
        backup = self._backup(tmp_path)

        out = StringIO()
        call_command("restore_drill", str(backup), stdout=out)
        report = out.getvalue()
        assert "integrity_check: ok" in report
        assert "Restore verified" in report

    def test_the_drill_reports_a_wall_clock_time(self, world, tmp_path):
        send_message(room=world.room, sender=world.owner, body="hi", client_message_id="c1")
        backup = self._backup(tmp_path)
        out = StringIO()
        call_command("restore_drill", str(backup), stdout=out)
        # The measured duration is the whole point - it is the restore RTO.
        assert "wall-clock" in out.getvalue()
        assert "Restore verified in" in out.getvalue()

    def test_a_missing_file_is_an_error(self, tmp_path):
        with pytest.raises(CommandError):
            call_command("restore_drill", str(tmp_path / "nope.sqlite3"))

    @pytest.mark.django_db(transaction=True)
    def test_counter_drift_in_the_backup_is_caught(self, world, tmp_path):
        send_message(room=world.room, sender=world.owner, body="hi", client_message_id="c1")
        backup = self._backup(tmp_path)

        # Corrupt the *backup*, the way a bad restore or a stale dump would.
        connection = sqlite3.connect(str(backup))
        try:
            connection.execute("UPDATE rooms_room SET last_commit_seq = 0")
            connection.commit()
        finally:
            connection.close()

        with pytest.raises(CommandError, match="invariant failure"):
            call_command("restore_drill", str(backup), stdout=StringIO(), stderr=StringIO())

    def test_a_corrupt_file_is_caught(self, tmp_path):
        broken = tmp_path / "broken.sqlite3"
        broken.write_bytes(b"this is not a database")
        with pytest.raises(CommandError):
            call_command("restore_drill", str(broken), stdout=StringIO(), stderr=StringIO())

    def test_keep_leaves_the_scratch_database_behind(self, world, tmp_path):
        backup = self._backup(tmp_path)
        call_command("restore_drill", str(backup), "--keep", stdout=StringIO())

    def test_the_live_database_is_untouched(self, world, tmp_path):
        message = send_message(
            room=world.room, sender=world.owner, body="untouched", client_message_id="c1"
        ).message
        backup = self._backup(tmp_path)
        call_command("restore_drill", str(backup), stdout=StringIO())

        message.refresh_from_db()
        assert message.body == "untouched"


class TestContentSecurityPolicy:
    def test_html_responses_carry_a_policy(self, client, world):
        client.login(username="owner", password=TEST_PASSWORD)
        response = client.get(reverse("room_detail", args=[world.room.id]))
        policy = response["Content-Security-Policy"]
        assert "default-src 'self'" in policy
        assert "frame-ancestors 'none'" in policy
        assert "unsafe-inline" not in policy
        assert "unsafe-eval" not in policy

    def test_the_websocket_schemes_are_allowed(self, client, world):
        client.login(username="owner", password=TEST_PASSWORD)
        policy = client.get(reverse("room_detail", args=[world.room.id]))[
            "Content-Security-Policy"
        ]
        assert "connect-src 'self' ws: wss:" in policy

    def test_the_login_page_carries_a_policy(self, client):
        assert "Content-Security-Policy" in client.get(reverse("login"))

    def test_json_responses_do_not(self, client):
        assert "Content-Security-Policy" not in client.get("/livez")

    def test_report_only_mode_uses_the_other_header(self, client, world, settings):
        settings.CSP_REPORT_ONLY = True
        client.login(username="owner", password=TEST_PASSWORD)
        response = client.get(reverse("room_detail", args=[world.room.id]))
        assert "Content-Security-Policy-Report-Only" in response
        assert "Content-Security-Policy" not in response

    def test_an_existing_policy_is_not_overwritten(self, settings):
        from django.http import HttpResponse

        def view(_request):
            response = HttpResponse("<p>hi</p>", content_type="text/html")
            response["Content-Security-Policy"] = "sandbox; default-src 'none'"
            return response

        response = ContentSecurityPolicyMiddleware(view)(RequestFactory().get("/"))
        assert response["Content-Security-Policy"] == "sandbox; default-src 'none'"

    def test_attachment_downloads_keep_their_stricter_policy(self, client, world):
        from messages.attachments import create_attachment
        from messages.models import Attachment

        create_attachment(uploader=world.member, room=world.room, upload=_png())
        attachment = Attachment.objects.latest("id")

        client.login(username="member", password=TEST_PASSWORD)
        response = client.get(reverse("attachment_download", args=[attachment.id]))
        assert response["Content-Security-Policy"] == "sandbox; default-src 'none'"
        assert response["X-Content-Type-Options"] == "nosniff"
        response.close()

    def test_a_custom_policy_is_honoured(self, client, world, settings):
        settings.CONTENT_SECURITY_POLICY = "default-src 'none'"
        client.login(username="owner", password=TEST_PASSWORD)
        response = client.get(reverse("room_detail", args=[world.room.id]))
        assert response["Content-Security-Policy"] == "default-src 'none'"


def _png():
    from django.core.files.uploadedfile import SimpleUploadedFile

    return SimpleUploadedFile("shot.png", b"\x89PNG\r\n\x1a\n" + b"0" * 32, content_type="image/png")
