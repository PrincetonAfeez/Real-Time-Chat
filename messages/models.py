import uuid
from collections import Counter
from pathlib import Path

from django.conf import settings
from django.db import models

from rooms.models import Room
from workspaces.models import Workspace


class Message(models.Model):
    class Status(models.TextChoices):
        VISIBLE = "visible", "Visible"
        EDITED = "edited", "Edited"
        SOFT_DELETED = "soft_deleted", "Soft deleted"
        HIDDEN = "hidden", "Hidden by moderator"
        DELETED = "deleted", "Deleted by moderator"

    TOMBSTONE_STATUSES = frozenset({Status.SOFT_DELETED, Status.HIDDEN, Status.DELETED})

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="messages")
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name="messages")
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="messages")
    # Threads are one level deep on purpose: a reply to a reply belongs to the
    # same thread, which keeps the read model (and the UI) linear.
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="replies",
    )
    reply_count = models.PositiveIntegerField(default=0)
    last_reply_at = models.DateTimeField(null=True, blank=True)
    body = models.TextField()
    client_message_id = models.CharField(max_length=120)
    commit_seq = models.PositiveBigIntegerField()
    room_state_seq = models.PositiveBigIntegerField()
    status = models.CharField(max_length=24, choices=Status, default=Status.VISIBLE)
    edited_at = models.DateTimeField(null=True, blank=True)
    pinned_at = models.DateTimeField(null=True, blank=True)
    pinned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pinned_messages",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["room", "sender", "client_message_id"],
                name="unique_idempotent_message_send",
            ),
            # The commit sequence is the room's total order; a duplicate would
            # silently corrupt every delivery cursor pointing at it.
            models.UniqueConstraint(
                fields=["room", "commit_seq"],
                name="unique_room_commit_seq",
            ),
        ]
        indexes = [
            models.Index(fields=["room", "commit_seq"]),
            models.Index(fields=["room", "room_state_seq"]),
            models.Index(fields=["room", "status"]),
            models.Index(fields=["workspace", "created_at"]),
            models.Index(fields=["sender", "created_at"]),
            models.Index(fields=["parent", "commit_seq"]),
            models.Index(fields=["room", "pinned_at"]),
        ]
        ordering = ["commit_seq"]
        get_latest_by = "commit_seq"

    @property
    def is_tombstone(self):
        return self.status in self.TOMBSTONE_STATUSES

    @property
    def is_edited(self):
        return self.status == self.Status.EDITED

    @property
    def is_thread_root(self):
        return self.parent_id is None and self.reply_count > 0

    @property
    def thread_root_id(self):
        return self.parent_id or self.id

    @property
    def reaction_summary(self):
        """Group reactions by emoji using the prefetched cache, not a new query.

        Rendering a room page walks every row; hitting the database per row here
        is the difference between one query and two-per-message.
        """
        counts = Counter(reaction.emoji for reaction in self.reactions.all())
        return [
            {"emoji": emoji, "count": count}
            for emoji, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        ]

    def __str__(self):
        return f"{self.room} #{self.commit_seq}"


class MessageEdit(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="edits")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="message_edits")
    previous_body = models.TextField()
    new_body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [models.Index(fields=["message", "created_at"])]

    def __str__(self):
        return f"edit of message {self.message_id} by {self.actor_id}"


class MessageReaction(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="reactions")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="message_reactions")
    emoji = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["message", "user", "emoji"], name="unique_message_reaction")
        ]
        indexes = [models.Index(fields=["message", "emoji"])]
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.emoji} on message {self.message_id}"


class DeliveryCursor(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="delivery_cursors")
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name="delivery_cursors")
    session_key = models.CharField(max_length=80)
    last_delivered_seq = models.PositiveBigIntegerField(default=0)
    last_state_seq = models.PositiveBigIntegerField(default=0)
    last_acked_seq = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "room", "session_key"], name="unique_delivery_cursor_session")
        ]
        # Supports the retention sweep, which would otherwise scan the table.
        indexes = [models.Index(fields=["updated_at"])]

    def __str__(self):
        return f"cursor {self.user_id}/{self.room_id}/{self.session_key}"


def attachment_upload_to(instance, filename):
    """Store under an unguessable path.

    The stored path is *not* the access control - every download goes through an
    authorization-checked view - but a random prefix means a leaked MEDIA_ROOT
    listing still does not hand out a working URL per file.
    """
    suffix = Path(filename).suffix[:16]
    return f"attachments/{uuid.uuid4().hex[:2]}/{uuid.uuid4().hex}{suffix}"


class Attachment(models.Model):
    """A file uploaded into a room.

    Rows are created *before* the message they belong to, so an upload can be
    validated and shown in the composer while the person is still typing;
    `message` stays null until the send commits. Orphans are swept by
    `purge_orphan_attachments`.
    """

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="attachments")
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name="attachments")
    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, null=True, blank=True, related_name="attachments"
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="attachments"
    )
    file = models.FileField(upload_to=attachment_upload_to, max_length=255)
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120)
    size_bytes = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["message"]),
            models.Index(fields=["room", "created_at"]),
            models.Index(fields=["uploaded_by", "message"]),
        ]
        ordering = ["created_at"]

    @property
    def is_image(self):
        return self.content_type.startswith("image/")

    @property
    def human_size(self):
        size = float(self.size_bytes)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024 or unit == "GB":
                return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
            size /= 1024
        return f"{size:.1f} GB"  # pragma: no cover - unreachable, loop returns

    def __str__(self):
        return self.original_name


class Notification(models.Model):
    """A per-user inbox item.

    Lives with messages because every kind we raise is derived from one; a
    workspace-level notice would carry ``message=None``.
    """

    class Kind(models.TextChoices):
        MENTION = "mention", "Mention"
        REPLY = "reply", "Reply in your thread"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notifications"
    )
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="notifications")
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name="notifications")
    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, null=True, blank=True, related_name="notifications"
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications_sent",
        null=True,
        blank=True,
    )
    kind = models.CharField(max_length=24, choices=Kind, default=Kind.MENTION)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # One notification per (person, message, reason): a message edited
            # five times must not produce five pings.
            models.UniqueConstraint(
                fields=["user", "message", "kind"],
                condition=models.Q(message__isnull=False),
                name="unique_notification_per_message_kind",
            )
        ]
        indexes = [
            models.Index(fields=["user", "read_at", "-created_at"]),
            models.Index(fields=["user", "room"]),
        ]
        ordering = ["-created_at"]

    @property
    def is_read(self):
        return self.read_at is not None

    def __str__(self):
        return f"{self.kind} for {self.user_id}"


class LastRead(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="last_reads")
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name="last_reads")
    last_read_seq = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "room"], name="unique_last_read_per_room")]

    def __str__(self):
        return f"last read {self.user_id}/{self.room_id}"
