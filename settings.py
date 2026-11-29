"""Read the deployment settings shared by Flask and the database commands."""

import os
import tomllib
from functools import cache
from pathlib import Path

from click import ClickException


DEFAULT_CONFIG = Path(__file__).with_name("config.toml")
FIELDS = {
    "database": {"name": str, "host": str, "port": int, "user": str, "password": str, "sslmode": str},
    "app": {
        "secret_key": str, "public_url": str, "secure_cookie": bool, "cookie_name": str,
        "session_hours": int, "max_request_bytes": int,
    },
    "auth": {"password_link_hours": int, "reset_interval_minutes": int},
    "smtp": {"host": str, "port": int, "from_address": str, "username": str, "password": str, "timeout_seconds": int},
}


def load_config():
    external_path = os.environ.get("GRIFFCONTROL_CONFIG")
    path = Path(external_path).expanduser().resolve() if external_path else DEFAULT_CONFIG
    return read_config(path, required=bool(external_path))


@cache
def read_config(path, *, required):
    try:
        with path.open("rb") as file:
            config = tomllib.load(file)
    except FileNotFoundError as error:
        if required:
            raise ClickException(f"Config file not found: {path}") from error
        return {}
    except tomllib.TOMLDecodeError:
        raise ClickException(f"Invalid TOML in {path}.") from None
    except OSError as error:
        raise ClickException(f"Could not read {path}: {error.strerror}") from error

    for section, entries in config.items():
        if section not in FIELDS or not isinstance(entries, dict):
            raise ClickException(f"Unknown or invalid config section [{section}] in {path}.")
        for key, value in entries.items():
            expected = FIELDS[section].get(key)
            if expected is None:
                raise ClickException(f"Unknown config setting {section}.{key} in {path}.")
            if type(value) is not expected:
                kind = {str: "text", int: "an integer", bool: "true or false"}[expected]
                raise ClickException(f"{section}.{key} must be {kind} in {path}.")
            if expected is int and (value <= 0 or (key == "port" and value > 65535)):
                raise ClickException(f"Invalid value for {section}.{key} in {path}.")
            if section == "database" and key in {"name", "host"} and not value.strip():
                raise ClickException(f"{section}.{key} cannot be blank in {path}.")
    return config
