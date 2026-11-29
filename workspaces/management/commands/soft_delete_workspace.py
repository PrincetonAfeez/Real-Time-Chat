"""Operator tombstone for a workspace tenant."""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from workspaces.models import Workspace
from workspaces.services import soft_delete_workspace


class Command(BaseCommand):
    help = (
        "Soft-delete a workspace: mark deleted, tombstone rooms, revoke invitations "
        "and API tokens, suspend memberships. Does not erase message history."
    )

    def add_arguments(self, parser):
        parser.add_argument("slug", help="Workspace slug to soft-delete.")
        parser.add_argument(
            "--actor",
            required=True,
            help="Username of the operator (must be an active owner or staff).",
        )

    def handle(self, *args, **options):
        User = get_user_model()
        slug = options["slug"]
        try:
            workspace = Workspace.objects.get(slug=slug)
        except Workspace.DoesNotExist as exc:
            raise CommandError(f"No workspace with slug {slug!r}.") from exc
        try:
            actor = User.objects.get(username=options["actor"])
        except User.DoesNotExist as exc:
            raise CommandError(f"No user named {options['actor']!r}.") from exc

        result = soft_delete_workspace(actor=actor, workspace=workspace)
        self.stdout.write(
            self.style.SUCCESS(
                f"Workspace {result.slug!r} status={result.status}."
            )
        )
