"""
Bring the PostgreSQL schema into line with the ORM models.
"""

import sqlalchemy as sa
from sqlalchemy.schema import AddConstraint, CreateColumn

from models import Meeting, MeetingMember, db
from setup.activity import backfill_university_years, ensure_activity_triggers
from setup.audit import ensure_audit_triggers


class SchemaError(Exception):
    """The existing schema cannot be updated safely by setup."""


def ensure_columns(connection, inspector, table):
    dialect = connection.dialect
    quote = dialect.identifier_preparer.quote
    table_name = dialect.identifier_preparer.format_table(table)
    primary_key = list(table.primary_key.columns.keys())
    existing_key = inspector.get_pk_constraint(table.name)["constrained_columns"]
    if existing_key != primary_key:
        current = ", ".join(existing_key) or "none"
        raise SchemaError(f"{table.name} has primary key ({current}); expected ({', '.join(primary_key)}).")

    existing_columns = {column["name"]: column for column in inspector.get_columns(table.name)}
    for column in table.columns:
        current = existing_columns.get(column.name)
        if current is None:
            definition = CreateColumn(column).compile(dialect=dialect)
            connection.exec_driver_sql(f"ALTER TABLE {table_name} ADD COLUMN {definition}")
            continue

        current_type = current["type"].compile(dialect=dialect)
        expected_type = column.type.compile(dialect=dialect)
        if current_type != expected_type:
            raise SchemaError(f"{table.name}.{column.name} has type {current_type}, expected {expected_type}.")

        if current["nullable"] and not column.nullable:
            connection.exec_driver_sql(f"ALTER TABLE {table_name} ALTER COLUMN {quote(column.name)} SET NOT NULL")

        if column.server_default is not None and current["default"] is None:
            default = column.server_default.arg.compile(dialect=dialect, compile_kwargs={"literal_binds": True})
            connection.exec_driver_sql(f"ALTER TABLE {table_name} ALTER COLUMN {quote(column.name)} SET DEFAULT {default}")


def ensure_constraints(connection, inspector, table):
    checks = {check["name"] for check in inspector.get_check_constraints(table.name)}
    unique_constraints = inspector.get_unique_constraints(table.name)
    foreign_keys = inspector.get_foreign_keys(table.name)
    for constraint in sorted(table.constraints, key=lambda item: item.name or ""):
        if isinstance(constraint, sa.CheckConstraint):
            exists = constraint.name in checks
        elif isinstance(constraint, sa.UniqueConstraint):
            columns = list(constraint.columns.keys())
            nulls_not_distinct = bool(constraint.dialect_kwargs.get("postgresql_nulls_not_distinct"))
            exists = any(
                current["column_names"] == columns
                and bool(current.get("dialect_options", {}).get("postgresql_nulls_not_distinct")) == nulls_not_distinct
                for current in unique_constraints
            )
        elif isinstance(constraint, sa.ForeignKeyConstraint):
            columns = list(constraint.columns.keys())
            targets = [element.column for element in constraint.elements]
            options = {
                option: value for option in ("ondelete", "onupdate", "deferrable", "initially", "match")
                if (value := getattr(constraint, option)) is not None
            }
            exists = any(
                current["constrained_columns"] == columns
                and current["referred_table"] == targets[0].table.name
                and current["referred_columns"] == [target.name for target in targets]
                and current["options"] == options
                for current in foreign_keys
            )
        else:
            continue
        if not exists:
            connection.execute(AddConstraint(constraint, isolate_from_table=False))

    for index in sorted(table.indexes, key=lambda item: item.name):
        index.create(connection, checkfirst=True)


def ensure_timestamp_triggers(connection):
    if connection.scalar(sa.text("SELECT to_regprocedure('griffcontrol_set_date_modified()')")) is None:
        connection.exec_driver_sql("""
            CREATE FUNCTION griffcontrol_set_date_modified() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                NEW.date_modified := statement_timestamp();
                RETURN NEW;
            END;
            $$
        """)

    trigger_tables = set(connection.scalars(sa.text("""
        SELECT tgrelid::regclass::text
        FROM pg_trigger
        WHERE tgname = 'griffcontrol_date_modified' AND NOT tgisinternal
    """)))
    for table in db.metadata.sorted_tables:
        name = connection.dialect.identifier_preparer.format_table(table)
        if name not in trigger_tables:
            connection.exec_driver_sql(f"""
                CREATE TRIGGER griffcontrol_date_modified
                BEFORE UPDATE ON {name}
                FOR EACH ROW EXECUTE FUNCTION griffcontrol_set_date_modified()
            """)


def upgrade_meeting_attendance(connection, inspector):
    columns = {column["name"]: column["type"] for column in inspector.get_columns(MeetingMember.__tablename__)}
    checks = {check["name"] for check in inspector.get_check_constraints(MeetingMember.__tablename__)}
    boolean_attended = isinstance(columns.get("attended"), sa.Boolean)
    old_checks = {"ck_meeting_members_absence_details", "ck_meeting_members_attendance_status"} & checks
    if not boolean_attended and "excused" not in columns and not old_checks:
        return

    for name in sorted(old_checks):
        connection.exec_driver_sql(f"ALTER TABLE meeting_members DROP CONSTRAINT {name}")
    if boolean_attended:
        connection.exec_driver_sql("ALTER TABLE meeting_members ALTER COLUMN attended DROP DEFAULT")
        connection.exec_driver_sql("""
            ALTER TABLE meeting_members ALTER COLUMN attended TYPE text USING (
                CASE WHEN attended THEN 'present' WHEN excused THEN 'excused' ELSE 'absent' END
            )
        """)
    if "excused" in columns and connection.exec_driver_sql("""
        SELECT EXISTS (
            SELECT FROM meeting_members WHERE excused AND attended NOT IN ('excused', 'duty')
        )
    """).scalar_one():
        raise SchemaError("Some legacy excused flags conflict with attendance status. Review them before running setup.")
    connection.exec_driver_sql("""
        ALTER TABLE meeting_members DROP COLUMN IF EXISTS excused, ALTER COLUMN attended SET DEFAULT 'unrecorded'
    """)
    inspector.clear_cache()


def remove_unused_incident_table(connection, inspector):
    if not inspector.has_table("incident_outcomes"):
        return
    connection.exec_driver_sql("LOCK TABLE incident_outcomes IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("SELECT EXISTS (SELECT FROM incident_outcomes)").scalar_one():
        raise SchemaError("The retired incident_outcomes table still contains records. Preserve them before removing it.")
    connection.exec_driver_sql("DROP TABLE incident_outcomes")


def upgrade_sentiment_scores(connection, inspector):
    if not inspector.has_table("vote_sentiments"):
        return

    columns = {column["name"]: column["type"] for column in inspector.get_columns("vote_sentiments")}
    if isinstance(columns.get("score"), sa.SmallInteger):
        connection.exec_driver_sql(
            "ALTER TABLE vote_sentiments ALTER COLUMN score TYPE numeric(4, 2)"
        )
        inspector.clear_cache()


def ensure_schema(connection):
    inspector = sa.inspect(connection)
    remove_unused_incident_table(connection, inspector)
    upgrade_sentiment_scores(connection, inspector)
    for table in db.metadata.sorted_tables:
        if inspector.has_table(table.name):
            if table is MeetingMember.__table__:
                upgrade_meeting_attendance(connection, inspector)
            add_meeting_flags = table is Meeting.__table__ and "counts_for_compliance" not in {
                column["name"] for column in inspector.get_columns(table.name)
            }
            ensure_columns(connection, inspector, table)
            if add_meeting_flags:
                connection.execute(sa.update(Meeting).where(Meeting.meeting_type == "social")
                                   .values(counts_for_compliance=False))
            ensure_constraints(connection, inspector, table)
        else:
            table.create(connection)
    ensure_timestamp_triggers(connection)
    ensure_activity_triggers(connection)
    ensure_audit_triggers(connection)
    backfill_university_years(connection)
