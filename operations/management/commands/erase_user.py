"""Right-to-erasure: anonymise a person without tearing holes in the room log.

A chat room is a shared record. Hard-deleting a member's rows would renumber
nothing but *would* leave every other participant reading a conversation with
gaps and dangling replies. Default erasure deactivates the account, destroys
uploads, purges edit history and reactions, and replaces identity with a stable
pseudonym — while live message bodies remain as shared-record text until
``--purge-messages`` tombstones them (with state_seq + broadcast).

Sole workspace/room ownership must be transferred via ``--successor`` before
erasure; otherwise the tenant would be left unrecoverable.
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from messages.models import (
    Attachment,
    DeliveryCursor,
    LastRead,
    Message,
    MessageEdit,
    MessageReaction,
    Notification,
)
from messages.services import redact_messages
from operations import audit
from operations.models import ApiToken, AuditEvent, MfaDevice
from rooms.models import RoomMembership
from workspaces.models import WorkspaceMembership


class Command(BaseCommand):
    help = "Anonymise a user account and redact the content attributed to it."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument(
            "--purge-messages",
            action="store_true",
            help="Also blank message bodies (tombstones are kept for sequence integrity).",
        )
        parser.add_argument(
            "--successor",
            help="Username that receives sole workspace/room ownership before erase.",
        )
        parser.add_argument(
            "--yes",
            action="store_true",
            help="Required. Erasure is irreversible.",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        if not options["yes"]:
            raise CommandError("Refusing to erase without --yes; this cannot be undone.")

        User = get_user_model()
        user = User.objects.select_for_update().filter(username=options["username"]).first()
        if user is None:
            raise CommandError(f"No user named {options['username']!r}.")

        successor = None
        if options.get("successor"):
            successor = (
                User.objects.select_for_update()
                .filter(username=options["successor"], is_active=True)
                .first()
            )
            if successor is None:
                raise CommandError(f"No active successor named {options['successor']!r}.")
            if successor.pk == user.pk:
                raise CommandError("Successor must be a different user.")

        self._transfer_sole_ownership(user, successor)

        original_username = user.get_username()
        pseudonym = f"deleted-user-{user.pk}"

        # Content the person owns outright goes immediately.
        attachment_count = 0
        for attachment in Attachment.objects.filter(uploaded_by=user):
            attachment.file.delete(save=False)
            attachment.delete()
            attachment_count += 1

        reaction_count, _ = MessageReaction.objects.filter(user=user).delete()
        notification_count, _ = Notification.objects.filter(user=user).delete()
        DeliveryCursor.objects.filter(user=user).delete()
        LastRead.objects.filter(user=user).delete()
        Notification.objects.filter(actor=user).update(actor=None)

        # Integrations and second-factor material must not outlive the account.
        tokens_revoked = ApiToken.objects.filter(owner=user, revoked_at__isnull=True).update(
            revoked_at=timezone.now()
        )
        mfa_deleted, _ = MfaDevice.objects.filter(user=user).delete()
        memberships_suspended = WorkspaceMembership.objects.filter(user=user).exclude(
            status=WorkspaceMembership.Status.SUSPENDED
        ).update(status=WorkspaceMembership.Status.SUSPENDED)
        room_memberships_deleted, _ = RoomMembership.objects.filter(user=user).delete()

        # Edit history holds plaintext attributed to the subject even when live
        # message bodies are left as shared-record tombstones.
        sender_message_ids = list(
            Message.objects.filter(sender=user).values_list("pk", flat=True)
        )
        edits_purged, _ = MessageEdit.objects.filter(
            Q(message_id__in=sender_message_ids) | Q(actor=user)
        ).delete()

        redacted = 0
        if options["purge_messages"]:
            purge_ids = list(
                Message.objects.filter(sender=user)
                .exclude(status=Message.Status.DELETED)
                .values_list("pk", flat=True)
            )
            redacted = redact_messages(message_ids=purge_ids)

        user.username = pseudonym
        user.first_name = ""
        user.last_name = ""
        user.email = ""
        user.is_active = False
        user.is_staff = False
        user.is_superuser = False
        user.set_unusable_password()
        user.save()

        audit.record(
            action=AuditEvent.Action.RETENTION_APPLIED,
            target=user,
            target_label=pseudonym,
            metadata={
                "operation": "erase_user",
                "attachments_deleted": attachment_count,
                "reactions_deleted": reaction_count,
                "notifications_deleted": notification_count,
                "messages_redacted": redacted,
                "edits_purged": edits_purged,
                "tokens_revoked": tokens_revoked,
                "mfa_devices_deleted": mfa_deleted,
                "memberships_suspended": memberships_suspended,
                "room_memberships_deleted": room_memberships_deleted,
                "successor": successor.get_username() if successor else "",
            },
        )

        self.stdout.write(
            self.style.SUCCESS(
                f"Erased {original_username}: now {pseudonym}, "
                f"{attachment_count} attachment(s) destroyed, {redacted} message(s) redacted."
            )
        )

    def _transfer_sole_ownership(self, user, successor):
        sole_workspaces = []
        for membership in WorkspaceMembership.objects.select_for_update().filter(
            user=user,
            role=WorkspaceMembership.Role.OWNER,
            status=WorkspaceMembership.Status.ACTIVE,
        ):
            has_other = (
                WorkspaceMembership.objects.select_for_update()
                .filter(
                    workspace_id=membership.workspace_id,
                    role=WorkspaceMembership.Role.OWNER,
                    status=WorkspaceMembership.Status.ACTIVE,
                )
                .exclude(pk=membership.pk)
                .exists()
            )
            if not has_other:
                sole_workspaces.append(membership)

        sole_rooms = []
        for membership in RoomMembership.objects.select_for_update().filter(
            user=user, role=RoomMembership.Role.OWNER
        ):
            has_other = (
                RoomMembership.objects.select_for_update()
                .filter(room_id=membership.room_id, role=RoomMembership.Role.OWNER)
                .exclude(pk=membership.pk)
                .exists()
            )
            if not has_other:
                sole_rooms.append(membership)

        if not sole_workspaces and not sole_rooms:
            return
        if successor is None:
            names = [m.workspace.slug for m in sole_workspaces] + [
                f"room:{m.room_id}" for m in sole_rooms
            ]
            raise CommandError(
                "Refusing to erase the sole owner of: "
                + ", ".join(names)
                + ". Pass --successor USERNAME to transfer ownership first."
            )

        for membership in sole_workspaces:
            succ_membership, _created = WorkspaceMembership.objects.select_for_update().get_or_create(
                workspace_id=membership.workspace_id,
                user=successor,
                defaults={
                    "role": WorkspaceMembership.Role.OWNER,
                    "status": WorkspaceMembership.Status.ACTIVE,
                },
            )
            if (
                succ_membership.role != WorkspaceMembership.Role.OWNER
                or succ_membership.status != WorkspaceMembership.Status.ACTIVE
            ):
                succ_membership.role = WorkspaceMembership.Role.OWNER
                succ_membership.status = WorkspaceMembership.Status.ACTIVE
                succ_membership.save(update_fields=["role", "status", "updated_at"])

        for membership in sole_rooms:
            succ_membership, _created = RoomMembership.objects.select_for_update().get_or_create(
                room_id=membership.room_id,
                user=successor,
                defaults={"role": RoomMembership.Role.OWNER},
            )
            if succ_membership.role != RoomMembership.Role.OWNER:
                succ_membership.role = RoomMembership.Role.OWNER
                succ_membership.save(update_fields=["role", "updated_at"])
