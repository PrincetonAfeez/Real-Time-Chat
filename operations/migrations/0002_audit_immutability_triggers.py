"""Enforce audit-log append-only-ness in the database, not just the application.

The application never updates or deletes an AuditEvent and the admin forbids it,
but "no code does it" is weaker than "the database refuses it". These triggers
make the guarantee structural.

Two subtleties shape the exact rule:

1. `AuditEvent.workspace` and `.actor` are `on_delete=SET_NULL`. Deleting a
   workspace or a user therefore issues an `UPDATE ... SET workspace_id = NULL`
   against this table - a legitimate cascade. So the UPDATE guard blocks changes
   to *content* columns and blocks re-pointing an FK at a different row, but
   allows an FK to be nulled.

2. On PostgreSQL (production) Django's test teardown uses TRUNCATE, which does
   not fire row-level triggers, so a DELETE guard is safe. On SQLite (dev/CI)
   teardown uses DELETE, which would fire it - so SQLite gets the UPDATE guard
   only. SQLite is never the production engine, and the app-layer guard plus the
   admin lock still cover deletes there.
"""

from django.db import migrations

_CONTENT_CHANGED_PG = """
    NEW.action IS DISTINCT FROM OLD.action
    OR NEW.actor_label IS DISTINCT FROM OLD.actor_label
    OR NEW.target_type IS DISTINCT FROM OLD.target_type
    OR NEW.target_id IS DISTINCT FROM OLD.target_id
    OR NEW.target_label IS DISTINCT FROM OLD.target_label
    OR NEW.metadata::text IS DISTINCT FROM OLD.metadata::text
    OR NEW.request_id IS DISTINCT FROM OLD.request_id
    OR NEW.created_at IS DISTINCT FROM OLD.created_at
    OR (NEW.workspace_id IS NOT NULL AND NEW.workspace_id IS DISTINCT FROM OLD.workspace_id)
    OR (NEW.actor_id IS NOT NULL AND NEW.actor_id IS DISTINCT FROM OLD.actor_id)
"""

POSTGRES_INSTALL = f"""
CREATE OR REPLACE FUNCTION pulseroom_audit_no_update()
RETURNS trigger AS $$
BEGIN
    IF {_CONTENT_CHANGED_PG} THEN
        RAISE EXCEPTION 'operations_auditevent is append-only';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION pulseroom_audit_no_delete()
RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'operations_auditevent is append-only';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS pulseroom_audit_no_update ON operations_auditevent;
CREATE TRIGGER pulseroom_audit_no_update
    BEFORE UPDATE ON operations_auditevent
    FOR EACH ROW EXECUTE FUNCTION pulseroom_audit_no_update();

DROP TRIGGER IF EXISTS pulseroom_audit_no_delete ON operations_auditevent;
CREATE TRIGGER pulseroom_audit_no_delete
    BEFORE DELETE ON operations_auditevent
    FOR EACH ROW EXECUTE FUNCTION pulseroom_audit_no_delete();
"""

POSTGRES_UNINSTALL = """
DROP TRIGGER IF EXISTS pulseroom_audit_no_update ON operations_auditevent;
DROP TRIGGER IF EXISTS pulseroom_audit_no_delete ON operations_auditevent;
DROP FUNCTION IF EXISTS pulseroom_audit_no_update();
DROP FUNCTION IF EXISTS pulseroom_audit_no_delete();
"""

# SQLite uses `IS NOT` for NULL-safe inequality.
SQLITE_INSTALL = """
CREATE TRIGGER IF NOT EXISTS pulseroom_audit_no_update
    BEFORE UPDATE ON operations_auditevent
    WHEN OLD.action IS NOT NEW.action
      OR OLD.actor_label IS NOT NEW.actor_label
      OR OLD.target_type IS NOT NEW.target_type
      OR OLD.target_id IS NOT NEW.target_id
      OR OLD.target_label IS NOT NEW.target_label
      OR OLD.metadata IS NOT NEW.metadata
      OR OLD.request_id IS NOT NEW.request_id
      OR OLD.created_at IS NOT NEW.created_at
      OR (NEW.workspace_id IS NOT NULL AND OLD.workspace_id IS NOT NEW.workspace_id)
      OR (NEW.actor_id IS NOT NULL AND OLD.actor_id IS NOT NEW.actor_id)
BEGIN
    SELECT RAISE(ABORT, 'operations_auditevent is append-only');
END;
"""

SQLITE_UNINSTALL = "DROP TRIGGER IF EXISTS pulseroom_audit_no_update;"


def install(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    if vendor == "postgresql":
        schema_editor.execute(POSTGRES_INSTALL)
    elif vendor == "sqlite":
        with schema_editor.connection.cursor() as cursor:
            cursor.executescript(SQLITE_INSTALL)
    # Any other engine keeps the application-layer guard only.


def uninstall(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    if vendor == "postgresql":
        schema_editor.execute(POSTGRES_UNINSTALL)
    elif vendor == "sqlite":
        with schema_editor.connection.cursor() as cursor:
            cursor.executescript(SQLITE_UNINSTALL)


class Migration(migrations.Migration):
    dependencies = [("operations", "0001_initial")]

    operations = [migrations.RunPython(install, uninstall)]
