from django.conf import settings
from django.db import models

from workspaces.models import Workspace
from workspaces.slugs import unique_slug


def dm_key_for(user_ids):
    """Stable, order-independent key identifying a direct-message pair/group."""
    return ":".join(str(user_id) for user_id in sorted(set(user_ids)))


class Room(models.Model):
    class Type(models.TextChoices):
        PUBLIC = "public", "Public"
        PRIVATE = "private", "Private"
        DM = "dm", "Direct message"

    class State(models.TextChoices):
        ACTIVE = "active", "Active"
        LOCKED = "locked", "Locked"
        ARCHIVED = "archived", "Archived"
        DELETED = "deleted", "Deleted"

    WRITABLE_STATES = frozenset({State.ACTIVE, State.LOCKED})

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="rooms")
    name = models.CharField(max_length=140)
    slug = models.SlugField(max_length=160, blank=True)
    topic = models.CharField(max_length=240, blank=True)
    room_type = models.CharField(max_length=20, choices=Type, default=Type.PUBLIC)
    state = models.CharField(max_length=20, choices=State, default=State.ACTIVE)
    dm_key = models.CharField(max_length=255, blank=True)
    state_seq = models.PositiveBigIntegerField(default=0)
    last_commit_seq = models.PositiveBigIntegerField(default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_rooms",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["workspace", "slug"], name="unique_room_slug_per_workspace"),
            models.UniqueConstraint(
                fields=["workspace", "dm_key"],
                condition=~models.Q(dm_key=""),
                name="unique_dm_key_per_workspace",
            ),
        ]
        indexes = [
            models.Index(fields=["workspace", "room_type", "state"]),
            models.Index(fields=["workspace", "last_commit_seq"]),
            models.Index(fields=["workspace", "state", "name"]),
        ]
        ordering = ["name"]

    @property
    def group_name(self):
        return f"workspace_{self.workspace_id}_room_{self.id}"

    @property
    def is_writable(self):
        return self.state in self.WRITABLE_STATES

    @property
    def display_name(self):
        return self.name if self.room_type != self.Type.DM else self.name or "Direct message"

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = unique_slug(
                self.name,
                queryset=Room.objects.filter(workspace_id=self.workspace_id),
                instance=self,
            )
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.workspace}: {self.name}"


class RoomMembership(models.Model):
    class Role(models.TextChoices):
        OWNER = "owner", "Owner"
        ADMIN = "admin", "Admin"
        PARTICIPANT = "participant", "Participant"
        READ_ONLY = "read_only", "Read-only"

    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="room_memberships")
    role = models.CharField(max_length=20, choices=Role, default=Role.PARTICIPANT)
    muted_until = models.DateTimeField(null=True, blank=True)
    pinned = models.BooleanField(default=False)
    notify_all_messages = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["room", "user"], name="unique_room_user_membership")]
        indexes = [
            models.Index(fields=["room", "role"]),
            models.Index(fields=["user", "pinned"]),
        ]

    def __str__(self):
        return f"{self.user} in {self.room}"
