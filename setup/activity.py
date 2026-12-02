"""Keep member activity and university year in sync with enrolments."""

import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

import sqlalchemy as sa

from models import FundSettings


LONDON = ZoneInfo("Europe/London")
FIRST_ACADEMIC_YEAR = 2017


def academic_year_label(start):
    return f"{start}/{(start + 1) % 100:02d}"


def current_academic_year(on_date=None):
    today = on_date or datetime.now(LONDON).date()
    start = today.year if today >= date(today.year, 9, 15) else today.year - 1
    return academic_year_label(start)


def academic_year_choices(current_year):
    latest_start = int(current_year[:4]) + 1
    return [(label, label) for label in map(academic_year_label, range(FIRST_ACADEMIC_YEAR, latest_start + 1))]


def normalize_academic_year(value):
    match = re.fullmatch(r"([0-9]{4})[-/]([0-9]{2})", value.strip())
    if match is None or (int(match[1]) + 1) % 100 != int(match[2]):
        raise ValueError("Enter an academic year such as 2026/27.")
    return f"{match[1]}/{match[2]}"


def configure_academic_year(session):
    year = session.scalar(sa.text("SELECT griffcontrol_current_academic_year()"))
    settings = session.get(FundSettings, 1)
    if settings is None:
        session.add(FundSettings(settings_id=1, academic_year=year))
    else:
        settings.academic_year = year
    session.flush()


def refresh_member_activity(session):
    session.execute(sa.text("SELECT griffcontrol_refresh_member_activity(NULL)"))


def backfill_university_years(connection):
    connection.exec_driver_sql("""
        WITH calculated AS (
            SELECT t.member_year_id, griffcontrol_university_year(m.first_academic_year, t.academic_year) AS year
            FROM members_tenure AS t LEFT JOIN members AS m ON m.member_id = t.member_id
        )
        UPDATE members_tenure AS t SET university_year = calculated.year
        FROM calculated
        WHERE t.member_year_id = calculated.member_year_id AND t.university_year IS DISTINCT FROM calculated.year
    """)


def ensure_activity_triggers(connection):
    # Lock members before reading tenure so a concurrent edit does not leave stale activity.
    functions = {
        "griffcontrol_current_academic_year()": """
            CREATE OR REPLACE FUNCTION griffcontrol_current_academic_year() RETURNS text
            LANGUAGE sql STABLE AS $$
                WITH local_date AS (
                    SELECT (CURRENT_TIMESTAMP AT TIME ZONE 'Europe/London')::date AS today
                ), year_start AS (
                    SELECT EXTRACT(year FROM today)::integer -
                           CASE WHEN to_char(today, 'MMDD') < '0915' THEN 1 ELSE 0 END AS start_year
                    FROM local_date
                )
                SELECT start_year::text || '/' || lpad(mod(start_year + 1, 100)::text, 2, '0')
                FROM year_start;
            $$
        """,
        "griffcontrol_refresh_member_activity(integer[])": """
            CREATE OR REPLACE FUNCTION griffcontrol_refresh_member_activity(target_members integer[]) RETURNS void
            LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM member_id FROM members
                WHERE target_members IS NULL OR member_id = ANY(target_members)
                ORDER BY member_id FOR NO KEY UPDATE;

                WITH activity AS (
                    SELECT m.member_id, m.archived_at IS NULL AND EXISTS (
                        SELECT 1 FROM members_tenure AS tenure
                        WHERE tenure.member_id = m.member_id
                          AND replace(btrim(tenure.academic_year), '-', '/') = griffcontrol_current_academic_year()
                          AND (tenure.left_on IS NULL OR tenure.left_on > (CURRENT_TIMESTAMP AT TIME ZONE 'Europe/London')::date)
                    ) AS active
                    FROM members AS m
                    WHERE target_members IS NULL OR m.member_id = ANY(target_members)
                )
                UPDATE members AS m SET active = activity.active
                FROM activity
                WHERE m.member_id = activity.member_id AND m.active IS DISTINCT FROM activity.active;
            END;
            $$
        """,
        "griffcontrol_refresh_tenure_activity()": """
            CREATE OR REPLACE FUNCTION griffcontrol_refresh_tenure_activity() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    PERFORM griffcontrol_refresh_member_activity(ARRAY[NEW.member_id]);
                ELSIF TG_OP = 'DELETE' THEN
                    PERFORM griffcontrol_refresh_member_activity(ARRAY[OLD.member_id]);
                ELSIF TG_OP = 'TRUNCATE' THEN
                    PERFORM griffcontrol_refresh_member_activity(NULL);
                ELSE
                    PERFORM griffcontrol_refresh_member_activity(ARRAY[OLD.member_id, NEW.member_id]);
                END IF;
                RETURN NULL;
            END;
            $$
        """,
        "griffcontrol_refresh_year_activity()": """
            CREATE OR REPLACE FUNCTION griffcontrol_refresh_year_activity() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM griffcontrol_refresh_member_activity(NULL);
                RETURN NULL;
            END;
            $$
        """,
        "griffcontrol_university_year(text, text)": """
            CREATE OR REPLACE FUNCTION griffcontrol_university_year(first_year text, enrolment_year text) RETURNS integer
            LANGUAGE sql IMMUTABLE STRICT AS $$
                WITH parts AS (
                    SELECT regexp_match(btrim(first_year), '^([0-9]{4})[-/]([0-9]{2})$') AS first_parts,
                           regexp_match(btrim(enrolment_year), '^([0-9]{4})[-/]([0-9]{2})$') AS enrolment_parts
                ), years AS (
                    SELECT first_parts[1]::integer AS first_start, first_parts[2]::integer AS first_end,
                           enrolment_parts[1]::integer AS enrolment_start, enrolment_parts[2]::integer AS enrolment_end
                    FROM parts
                )
                SELECT CASE WHEN enrolment_start >= first_start
                             AND first_end = mod(first_start + 1, 100)
                             AND enrolment_end = mod(enrolment_start + 1, 100)
                            THEN enrolment_start - first_start + 1 END
                FROM years;
            $$
        """,
        "griffcontrol_set_tenure_university_year()": """
            CREATE OR REPLACE FUNCTION griffcontrol_set_tenure_university_year() RETURNS trigger
            LANGUAGE plpgsql AS $$
            DECLARE
                first_year text;
            BEGIN
                SELECT first_academic_year INTO first_year
                FROM members WHERE member_id = NEW.member_id FOR NO KEY UPDATE;
                NEW.university_year := griffcontrol_university_year(first_year, NEW.academic_year);
                RETURN NEW;
            END;
            $$
        """,
        "griffcontrol_refresh_university_years()": """
            CREATE OR REPLACE FUNCTION griffcontrol_refresh_university_years() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                UPDATE members_tenure
                SET university_year = griffcontrol_university_year(NEW.first_academic_year, academic_year)
                WHERE member_id = NEW.member_id
                  AND university_year IS DISTINCT FROM griffcontrol_university_year(NEW.first_academic_year, academic_year);
                RETURN NULL;
            END;
            $$
        """,
    }
    for name, definition in functions.items():
        current_body = connection.scalar(
            sa.text("SELECT prosrc FROM pg_proc WHERE oid = to_regprocedure(:name)"), {"name": name}
        )
        if current_body != definition.split("$$", 2)[1]:
            connection.exec_driver_sql(definition)

    existing = set(connection.execute(sa.text("""
        SELECT tgrelid::regclass::text, tgname FROM pg_trigger
        WHERE NOT tgisinternal AND tgrelid IN ('members'::regclass, 'members_tenure'::regclass, 'fund_settings'::regclass)
    """)))
    triggers = (
        (
            "members_tenure",
            "griffcontrol_tenure_activity",
            "AFTER INSERT OR UPDATE OF member_id, academic_year OR DELETE",
            "ROW",
            "griffcontrol_refresh_tenure_activity",
        ),
        (
            "members_tenure",
            "griffcontrol_departure_activity",
            "AFTER UPDATE OF left_on",
            "ROW",
            "griffcontrol_refresh_tenure_activity",
        ),
        (
            "members_tenure",
            "griffcontrol_truncate_tenure_activity",
            "AFTER TRUNCATE",
            "STATEMENT",
            "griffcontrol_refresh_tenure_activity",
        ),
        (
            "fund_settings",
            "griffcontrol_year_activity",
            "AFTER INSERT OR UPDATE OF academic_year OR DELETE",
            "ROW",
            "griffcontrol_refresh_year_activity",
        ),
        (
            "members_tenure",
            "griffcontrol_tenure_university_year",
            "BEFORE INSERT OR UPDATE OF member_id, academic_year, university_year",
            "ROW",
            "griffcontrol_set_tenure_university_year",
        ),
        (
            "members",
            "griffcontrol_first_academic_year_changed",
            "AFTER UPDATE OF first_academic_year",
            "ROW WHEN (OLD.first_academic_year IS DISTINCT FROM NEW.first_academic_year)",
            "griffcontrol_refresh_university_years",
        ),
    )
    for table, name, events, scope, function in triggers:
        if (table, name) not in existing:
            connection.exec_driver_sql(f"""
                CREATE TRIGGER {name} {events} ON {table}
                FOR EACH {scope} EXECUTE FUNCTION {function}()
            """)
