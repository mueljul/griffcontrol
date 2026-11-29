"""PostgreSQL connection and transaction helpers for the setup commands."""

import os
from contextlib import contextmanager

import click
import sqlalchemy as sa
from sqlalchemy.engine import URL

from settings import load_config


DATABASE = "griffcontrol"


def database_url(name=None, *, settings=None):
    if settings is None:
        settings = load_config()
    options = settings.get("database", {})
    query = {"sslmode": options["sslmode"]} if "sslmode" in options else {}
    return URL.create(
        "postgresql+psycopg2",
        database=name or options.get("name", DATABASE),
        host=options.get("host", os.environ.get("PGHOST", "localhost")),
        port=options.get("port"),
        username=options.get("user"),
        password=options.get("password"),
        query=query,
    )


def database_name():
    return database_url().database


def postgres_env():
    url = database_url()
    env = os.environ.copy()
    for key, value in {
        "PGHOST": url.host, "PGPORT": url.port, "PGUSER": url.username,
        "PGPASSWORD": url.password, "PGSSLMODE": url.query.get("sslmode"),
    }.items():
        if value is not None:
            env[key] = str(value)
    return env


@contextmanager
def locked_database(name=None):
    engine = sa.create_engine(database_url(name), hide_parameters=True)
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("SELECT pg_advisory_xact_lock(782574166, 1)"))
            yield connection
    finally:
        engine.dispose()


def database_error(error):
    diagnostic = getattr(error.orig, "diag", None)
    message = getattr(diagnostic, "message_primary", None) or "Could not connect to PostgreSQL."
    return click.ClickException(message)
