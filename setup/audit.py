"""Attribute and record changes to application data in PostgreSQL."""

import json
from contextlib import contextmanager

import sqlalchemy as sa

from models import AuditLog, db


def set_audit_context(connection, context):
    connection.execute(sa.select(sa.func.set_config("griffcontrol.audit_context", json.dumps(context), True)))


@contextmanager
def legacy_import_without_audit(connection):
    """Silence audit events inside the import savepoint."""
    previous = connection.scalar(sa.select(sa.func.current_setting("griffcontrol.audit_context", True)))
    set_audit_context(connection, {"source": "setup.legacy_data"})
    yield
    connection.execute(sa.select(sa.func.set_config("griffcontrol.audit_context", previous or "", True)))


AUDIT_FUNCTION = """
    CREATE OR REPLACE FUNCTION griffcontrol_audit_row() RETURNS trigger
    LANGUAGE plpgsql AS $$
    DECLARE
        actor jsonb := NULLIF(current_setting('griffcontrol.audit_context', true), '')::jsonb;
        event_at timestamptz := clock_timestamp();
        before_row jsonb;
        after_row jsonb;
        row_data jsonb;
        record_keys jsonb;
        recorded_changes jsonb;
        password_changed boolean := false;
    BEGIN
        IF actor ->> 'source' = 'setup.legacy_data' THEN
            RETURN NULL;
        END IF;
        IF TG_OP <> 'INSERT' THEN
            before_row := to_jsonb(OLD) - ARRAY['date_created', 'date_modified'];
        END IF;
        IF TG_OP <> 'DELETE' THEN
            after_row := to_jsonb(NEW) - ARRAY['date_created', 'date_modified'];
        END IF;

        IF TG_TABLE_NAME = 'account_tokens' THEN
            before_row := before_row - 'token_digest';
            after_row := after_row - 'token_digest';
        END IF;

        IF TG_TABLE_NAME = 'accounts' THEN
            password_changed := TG_OP = 'UPDATE' AND
                (before_row -> 'password_hash') IS DISTINCT FROM (after_row -> 'password_hash');
            before_row := before_row - 'password_hash';
            after_row := after_row - 'password_hash';
        END IF;

        IF TG_OP = 'UPDATE' AND before_row = after_row AND NOT password_changed THEN
            RETURN NULL;
        END IF;

        row_data := coalesce(after_row, before_row);
        SELECT jsonb_object_agg(field, row_data -> field) INTO record_keys
        FROM unnest(TG_ARGV) AS primary_key(field);

        IF TG_OP = 'UPDATE' THEN
            SELECT coalesce(jsonb_object_agg(field, prior.value), '{}'::jsonb),
                   coalesce(jsonb_object_agg(field, updated.value), '{}'::jsonb)
            INTO before_row, after_row
            FROM jsonb_each(before_row) AS prior(field, value)
            JOIN jsonb_each(after_row) AS updated(field, value) USING (field)
            WHERE prior.value IS DISTINCT FROM updated.value;
        END IF;

        recorded_changes := jsonb_build_object('before', before_row, 'after', after_row);
        IF password_changed THEN
            recorded_changes := recorded_changes || '{"password_changed": true}'::jsonb;
        END IF;

        INSERT INTO audit_log (
            table_name, record_key, member_id, admin_id, admin_name, actor_account_id, actor_name, database_role, source,
            action, changes, date_created, date_modified
        ) VALUES (
            TG_TABLE_NAME, record_keys, coalesce(row_data ->> 'member_id', row_data ->> 'student_id')::integer,
            (actor ->> 'admin_id')::integer, actor ->> 'admin_name',
            (actor ->> 'account_id')::integer, actor ->> 'actor_name', session_user,
            coalesce(actor ->> 'source', 'database'), lower(TG_OP), recorded_changes, event_at, event_at
        );
        RETURN NULL;
    END;
    $$
"""


def ensure_audit_triggers(connection):
    body = connection.scalar(sa.text("SELECT prosrc FROM pg_proc WHERE oid = to_regprocedure('griffcontrol_audit_row()')"))
    if body != AUDIT_FUNCTION.split("$$", 2)[1]:
        connection.exec_driver_sql(AUDIT_FUNCTION)

    existing = set(connection.scalars(sa.text("""
        SELECT tgrelid::regclass::text FROM pg_trigger
        WHERE NOT tgisinternal AND tgname = 'griffcontrol_audit_change'
    """)))
    for table in db.metadata.sorted_tables:
        if table is AuditLog.__table__:
            continue
        name = connection.dialect.identifier_preparer.format_table(table)
        if name in existing:
            continue
        keys = ", ".join(
            str(sa.literal(column.name).compile(dialect=connection.dialect, compile_kwargs={"literal_binds": True}))
            for column in table.primary_key.columns
        )
        connection.exec_driver_sql(f"""
            CREATE TRIGGER griffcontrol_audit_change AFTER INSERT OR UPDATE OR DELETE ON {name}
            FOR EACH ROW EXECUTE FUNCTION griffcontrol_audit_row({keys})
        """)
