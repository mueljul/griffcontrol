"""Set up the Griffcontrol database."""

import sys
from string import punctuation

import click
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from werkzeug.security import generate_password_hash

from models import Account, Admin, parse_email
from setup import database
from setup.activity import configure_academic_year
from setup.audit import set_audit_context
from setup.schema import SchemaError, ensure_schema


PASSWORD_METHOD = "scrypt:65536:8:2"
MIN_PASSWORD_LENGTH = 8
MIN_PASSWORD_SPECIAL_CHARACTERS = 2


def ensure_database(database_name=None):
    database_name = database_name or database.database_name()
    engine = sa.create_engine(
        database.database_url("postgres"), isolation_level="AUTOCOMMIT", hide_parameters=True
    )
    try:
        with engine.connect() as connection:
            if connection.dialect.server_version_info < (15,):
                raise click.ClickException("Griffcontrol requires PostgreSQL 15 or newer.")
            exists = connection.scalar(
                sa.text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": database_name}
            )
            if exists:
                return
            name = connection.dialect.identifier_preparer.quote(database_name)
            try:
                connection.exec_driver_sql(f"CREATE DATABASE {name}")
            except DBAPIError as error:
                if getattr(error.orig, "pgcode", None) != "42P04":  # duplicate_database
                    raise
    finally:
        engine.dispose()


def login_email(value):
    try:
        return parse_email(value)
    except ValueError as error:
        raise click.BadParameter(str(error)) from error


def validate_password(value):
    if (
        len(value) < MIN_PASSWORD_LENGTH
        or sum(character in punctuation for character in value) < MIN_PASSWORD_SPECIAL_CHARACTERS
    ):
        raise click.BadParameter(
            f"Use at least {MIN_PASSWORD_LENGTH} characters, including at least "
            f"{MIN_PASSWORD_SPECIAL_CHARACTERS} special characters such as ! or @."
        )
    return value


def prompt_credentials():
    if not sys.stdin.isatty():
        raise click.ClickException("Run the first setup in a terminal to enter Superadmin credentials.")

    name = click.prompt("First Superadmin name").strip()
    while not name:
        click.echo("Enter a name.")
        name = click.prompt("First Superadmin name").strip()

    email = click.prompt("First Superadmin email", value_proc=login_email)
    password = click.prompt(
        "First Superadmin password", hide_input=True, confirmation_prompt=True, value_proc=validate_password
    )

    return name, email, generate_password_hash(password, method=PASSWORD_METHOD)


def bootstrap_superadmin(session):
    configured = session.scalar(
        sa.select(Account.account_id)
        .join(Account.admin)
        .where(Admin.privilege == "Superadmin")
        .limit(1)
    )
    if configured is not None:
        return None

    name, email, password_hash = prompt_credentials()
    if session.scalar(sa.select(Account.account_id).where(Account.email == email)) is not None:
        raise click.ClickException("That email already has a sign-in account.")
    existing_admins = session.scalars(
        sa.select(Admin).where(Admin.name == name, Admin.privilege == "Superadmin")
    ).all()
    if len(existing_admins) > 1:
        raise click.ClickException(f"More than one existing Superadmin has the name {name!r}.")

    admin = existing_admins[0] if existing_admins else Admin(name=name, privilege="Superadmin")
    session.add(Account(admin=admin, email=email, password_hash=password_hash))
    session.flush()
    return email


def initialize(schema_only=False):
    ensure_database()
    with database.locked_database() as connection:
        set_audit_context(connection, {"source": "setup.setup_db"})
        ensure_schema(connection)
        with Session(bind=connection, join_transaction_mode="create_savepoint") as session, session.begin():
            configure_academic_year(session)
            if schema_only:
                return None
            return bootstrap_superadmin(session)


@click.command()
@click.option("--schema-only", is_flag=True, help="Create the schema before importing legacy data.")
def main(schema_only):
    """Set up the database and prompt for the first Superadmin."""
    try:
        email = initialize(schema_only)
    except DBAPIError as error:
        raise database.database_error(error) from error
    except SchemaError as error:
        raise click.ClickException(str(error)) from error

    click.echo(f"Database {database.database_name()} is ready.")
    if email is not None:
        click.echo(f"Superadmin sign-in email: {email}")


if __name__ == "__main__":
    main()
