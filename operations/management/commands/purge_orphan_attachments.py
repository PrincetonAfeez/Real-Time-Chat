"""Delete uploads that were never attached to a message.

Uploads land before the send that claims them, so an abandoned composer leaves a
row and a file behind. Without this sweep those grow forever.
"""

from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from messages.models import Attachment


class Command(BaseCommand):
    help = "Delete unclaimed attachments older than the orphan TTL."

    def add_arguments(self, parser):
        parser.add_argument(
            "--hours",
            type=int,
            default=getattr(settings, "ATTACHMENT_ORPHAN_TTL_HOURS", 24),
            help="Minimum age, in hours, before an unclaimed upload is removed.",
        )
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        cutoff = timezone.now() - timedelta(hours=max(1, options["hours"]))
        orphan_ids = list(
            Attachment.objects.filter(message__isnull=True, created_at__lt=cutoff).values_list(
                "pk", flat=True
            )
        )

        count = len(orphan_ids)
        if options["dry_run"]:
            self.stdout.write(self.style.SUCCESS(f"Would delete {count} orphan attachment(s)."))
            return

        removed = 0
        for attachment_id in orphan_ids:
            with transaction.atomic():
                attachment = (
                    Attachment.objects.select_for_update()
                    .filter(pk=attachment_id, message__isnull=True)
                    .first()
                )
                if attachment is None:
                    # Claimed (or deleted) between the listing and the lock.
                    continue
                # Delete the blob first: a row without a file is recoverable noise, a
                # file without a row is unreachable garbage.
                attachment.file.delete(save=False)
                attachment.delete()
                removed += 1

        self.stdout.write(self.style.SUCCESS(f"Deleted {removed} orphan attachment(s)."))
