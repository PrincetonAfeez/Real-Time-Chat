"""Operational records: the audit trail, integration credentials, and MFA."""

import hashlib
import secrets

from django.conf import settings
from django.db import models
from django.utils import timezone

from operations import mfa
from workspaces.models import Workspace

TOKEN_BYTES = 32
TOKEN_PREFIX_CHARS = 8


class AuditEvent(models.Model):
    """An append-only record of privileged actions.

    Deliberately denormalised: `actor_label` and `target_label` are snapshots, so
    an event still reads correctly after the room is renamed or the account is
    deleted. Compliance review needs what was true *then*, not now.
    """

    class Action(models.TextChoices):
        ROOM_CREATED = "room.created", "Room created"
        ROOM_UPDATED = "room.updated", "Room updated"
        ROOM_STATE_CHANGED = "room.state_changed", "Room state changed"
        ROOM_ROLE_CHANGED = "room.role_changed", "Room role changed"
        MEMBER_MUTED = "room.member_muted", "Member muted"
        MESSAGE_MODERATED = "message.moderated", "Message moderated"
        MESSAGE_PINNED = "message.pinned", "Message pinned"
        MESSAGE_UNPINNED = "message.unpinned", "Message unpinned"
        ATTACHMENT_UPLOADED = "attachment.uploaded", "Attachment uploaded"
        INVITATION_CREATED = "invitation.created", "Invitation created"
        INVITATION_ACCEPTED = "invitation.accepted", "Invitation accepted"
        INVITATION_REVOKED = "invitation.revoked", "Invitation revoked"
        TOKEN_CREATED = "token.created", "API token created"
        TOKEN_REVOKED = "token.revoked", "API token revoked"
        DATA_EXPORTED = "data.exported", "Workspace exported"
        RETENTION_APPLIED = "data.retention_applied", "Retention applied"
        WORKSPACE_DELETED = "workspace.deleted", "Workspace soft-deleted"

    # SET_NULL, not CASCADE: an audit event must outlive the workspace it
    # describes, otherwise deleting a workspace would erase the record of what
    # was done to it - and the append-only trigger would (correctly) refuse to
    # let that cascade delete run.
    workspace = models.ForeignKey(
        Workspace, on_delete=models.SET_NULL, related_name="audit_events", null=True, blank=True
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_events",
    )
    actor_label = models.CharField(max_length=150, blank=True)
    action = models.CharField(max_length=48, choices=Action)
    target_type = models.CharField(max_length=48, blank=True)
    target_id = models.CharField(max_length=64, blank=True)
    target_label = models.CharField(max_length=255, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    request_id = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["workspace", "-created_at"]),
            models.Index(fields=["action", "-created_at"]),
            models.Index(fields=["actor", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.action} by {self.actor_label or 'system'}"


class ApiToken(models.Model):
    """A bearer credential for integrations.

    Only a hash is stored; the plaintext is shown once at creation. `prefix` is
    the non-secret first characters, kept so a token can be identified in the UI
    and in logs without ever storing the secret itself.
    """

    class Scope(models.TextChoices):
        READ = "read", "Read only"
        WRITE = "write", "Read and post messages"

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="api_tokens")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="api_tokens"
    )
    name = models.CharField(max_length=120)
    prefix = models.CharField(max_length=TOKEN_PREFIX_CHARS, db_index=True)
    token_hash = models.CharField(max_length=64, unique=True)
    scope = models.CharField(max_length=16, choices=Scope, default=Scope.READ)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["workspace", "revoked_at"])]

    @staticmethod
    def hash_token(raw):
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @classmethod
    def issue(cls, *, workspace, owner, name, scope=Scope.READ, expires_at=None):
        raw = f"prk_{secrets.token_urlsafe(TOKEN_BYTES)}"
        token = cls.objects.create(
            workspace=workspace,
            owner=owner,
            name=name,
            prefix=raw[:TOKEN_PREFIX_CHARS],
            token_hash=cls.hash_token(raw),
            scope=scope,
            expires_at=expires_at,
        )
        return token, raw

    @property
    def is_active(self):
        if self.revoked_at is not None:
            return False
        return self.expires_at is None or self.expires_at > timezone.now()

    def __str__(self):
        return f"{self.name} ({self.prefix}…)"


class MfaDevice(models.Model):
    """A user's TOTP authenticator.

    One per user. The shared secret is stored so the server can verify codes;
    it is as sensitive as a password and lives only here, never in a log or a
    response after enrollment. `confirmed_at` gates enforcement: a device is not
    trusted until the user has proven they can generate a valid code from it.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="mfa_device"
    )
    secret = models.CharField(max_length=64)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    last_verified_counter = models.BigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["user", "confirmed_at"])]

    @property
    def is_confirmed(self):
        return self.confirmed_at is not None

    def verify(self, token):
        # Enrollment confirmation must not burn the counter; reuse protection
        # applies only after the device is confirmed. Lock the row so two
        # concurrent challenges cannot both accept the same TOTP step.
        from django.db import transaction

        with transaction.atomic():
            locked = (
                type(self).objects.select_for_update().filter(pk=self.pk).first()
            )
            if locked is None:
                return False
            min_counter = locked.last_verified_counter if locked.is_confirmed else None
            matched = mfa.verify(locked.secret, token, min_counter=min_counter)
            if matched is None:
                return False
            if locked.is_confirmed:
                locked.last_verified_counter = matched
                locked.last_used_at = timezone.now()
                locked.save(update_fields=["last_verified_counter", "last_used_at"])
                self.last_verified_counter = matched
                self.last_used_at = locked.last_used_at
            return True

    def provisioning_uri(self):
        return mfa.provisioning_uri(self.secret, self.user.get_username())

    def issue_recovery_codes(self):
        """Replace any existing codes and return the plaintext set once."""
        from django.db import transaction

        with transaction.atomic():
            locked = type(self).objects.select_for_update().filter(pk=self.pk).first()
            if locked is None:
                return []
            locked.recovery_codes.all().delete()
            plaintext = mfa.generate_recovery_codes()
            MfaRecoveryCode.objects.bulk_create(
                [
                    MfaRecoveryCode(device=locked, code_hash=mfa.hash_recovery_code(code))
                    for code in plaintext
                ]
            )
            return plaintext

    def consume_recovery_code(self, code):
        """Spend a single-use recovery code. Returns True if one matched."""
        digest = mfa.hash_recovery_code(code)
        updated = self.recovery_codes.filter(code_hash=digest, used_at__isnull=True).update(
            used_at=timezone.now()
        )
        return updated == 1

    @property
    def unused_recovery_code_count(self):
        return self.recovery_codes.filter(used_at__isnull=True).count()

    def __str__(self):
        state = "confirmed" if self.is_confirmed else "pending"
        return f"MFA device for {self.user_id} ({state})"


class MfaRecoveryCode(models.Model):
    device = models.ForeignKey(
        MfaDevice, on_delete=models.CASCADE, related_name="recovery_codes"
    )
    code_hash = models.CharField(max_length=64, unique=True)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["device", "used_at"])]

    def __str__(self):
        return f"recovery code for device {self.device_id}"
