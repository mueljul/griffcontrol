"""Drop all user tables in the Griffcontrol database in one transaction."""

import click
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from setup import database


@click.command()
@click.option("--yes", is_flag=True, help="Confirm that all table data should be deleted.")
def main(yes):
    """Delete all user tables from the configured database."""
    name = database.database_name()
    try:
        with database.locked_database() as connection:
            inspector = sa.inspect(connection)
            quote = connection.dialect.identifier_preparer.quote
            tables = [
                f"{quote(schema)}.{quote(table)}"
                for schema in inspector.get_schema_names()
                if schema != "information_schema" and not schema.startswith("pg_")
                for table in inspector.get_table_names(schema=schema)
            ]
            if not tables:
                click.echo(f"{name} has no user tables.")
                return
            if not yes:
                click.confirm(
                    f"Permanently delete all {len(tables)} tables and their data from {name}?",
                    abort=True,
                )
            connection.exec_driver_sql(f"DROP TABLE {', '.join(tables)}")
    except DBAPIError as error:
        raise database.database_error(error) from error

    click.echo(f"Dropped {len(tables)} tables from {name}.")


if __name__ == "__main__":
    main()
