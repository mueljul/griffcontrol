"""Create a PostgreSQL recovery archive and restore it into an empty database."""

import os
import shutil
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile

import click
import sqlalchemy as sa
from psycopg2.extensions import make_dsn
from sqlalchemy.exc import DBAPIError

from setup import database
from setup.setup_db import ensure_database


POSTGRES_APP_BIN = Path("/Applications/Postgres.app/Contents/Versions/latest/bin")

# A fresh database can have the default public schema and built-in objects.
EXISTING_OBJECTS = sa.text("""
    SELECT EXISTS (
        SELECT 1 FROM pg_namespace
        WHERE nspname NOT IN ('public', 'information_schema') AND nspname !~ '^pg_'
        UNION ALL
        SELECT 1 FROM pg_depend
        WHERE refclassid = 'pg_namespace'::regclass AND refobjid = to_regnamespace('public')
        UNION ALL SELECT 1 FROM pg_extension WHERE extname <> 'plpgsql'
        UNION ALL SELECT 1 FROM pg_largeobject_metadata
        UNION ALL SELECT 1 FROM pg_event_trigger
        UNION ALL SELECT 1 FROM pg_publication
        UNION ALL SELECT 1 FROM pg_foreign_data_wrapper
        UNION ALL SELECT 1 FROM pg_default_acl
    )
""")


def run_postgres(tool, *args, stdout=None):
    binary = shutil.which(tool)
    if binary is None:
        fallback = POSTGRES_APP_BIN / tool
        if not os.access(fallback, os.X_OK):
            raise click.ClickException(f"Could not find {tool}. Add the PostgreSQL client tools to PATH.")
        binary = str(fallback)

    try:
        subprocess.run([binary, *args], env=database.postgres_env(), stdout=stdout, check=True)
    except subprocess.CalledProcessError as error:
        raise click.ClickException(f"{tool} failed with exit status {error.returncode}.") from error
    except OSError as error:
        raise click.ClickException(f"Could not run {tool}: {error.strerror}.") from error


def dump_database(output, database_name=None):
    """Create a private custom-format archive from a consistent database snapshot."""
    database_name = database_name or database.database_name()
    output = Path(output).expanduser()
    if output.exists() or output.is_symlink():
        raise click.ClickException(f"Backup file already exists: {output}")
    try:
        with NamedTemporaryFile(dir=output.parent, prefix=".griffcontrol-backup-") as archive:
            run_postgres("pg_dump", "--format=custom", "--dbname", make_dsn(dbname=database_name), stdout=archive)
            os.fsync(archive.fileno())
            # Publish the complete archive without replacing an existing file.
            os.link(archive.name, output)
    except FileExistsError as error:
        raise click.ClickException(f"Backup file already exists: {output}") from error
    except OSError as error:
        raise click.ClickException(f"Could not write {output}: {error.strerror}.") from error


def restore_database(archive, database_name=None):
    """Restore an archive in one transaction, creating the destination database if needed."""
    database_name = database_name or database.database_name()
    archive = Path(archive).expanduser().resolve()
    run_postgres("pg_restore", "--list", str(archive), stdout=subprocess.DEVNULL)
    try:
        ensure_database(database_name)
        with database.locked_database(database_name) as connection:
            if connection.scalar(EXISTING_OBJECTS):
                raise click.ClickException(
                    f"Database {database_name} already contains schema objects. Choose an empty recovery database."
                )
            if connection.scalar(sa.text("SELECT to_regnamespace('public')")) is None:
                # pg_restore expects the default schema that initdb normally provides.
                with connection.engine.begin() as bootstrap:
                    bootstrap.exec_driver_sql("CREATE SCHEMA public AUTHORIZATION pg_database_owner")
                    bootstrap.exec_driver_sql("GRANT USAGE ON SCHEMA public TO PUBLIC")
            run_postgres(
                "pg_restore", "--single-transaction", "--exit-on-error",
                "--dbname", make_dsn(dbname=database_name), str(archive),
            )
    except DBAPIError as error:
        raise database.database_error(error) from error


@click.group()
def main():
    """Create or restore a full Griffcontrol database backup."""


@main.command()
@click.argument("file", type=click.Path(path_type=Path, dir_okay=False))
@click.option("--database", "database_name", type=str, default=database.database_name, show_default="configured database", help="Source database.")
def dump(file, database_name):
    """Write a complete PostgreSQL archive to FILE."""
    dump_database(file, database_name)
    click.echo(f"Backed up {database_name} to {file}.")


@main.command()
@click.argument("file", type=click.Path(path_type=Path, exists=True, dir_okay=False, readable=True))
@click.option("--database", "database_name", type=str, default=database.database_name, show_default="configured database", help="Destination database.")
def restore(file, database_name):
    """Load FILE into an empty PostgreSQL database."""
    restore_database(file, database_name)
    click.echo(f"Restored {database_name} from {file}.")


if __name__ == "__main__":
    main()
