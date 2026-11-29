"""Drop delivery cursors for sessions that stopped reconnecting."""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from messages.services import purge_stale_delivery_cursors


class Command(BaseCommand):
    help = "Delete delivery cursors untouched for longer than the retention window."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=settings.DELIVERY_CURSOR_RETENTION_DAYS,
            help="Retention window in days.",
        )

    def handle(self, *args, **options):
        days = options["days"]
        if days < 1:
            raise CommandError("--days must be at least 1.")
        deleted = purge_stale_delivery_cursors(older_than_days=days)
        self.stdout.write(self.style.SUCCESS(f"Deleted {deleted} stale delivery cursor rows."))
