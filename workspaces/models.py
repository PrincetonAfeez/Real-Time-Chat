import hashlib

from django.conf import settings
from django.db import models
from django.utils import timezone

from workspaces.slugs import unique_slug


class Workspace(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        SUSPENDED = "suspended", "Suspended"
        DELETED = "deleted", "Deleted"

    name = models.CharField(max_length=140)
    slug = models.SlugField(max_length=160, unique=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_workspaces",
    )
    status = models.CharField(max_length=20, choices=Status, default=Status.ACTIVE)
    # 0 means "keep forever". Enforced by the `apply_retention` command, never
    # implicitly at read time, so deletion is always an auditable action.
    message_retention_days = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        indexes = [models.Index(fields=["status", "name"])]

    @property
    def is_active(self):
        return self.status == self.Status.ACTIVE

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = unique_slug(self.name, queryset=Workspace.objects.all(), instance=self)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class WorkspaceInvitation(models.Model):
    """A single-use invitation into a workspace.

    Only a hash of the token is stored, so a database leak cannot be replayed
    into workspace access; the plaintext exists only in the link handed to the
    invitee.
    """

    TOKEN_BYTES = 32
    DEFAULT_TTL_DAYS = 14

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="invitations")
    email = models.EmailField()
    role = models.CharField(max_length=20, default="member")
    token_hash = models.CharField(max_length=64, unique=True)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sent_invitations"
    )
    expires_at = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True, blank=True)
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="accepted_invitations",
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["workspace", "accepted_at"]),
            models.Index(fields=["email"]),
        ]

    @staticmethod
    def hash_token(raw):
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @property
    def is_pending(self):
        return (
            self.accepted_at is None
            and self.revoked_at is None
            and self.expires_at > timezone.now()
        )

    def __str__(self):
        return f"invitation for {self.email} to {self.workspace_id}"


class WorkspaceMembership(models.Model):
    class Role(models.TextChoices):
        OWNER = "owner", "Owner"
        ADMIN = "admin", "Admin"
        MEMBER = "member", "Member"
        GUEST = "guest", "Guest"

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        INVITED = "invited", "Invited"
        SUSPENDED = "suspended", "Suspended"

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="workspace_memberships")
    role = models.CharField(max_length=20, choices=Role, default=Role.MEMBER)
    status = models.CharField(max_length=20, choices=Status, default=Status.ACTIVE)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["workspace", "user"], name="unique_workspace_user_membership")
        ]
        indexes = [
            models.Index(fields=["workspace", "status"]),
            models.Index(fields=["user", "status"]),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError

        # Keep the last-active-owner invariant even when Django admin edits rows
        # directly (bypassing workspaces.services.set_membership_status).
        if self.role == self.Role.OWNER and self.status == self.Status.ACTIVE:
            return
        if not self.pk:
            return
        previous = (
            WorkspaceMembership.objects.filter(pk=self.pk)
            .only("role", "status", "workspace_id")
            .first()
        )
        if previous is None:
            return
        was_active_owner = (
            previous.role == self.Role.OWNER and previous.status == self.Status.ACTIVE
        )
        if not was_active_owner:
            return
        has_other = (
            WorkspaceMembership.objects.filter(
                workspace_id=previous.workspace_id,
                role=self.Role.OWNER,
                status=self.Status.ACTIVE,
            )
            .exclude(pk=self.pk)
            .exists()
        )
        if not has_other:
            raise ValidationError("A workspace must keep at least one active owner.")

    def __str__(self):
        return f"{self.user} in {self.workspace}"
