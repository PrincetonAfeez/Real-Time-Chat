"""Enforce per-workspace message retention.

Retention *redacts* rather than deletes rows: the commit sequence is the room's
total order, and removing rows from the middle of it would break every delivery
cursor and every "catch me up from seq N" replay. Bodies, attachments, edit
history, and reactions go; the numbered tombstone stays.

Each redaction advances ``room_state_seq`` under the room write lock and
broadcasts so live clients (and reconnect replay) reconcile the tombstone.
"""

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from messages.models import Message
from messages.services import redact_messages
from operations import audit
from operations.models import AuditEvent
from workspaces.models import Workspace

BATCH_SIZE = 500


class Command(BaseCommand):
    help = "Redact messages older than each workspace's retention window."

    def add_arguments(self, parser):
        parser.add_argument("--workspace", help="Limit to one workspace slug.")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be redacted without changing anything.",
        )

    def handle(self, *args, **options):
        workspaces = Workspace.objects.exclude(message_retention_days=0)
        if options["workspace"]:
            workspaces = workspaces.filter(slug=options["workspace"])
            if not workspaces.exists():
                raise CommandError(f"No workspace with retention configured: {options['workspace']}")

        total = 0
        for workspace in workspaces:
            cutoff = timezone.now() - timedelta(days=workspace.message_retention_days)
            expired = Message.objects.filter(
                workspace=workspace,
                created_at__lt=cutoff,
            ).exclude(status=Message.Status.DELETED)

            count = expired.count()
            if not count:
                continue
            self.stdout.write(
                f"{workspace.slug}: {count} message(s) older than "
                f"{workspace.message_retention_days} days"
            )
            if options["dry_run"]:
                total += count
                continue

            ids = list(expired.values_list("pk", flat=True))
            for start in range(0, len(ids), BATCH_SIZE):
                redact_messages(message_ids=ids[start : start + BATCH_SIZE])
            total += count
            audit.record(
                action=AuditEvent.Action.RETENTION_APPLIED,
                workspace=workspace,
                target=workspace,
                target_label=workspace.name,
                metadata={"redacted": count, "retention_days": workspace.message_retention_days},
            )

        verb = "would redact" if options["dry_run"] else "redacted"
        self.stdout.write(self.style.SUCCESS(f"Retention {verb} {total} message(s)."))
