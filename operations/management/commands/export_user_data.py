"""Data-subject access request: export of personal data held for one account.

Written as a command rather than a self-service button on purpose - a DSAR is an
identity-verified process, and the runbook in
`docs/policies/data-subject-requests.md` is what gates it.

Coverage is enumerated below; secrets (token digests, MFA secrets, session keys)
are never exported in recoverable form.
"""

import json
import sys

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from messages.models import (
    Attachment,
    DeliveryCursor,
    LastRead,
    Message,
    MessageEdit,
    MessageReaction,
    Notification,
)
from operations.models import ApiToken, AuditEvent, MfaDevice
from rooms.models import RoomMembership
from workspaces.models import WorkspaceMembership


class Command(BaseCommand):
    help = "Export personal data associated with one user account as JSON."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument("--output", help="File to write. Defaults to stdout.")

    def handle(self, *args, **options):
        User = get_user_model()
        user = User.objects.filter(username=options["username"]).first()
        if user is None:
            raise CommandError(f"No user named {options['username']!r}.")

        payload = {
            "account": {
                "username": user.get_username(),
                "email": user.email,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "is_active": user.is_active,
                "date_joined": user.date_joined,
                "last_login": user.last_login,
            },
            "workspaces": [
                {
                    "workspace": membership.workspace.name,
                    "role": membership.role,
                    "status": membership.status,
                    "joined": membership.created_at,
                }
                for membership in WorkspaceMembership.objects.filter(
                    user=user
                ).select_related("workspace")
            ],
            "rooms": [
                {
                    "room": membership.room.name,
                    "role": membership.role,
                    "pinned": membership.pinned,
                    "muted_until": membership.muted_until,
                }
                for membership in RoomMembership.objects.filter(user=user).select_related("room")
            ],
            "messages": [
                {
                    "room": message.room.name,
                    "commit_seq": message.commit_seq,
                    "body": "" if message.is_tombstone else message.body,
                    "status": message.status,
                    "created_at": message.created_at,
                }
                for message in Message.objects.filter(sender=user).select_related("room")
            ],
            "message_edits": [
                {
                    "message_id": edit.message_id,
                    "previous_body": edit.previous_body,
                    "new_body": edit.new_body,
                    "created_at": edit.created_at,
                }
                for edit in MessageEdit.objects.filter(actor=user).order_by("created_at")
            ],
            "reactions": [
                {"message_id": reaction.message_id, "emoji": reaction.emoji}
                for reaction in MessageReaction.objects.filter(user=user)
            ],
            "attachments": [
                {
                    "name": attachment.original_name,
                    "size_bytes": attachment.size_bytes,
                    "room": attachment.room.name,
                    "created_at": attachment.created_at,
                }
                for attachment in Attachment.objects.filter(uploaded_by=user).select_related("room")
            ],
            "notifications": [
                {"kind": item.kind, "room": item.room.name, "created_at": item.created_at}
                for item in Notification.objects.filter(user=user).select_related("room")
            ],
            "api_tokens": [
                {
                    "name": token.name,
                    "prefix": token.prefix,
                    "scope": token.scope,
                    "created_at": token.created_at,
                    "revoked_at": token.revoked_at,
                    "last_used_at": token.last_used_at,
                }
                for token in ApiToken.objects.filter(owner=user)
            ],
            "mfa": {
                "enrolled": MfaDevice.objects.filter(user=user, confirmed_at__isnull=False).exists(),
                "pending": MfaDevice.objects.filter(user=user, confirmed_at__isnull=True).exists(),
            },
            "audit_events": [
                {
                    "action": event.action,
                    "workspace": event.workspace.name if event.workspace_id else None,
                    "target_label": event.target_label,
                    "created_at": event.created_at,
                }
                for event in AuditEvent.objects.filter(actor=user).select_related("workspace")[:500]
            ],
            "read_state": {
                "last_read": [
                    {"room": row.room.name, "last_read_seq": row.last_read_seq}
                    for row in LastRead.objects.filter(user=user).select_related("room")
                ],
                "delivery_cursors": DeliveryCursor.objects.filter(user=user).count(),
            },
            "excluded": [
                "password hashes",
                "API token secrets (only metadata/prefix)",
                "MFA TOTP secrets and recovery codes",
                "session keys",
                "other people's messages that merely mention this person",
            ],
        }

        text = json.dumps(payload, indent=2, default=str)
        if options["output"]:
            with open(options["output"], "w", encoding="utf-8") as handle:
                handle.write(text)
            self.stdout.write(self.style.SUCCESS(f"Wrote {options['output']}."))
        else:
            sys.stdout.write(text + "\n")
