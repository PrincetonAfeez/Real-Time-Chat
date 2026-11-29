from django.db.models import BooleanField, Exists, F, IntegerField, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce, Greatest, Lower

from messages.models import LastRead
from rooms.models import Room, RoomMembership
from workspaces.models import Workspace, WorkspaceMembership


def visible_rooms_queryset(user):
    """Rooms the user is allowed to see, without ordering or annotations."""
    if not getattr(user, "is_authenticated", False):
        return Room.objects.none()
    workspace_ids = WorkspaceMembership.objects.filter(
        user=user,
        status=WorkspaceMembership.Status.ACTIVE,
        workspace__status=Workspace.Status.ACTIVE,
    ).values("workspace_id")
    return (
        Room.objects.filter(workspace_id__in=workspace_ids)
        .exclude(state=Room.State.DELETED)
        .filter(Q(room_type=Room.Type.PUBLIC) | Q(memberships__user=user))
        .select_related("workspace")
        .distinct()
    )


def rooms_for_user(user):
    """Room list for the sidebar: unread counts first, pinned rooms on top."""
    if not getattr(user, "is_authenticated", False):
        return Room.objects.none()

    last_read = LastRead.objects.filter(room=OuterRef("pk"), user=user).values("last_read_seq")[:1]
    membership = RoomMembership.objects.filter(room=OuterRef("pk"), user=user)

    return (
        visible_rooms_queryset(user)
        .annotate(
            last_read_seq=Coalesce(
                Subquery(last_read, output_field=IntegerField()), Value(0)
            ),
            is_member=Exists(membership),
            is_pinned=Coalesce(
                Subquery(membership.values("pinned")[:1], output_field=BooleanField()),
                Value(False),
            ),
        )
        # Greatest guards against a cursor that has run ahead of the room after
        # a restore, which would otherwise render a negative badge.
        .annotate(unread_count=Greatest(F("last_commit_seq") - F("last_read_seq"), Value(0)))
        # Case-insensitive: an ASCII sort would file "Launch Plan" above
        # "general", which reads as random to anyone scanning the list.
        .annotate(sort_name=Lower("name"))
        .order_by("-is_pinned", "sort_name")
    )
