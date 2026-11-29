"""Export a workspace as newline-delimited JSON.

NDJSON rather than one big array: a workspace with millions of messages must be
exportable without holding the whole thing in memory, on either end.
"""

import json
import sys

from django.core.management.base import BaseCommand, CommandError

from messages.models import Message
from operations import audit
from operations.models import AuditEvent
from rooms.models import Room, RoomMembership
from workspaces.models import Workspace, WorkspaceMembership


class Command(BaseCommand):
    help = "Export one workspace's rooms, members, and messages as NDJSON."

    def add_arguments(self, parser):
        parser.add_argument("slug", help="Workspace slug to export.")
        parser.add_argument("--output", help="File to write. Defaults to stdout.")
        parser.add_argument(
            "--include-bodies",
            action="store_true",
            help="Include message bodies (off by default so metadata exports stay low-risk).",
        )

    def handle(self, *args, **options):
        workspace = Workspace.objects.filter(slug=options["slug"]).first()
        if workspace is None:
            raise CommandError(f"No workspace with slug {options['slug']!r}.")

        stream = open(options["output"], "w", encoding="utf-8") if options["output"] else sys.stdout
        include_bodies = options["include_bodies"]
        written = 0

        def emit(kind, payload):
            # The record kind is written last so a payload field can never
            # shadow it - a room's own "type" once silently overwrote it, which
            # made every room record unparseable by kind.
            nonlocal written
            stream.write(json.dumps({**payload, "type": kind}, default=str) + "\n")
            written += 1

        try:
            emit(
                "workspace",
                {
                    "id": workspace.id,
                    "name": workspace.name,
                    "slug": workspace.slug,
                    "status": workspace.status,
                    "retention_days": workspace.message_retention_days,
                    "created_at": workspace.created_at,
                },
            )

            for membership in (
                WorkspaceMembership.objects.filter(workspace=workspace)
                .select_related("user")
                .iterator()
            ):
                emit(
                    "workspace_member",
                    {
                        "user": membership.user.get_username(),
                        "role": membership.role,
                        "status": membership.status,
                    },
                )

            for room in Room.objects.filter(workspace=workspace).iterator():
                emit(
                    "room",
                    {
                        "id": room.id,
                        "name": room.name,
                        "slug": room.slug,
                        "room_type": room.room_type,
                        "state": room.state,
                        "last_commit_seq": room.last_commit_seq,
                    },
                )

            for membership in (
                RoomMembership.objects.filter(room__workspace=workspace)
                .select_related("user", "room")
                .iterator()
            ):
                emit(
                    "room_member",
                    {
                        "room_id": membership.room_id,
                        "user": membership.user.get_username(),
                        "role": membership.role,
                    },
                )

            messages = (
                Message.objects.filter(workspace=workspace)
                .select_related("sender")
                .prefetch_related("attachments")
                .order_by("room_id", "commit_seq")
            )
            for message in messages.iterator(chunk_size=500):
                payload = {
                    "id": message.id,
                    "room_id": message.room_id,
                    "parent_id": message.parent_id,
                    "sender": message.sender.get_username(),
                    "commit_seq": message.commit_seq,
                    "status": message.status,
                    "created_at": message.created_at,
                    "attachments": [
                        {"name": item.original_name, "size_bytes": item.size_bytes}
                        for item in message.attachments.all()
                    ],
                }
                if include_bodies and not message.is_tombstone:
                    payload["body"] = message.body
                emit("message", payload)
        finally:
            if options["output"]:
                stream.close()

        audit.record(
            action=AuditEvent.Action.DATA_EXPORTED,
            workspace=workspace,
            target=workspace,
            target_label=workspace.name,
            metadata={"records": written, "include_bodies": include_bodies},
        )
        self.stderr.write(self.style.SUCCESS(f"Exported {written} record(s)."))
