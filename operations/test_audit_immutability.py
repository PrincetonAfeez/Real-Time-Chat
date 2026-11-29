"""The audit trail is immutable at the database layer, not only in code."""

import pytest
from django.db import IntegrityError, OperationalError, connection, transaction

from operations import audit
from operations.models import AuditEvent

pytestmark = pytest.mark.django_db

# The trigger surfaces as OperationalError on SQLite and IntegrityError-ish on
# Postgres; catch the common base plus both concrete types.
TRIGGER_ERRORS = (OperationalError, IntegrityError)


def _event(world):
    return audit.record(
        action=AuditEvent.Action.ROOM_CREATED,
        actor=world.owner,
        workspace=world.workspace,
        target=world.room,
        target_label=world.room.name,
    )


class TestAuditImmutability:
    def test_the_trigger_is_installed(self):
        with connection.cursor() as cursor:
            if connection.vendor == "sqlite":
                cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' "
                    "AND name='pulseroom_audit_no_update'"
                )
            else:
                cursor.execute(
                    "SELECT tgname FROM pg_trigger WHERE tgname='pulseroom_audit_no_update'"
                )
            assert cursor.fetchone() is not None

    def test_content_cannot_be_rewritten(self, world):
        event = _event(world)
        with pytest.raises(TRIGGER_ERRORS), transaction.atomic():
            AuditEvent.objects.filter(pk=event.pk).update(action=AuditEvent.Action.ROOM_UPDATED)

    def test_the_target_label_cannot_be_rewritten(self, world):
        event = _event(world)
        with pytest.raises(TRIGGER_ERRORS), transaction.atomic():
            AuditEvent.objects.filter(pk=event.pk).update(target_label="doctored")

    def test_the_timestamp_cannot_be_backdated(self, world):
        from django.utils import timezone

        event = _event(world)
        with pytest.raises(TRIGGER_ERRORS), transaction.atomic():
            AuditEvent.objects.filter(pk=event.pk).update(created_at=timezone.now())

    def test_nulling_the_workspace_fk_is_permitted(self, world):
        """A workspace deletion cascades SET NULL onto its audit rows."""
        event = _event(world)
        AuditEvent.objects.filter(pk=event.pk).update(workspace=None)
        event.refresh_from_db()
        assert event.workspace_id is None
        # The content is untouched.
        assert event.action == AuditEvent.Action.ROOM_CREATED

    def test_deleting_a_workspace_keeps_its_audit_events(self, world):
        event = _event(world)
        workspace_id = world.workspace.id
        world.workspace.delete()
        event.refresh_from_db()
        assert event.workspace_id is None
        assert AuditEvent.objects.filter(pk=event.pk).exists()
        assert not type(world.workspace).objects.filter(pk=workspace_id).exists()

    def test_repointing_a_fk_to_another_row_is_blocked(self, world):
        event = _event(world)
        other = world.member
        with pytest.raises(TRIGGER_ERRORS), transaction.atomic():
            AuditEvent.objects.filter(pk=event.pk).update(actor=other)

    @pytest.mark.skipif(
        connection.vendor != "postgresql",
        reason="DELETE guard runs on the production engine; SQLite teardown uses row DELETEs.",
    )
    def test_events_cannot_be_deleted_on_postgres(self, world):
        event = _event(world)
        with pytest.raises(TRIGGER_ERRORS), transaction.atomic():
            AuditEvent.objects.filter(pk=event.pk).delete()

    def test_new_events_can_still_be_written(self, world):
        before = AuditEvent.objects.count()
        _event(world)
        assert AuditEvent.objects.count() == before + 1
