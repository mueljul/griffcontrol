"""Import legacy workbook data into empty Griffcontrol tables."""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zipfile import BadZipFile

import click
import sqlalchemy as sa
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from models import (
    ATTENDANCE_STATUSES, Asset, Course, Discipline, FundFunction, FundSettings, Meeting, MeetingMember, Member,
    MemberTenure, Pitch, SourceRow, VotingRecord, db, normalize_email,
)
from setup import database
from setup.activity import LONDON, configure_academic_year, normalize_academic_year, refresh_member_activity
from setup.audit import legacy_import_without_audit


MODELS = {
    model.__tablename__: model
    for model in (Asset, Course, Discipline, FundFunction, Meeting, MeetingMember, Member, MemberTenure, Pitch, SourceRow,
                  VotingRecord)
}
MEETING_TABLES = {Meeting.__tablename__, MeetingMember.__tablename__}
SHEET_ALIASES = {
    "students": "members",
    "student_years": "members_tenure",
    "students_years": "members_tenure",
    "member_years": "members_tenure",
    "fund_functions": "fund_function",
    "disciplines": "discipline",
}
MANAGED_COLUMNS = {
    "active", "archived_at", "admin_id", "admin_role_id", "username", "password_hash", "university_year",
}


@dataclass
class WorkbookRow:
    sheet: str
    number: int
    values: dict
    has_recorded_note: bool = False

    def error(self, message):
        return click.ClickException(f"{self.sheet} row {self.number}: {message}.")


def label(value):
    return re.sub(r"[^a-z0-9]+", "_", str(value).strip().lower()).strip("_")


def column_name(table, value):
    name = label(value)
    if name == "student_year_id":
        return "member_year_id"
    if name in {"student_id", "member_id"}:
        return "student_id" if table == "voting_records" else "member_id"
    if table == "members" and name in {"student_name", "member_name"}:
        return "name"
    if table == "fund_function" and name == "fund_function":
        return "name"
    return name


def identifier(value):
    if isinstance(value, str):
        match = re.fullmatch(r"(?:[A-Za-z]+[-_ ]*)?([0-9]+)", value)
        if match is None:
            raise ValueError
        value = int(match[1])
    elif isinstance(value, float) and value.is_integer():
        value = int(value)
    if type(value) is not int or not 0 < value < 2_147_483_647:
        raise ValueError
    return value


def boolean_value(value):
    if value in (0, 1):
        return bool(value)
    text = str(value).strip().lower()
    if not text:
        return None
    boolean = {"true": True, "false": False, "1": True, "0": False}.get(text)
    if boolean is None:
        raise ValueError
    return boolean


def cell_value(column, value):
    if value is None:
        return None
    if isinstance(value, str):
        trimmed = value.strip()
        if not trimmed:
            return None
        if column.table is VotingRecord.__table__ and column.name in {"reason", "feedback"}:
            return value
        value = trimmed
    if isinstance(column.type, sa.ARRAY):
        items = value.split(",") if isinstance(value, str) else (value,)
        return tuple(dict.fromkeys(identifier(item.strip() if isinstance(item, str) else item) for item in items))
    if isinstance(column.type, sa.Boolean):
        return boolean_value(value)
    if column is MeetingMember.__table__.c.attended:
        status = str(value).lower()
        return status if status in ATTENDANCE_STATUSES else boolean_value(value)
    if column is Meeting.__table__.c.meeting_type:
        meeting_type = str(value).lower()
        return {"ordinary": "weekly", "special": "other"}.get(meeting_type, meeting_type)
    if isinstance(column.type, sa.Integer):
        if column.primary_key or column.foreign_keys:
            return identifier(value)
        number = Decimal(str(value))
        if not number.is_finite() or number != int(number):
            raise ValueError
        return int(number)
    if isinstance(column.type, sa.Numeric):
        number = Decimal(str(value))
        if not number.is_finite():
            raise ValueError
        return number
    if isinstance(column.type, sa.DateTime):
        timestamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        if not column.type.timezone:
            return timestamp.replace(tzinfo=None)
        if column is Meeting.__table__.c.meeting_at or (
            column.table is Pitch.__table__ and column.name in {"begin_voting", "end_voting"}
        ):
            return timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=LONDON)
        return timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=timezone.utc)
    if isinstance(column.type, sa.Date):
        if isinstance(value, datetime):
            return value.date()
        return value if isinstance(value, date) else date.fromisoformat(str(value))
    if column is Member.__table__.c.email:
        return normalize_email(str(value))
    return str(value)


def read_workbook(path):
    data = defaultdict(list)
    book = load_workbook(path, read_only=True, data_only=True)
    now = datetime.now(timezone.utc)
    try:
        for sheet in book:
            name = label(sheet.title)
            table_name = SHEET_ALIASES.get(name, name)
            if table_name not in MODELS:
                continue
            table = MODELS[table_name].__table__
            rows = iter(sheet.values)
            headers = next(rows, ())
            columns = {}
            for index, header in enumerate(headers):
                name = column_name(table_name, header)
                legacy_field = (table_name, name) in {("members_tenure", "fund_function"), ("meeting_members", "excused")}
                if name in MANAGED_COLUMNS or (name not in table.c and not legacy_field):
                    continue
                if name in columns.values():
                    raise WorkbookRow(sheet.title, 1, {}).error(f"multiple columns map to {name}")
                columns[index] = name
            if not columns:
                continue
            for number, cells in enumerate(rows, 2):
                row = WorkbookRow(sheet.title, number, {})
                recorded_note = None
                for index, name in columns.items():
                    raw = cells[index] if index < len(cells) else None
                    if raw is None:
                        continue
                    try:
                        if name in table.c:
                            value = cell_value(table.c[name], raw)
                        elif name == "excused":
                            value = boolean_value(raw)
                        else:
                            value = str(raw).strip()
                    except (TypeError, ValueError, OverflowError, InvalidOperation) as error:
                        if name == "vote_recorded" and isinstance(raw, str) and raw.strip()[:1].isalpha():
                            recorded_note = raw
                            continue
                        raise row.error(f"invalid value in {name}") from error
                    if value is not None and value != "":
                        row.values[name] = value
                if recorded_note is not None:
                    feedback = row.values.get("feedback")
                    if not feedback:
                        row.values["feedback"] = recorded_note
                    elif recorded_note.strip() not in feedback:
                        row.values["feedback"] = f"{feedback}\n\n[Workbook vote_recorded note]\n{recorded_note}"
                    row.has_recorded_note = True
                if row.values:
                    if table_name == "pitches":
                        begin, end = row.values.get("begin_voting"), row.values.get("end_voting")
                        row.values.setdefault("pitch_status", bool(begin and end and begin <= now < end))
                    if table_name == "meeting_members":
                        status = row.values.get("attended")
                        excused = row.values.pop("excused", False)
                        if status is None or isinstance(status, bool):
                            row.values["attended"] = "present" if status else "excused" if excused else "absent"
                    data[table_name].append(row)
    finally:
        book.close()
    return data


def deduplicate(table, rows):
    pk = next(iter(table.primary_key.columns)).name
    next_id = max((row.values.get(pk, 0) for row in rows), default=0) + 1
    unique, aliases, by_id, by_content, by_email = [], {}, {}, {}, {}
    for row in rows:
        values = row.values
        if pk not in values:
            values[pk] = next_id
            next_id += 1
        key = values[pk]
        content = tuple(sorted((name, value) for name, value in values.items() if name != pk))
        if key in by_id:
            if by_id[key] != content:
                raise row.error(f"normalized {pk} {key} appears with conflicting values")
            continue
        by_id[key] = content
        if table.name == "members":
            email = values.get("email")
            if email is not None:
                previous = by_email.get(email)
                if previous is not None:
                    raise row.error(f"email is also used by a different member in {previous.sheet} row {previous.number}")
                by_email[email] = row
            unique.append(row)
            continue
        if content in by_content:
            aliases[key] = by_content[content]
        else:
            by_content[content] = key
            unique.append(row)
    return unique, aliases


def deduplicate_composite_key(rows, columns):
    unique = {}
    for row in rows:
        key = tuple(row.values[name] for name in columns)
        previous = unique.setdefault(key, row)
        if previous.values != row.values:
            raise row.error(f"record conflicts with {previous.sheet} row {previous.number}")
    return list(unique.values())


def resolve_asset_listings(rows):
    groups = defaultdict(list)
    for row in rows:
        ticker = row.values.get("lseg_ticker")
        if ticker:
            groups[ticker.casefold()].append(row)
    for ticker, candidates in groups.items():
        if len(candidates) < 2:
            continue
        symbol = ticker.rsplit(":", 1)[-1]
        google = [row.values.get("corrected_google_ticker", "").casefold() for row in candidates]
        matches = [row for row, listing in zip(candidates, google) if symbol in listing.split(":")]
        if len(matches) != 1 or "" in google or len(set(google)) != len(candidates):
            raise candidates[-1].error("conflicting LSEG ticker without a unique matching asset")
        for row in candidates:
            if row is not matches[0]:
                row.values.pop("lseg_exchange", None)
                row.values.pop("lseg_ticker")
                click.echo(f"{row.sheet} row {row.number}: shared LSEG listing kept on row {matches[0].number}.")


def add_fund_functions(data):
    roles = {row.values.get("name", "").casefold() for row in data["fund_function"]}
    for row in data["members_tenure"]:
        role = row.values.get("fund_function")
        if role and role.casefold() not in roles:
            data["fund_function"].append(WorkbookRow(row.sheet, row.number, {"name": role}))
            roles.add(role.casefold())


def reset_sequence(connection, table, pk, largest_id):
    sequence = connection.execute(sa.text("""
        SELECT n.nspname, c.relname, pg_sequence_last_value(c.oid) AS last_value
        FROM pg_class c JOIN pg_namespace n ON c.relnamespace = n.oid
        WHERE c.oid = pg_get_serial_sequence(:table, :column)::regclass
    """), {"table": table, "column": pk}).one_or_none()
    if sequence is None:
        raise click.ClickException(f"{table}.{pk} requires a PostgreSQL sequence.")
    quote = connection.dialect.identifier_preparer.quote
    next_id = max(largest_id, sequence.last_value or 0) + 1
    name = f"{quote(sequence.nspname)}.{quote(sequence.relname)}"
    connection.exec_driver_sql(f"ALTER SEQUENCE {name} RESTART WITH {next_id}")


def foreign_keys(session, table, records, aliases, known_ids, workbook_members, existing_members):
    pk, *other_key_columns = table.primary_key.columns.keys()
    if not other_key_columns:
        known_ids[table.name] = {row.values[pk] for row in records}
    roles = {}
    if table.name == "members_tenure":
        roles = {name.casefold(): key for name, key in session.execute(
            sa.select(FundFunction.name, FundFunction.fund_function_id)
        )}
    deferred = []
    for row in records:
        values = row.values
        role = values.pop("fund_function", None)
        if role:
            key = roles.get(role.casefold())
            if key is None:
                raise row.error("fund function is missing from the database")
            if "fund_function_id" in values and values["fund_function_id"] != key:
                raise row.error("fund function name and ID disagree")
            values["fund_function_id"] = key
        for column in table.columns:
            if column.name not in values and not column.nullable and column.server_default is None:
                raise row.error(f"required column {column.name} is blank or missing")
        for fk in table.foreign_keys:
            column = fk.parent.name
            if column not in values:
                continue
            target = fk.column.table.name
            value = values[column]
            value = aliases.get(target, {}).get(value, value)
            if target not in known_ids:
                known_ids[target] = set(session.scalars(sa.select(fk.column)))
            if value not in known_ids[target]:
                raise row.error(f"{column} refers to missing {target} ID {value}")
            if target == "members":
                check_existing_member(row, column, value, workbook_members, existing_members)
            values[column] = value
            if target == table.name:
                deferred.append({pk: values[pk], column: values.pop(column)})
    return deferred


def check_existing_member(row, column, member_id, workbook_members, existing_members):
    expected = workbook_members.get(member_id)
    if expected and existing_members:
        field = "email" if expected.get("email") else "name"
        actual = getattr(existing_members.get(member_id), field, "") or ""
        if expected.get(field, "").casefold().strip() != actual.casefold().strip():
            raise row.error(f"{column} refers to a different existing member at ID {member_id}")


def validate_pitch_rosters(session, rows, workbook_members, existing_members):
    columns = ("eligible_member_ids", "pitching_member_ids")
    rosters = [row for row in rows if any(column in row.values for column in columns)]
    if not rosters:
        return
    enrolments = defaultdict(set)
    for member_id, year in session.execute(
        sa.select(MemberTenure.member_id, MemberTenure.academic_year)
        .join(Member, Member.member_id == MemberTenure.member_id)
        .where(Member.archived_at.is_(None))
    ):
        enrolments[year.strip().replace("-", "/")].add(member_id)
    for row in rosters:
        try:
            year = normalize_academic_year(row.values.get("effective_year", ""))
        except ValueError as error:
            raise row.error("pitch rosters need a valid effective_year") from error
        for column in columns:
            for member_id in row.values.get(column, ()):
                if member_id not in enrolments[year]:
                    raise row.error(f"{column} refers to member {member_id}, who is not enrolled in {year}")
                check_existing_member(row, column, member_id, workbook_members, existing_members)


def import_data(connection, data):
    if not data:
        raise click.ClickException("The workbook has no recognized worksheets with data.")
    models = MODELS if data.keys() & MEETING_TABLES else {
        name: model for name, model in MODELS.items() if name not in MEETING_TABLES
    }
    table_names = set(sa.inspect(connection).get_table_names())
    missing = (models.keys() | {FundSettings.__tablename__}) - table_names
    if missing:
        raise click.ClickException("Run setup with --schema-only before importing the workbook.")

    # Keep the empty-table check valid even when another database client can write.
    quote = connection.dialect.identifier_preparer.quote
    names = ", ".join(quote(name) for name in sorted(models))
    connection.exec_driver_sql(f"LOCK TABLE {names} IN SHARE ROW EXCLUSIVE MODE")
    with (
        Session(bind=connection, join_transaction_mode="create_savepoint") as session,
        session.begin(),
        legacy_import_without_audit(session.connection()),
    ):
        if session.get(FundSettings, 1) is None:
            raise click.ClickException("Run setup with --schema-only to configure the academic year before importing.")
        configure_academic_year(session)
        populated = {
            name
            for name, model in models.items()
            if session.scalar(sa.select(sa.literal(1)).select_from(model).limit(1))
        }
        if "members_tenure" not in populated and "fund_function" not in populated:
            add_fund_functions(data)
        pending, aliases = {}, {}
        for name, rows in data.items():
            if not rows:
                continue
            if name in populated:
                click.echo(f"Skipped {name}: table already contains data.")
                continue
            table = models[name].__table__
            if len(table.primary_key.columns) > 1:
                pending[name] = rows
                continue
            pending[name], aliases[name] = deduplicate(table, rows)
            if len(pending[name]) < len(rows):
                click.echo(f"{name}: skipped {len(rows) - len(pending[name])} duplicate rows.")
        for row in pending.get("voting_records", ()):
            if row.has_recorded_note:
                click.echo(f"{row.sheet} row {row.number} has a note from vote_recorded in feedback.")
        if "assets" in pending:
            resolve_asset_listings(pending["assets"])
        existing_members, workbook_members = {}, {}
        references_members = pending.keys() & {
            "source_rows", "members_tenure", "voting_records", Pitch.__tablename__, MeetingMember.__tablename__,
        }
        if "members" in populated and data.get("members") and references_members:
            existing_members = {member.member_id: member for member in session.scalars(sa.select(Member))}
            workbook_members = {
                row.values["member_id"]: row.values for row in data["members"] if "member_id" in row.values
            }

        counts, known_ids = {}, {}
        for table in db.metadata.sorted_tables:
            name = table.name
            if name not in pending:
                continue
            records = pending[name]
            updates = foreign_keys(session, table, records, aliases, known_ids, workbook_members, existing_members)
            primary_key = table.primary_key.columns.keys()
            if len(primary_key) > 1:
                records = deduplicate_composite_key(records, primary_key)
                if len(records) < len(pending[name]):
                    click.echo(f"{name}: skipped {len(pending[name]) - len(records)} duplicate rows.")
            model = models[name]
            session.execute(sa.insert(model), [row.values for row in records])
            if updates:
                session.execute(sa.update(model), updates)
            if len(primary_key) == 1:
                reset_sequence(connection, name, primary_key[0], max(known_ids[name]))
            counts[name] = len(records)
        validate_pitch_rosters(session, pending.get("pitches", ()), workbook_members, existing_members)
        refresh_member_activity(session)
        session.flush()
        return counts


@click.command()
@click.argument("workbook", type=click.Path(exists=True, dir_okay=False, readable=True, path_type=Path))
def main(workbook):
    """Load an Excel workbook into the empty tables of griffcontrol."""
    try:
        data = read_workbook(workbook)
        with database.locked_database() as connection:
            counts = import_data(connection, data)
    except (BadZipFile, InvalidFileException) as error:
        raise click.ClickException("Provide a valid .xlsx workbook.") from error
    except DBAPIError as error:
        raise database.database_error(error) from error

    for table, count in counts.items():
        click.echo(f"Imported {count} rows into {table}.")
    click.echo(f"Imported {sum(counts.values())} rows in total.")


if __name__ == "__main__":
    main()
