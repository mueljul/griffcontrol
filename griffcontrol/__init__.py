"""Flask application for administering the student fund."""

import os
import secrets
from datetime import timedelta
from pathlib import Path

from flask import Flask, abort, redirect, send_from_directory
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import generate_password_hash

from models import db
from settings import load_config
from setup.database import database_url
from setup.setup_db import PASSWORD_METHOD


BRAND_IMAGES = {
    "fund": ("griff-logo.webp", "fund-mark.png"),
    "university": ("university-of-york-white.svg", "university-mark.png"),
    "campus": ("griff-home-hero.webp", "campus.jpg"),
}


def create_app(config=None):
    settings = load_config()
    app_settings = settings.get("app", {})
    auth_settings = settings.get("auth", {})
    smtp = settings.get("smtp", {})

    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=app_settings.get("secret_key") or os.environ.get("GRIFFCONTROL_SECRET_KEY"),
        GRIFFCONTROL_PUBLIC_URL=app_settings.get("public_url", os.environ.get("GRIFFCONTROL_PUBLIC_URL")),
        GRIFFCONTROL_SMTP_HOST=smtp.get("host", os.environ.get("GRIFFCONTROL_SMTP_HOST")),
        GRIFFCONTROL_SMTP_PORT=smtp.get("port", os.environ.get("GRIFFCONTROL_SMTP_PORT", "465")),
        GRIFFCONTROL_SMTP_FROM=smtp.get("from_address", os.environ.get("GRIFFCONTROL_SMTP_FROM")),
        GRIFFCONTROL_SMTP_USERNAME=smtp.get("username", os.environ.get("GRIFFCONTROL_SMTP_USERNAME")),
        GRIFFCONTROL_SMTP_PASSWORD=smtp.get("password", os.environ.get("GRIFFCONTROL_SMTP_PASSWORD")),
        GRIFFCONTROL_SMTP_TIMEOUT=smtp.get("timeout_seconds", 5),
        PASSWORD_LINK_HOURS=auth_settings.get("password_link_hours", 24),
        RESET_INTERVAL_MINUTES=auth_settings.get("reset_interval_minutes", 10),
        SQLALCHEMY_DATABASE_URI=database_url(settings=settings),
        SQLALCHEMY_ENGINE_OPTIONS={"hide_parameters": True},
        SESSION_COOKIE_NAME=app_settings.get("cookie_name", "griffcontrol_session"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=app_settings.get("secure_cookie", os.environ.get("GRIFFCONTROL_LOCAL_HTTP") != "1"),
        PERMANENT_SESSION_LIFETIME=timedelta(hours=app_settings.get("session_hours", 8)),
        SESSION_REFRESH_EACH_REQUEST=False,
        MAX_CONTENT_LENGTH=app_settings.get("max_request_bytes", 64 * 1024),
    )
    if config is not None:
        app.config.update(config)
    if not app.config["SECRET_KEY"]:
        raise RuntimeError("Set [app].secret_key in the Griffcontrol config file.")

    db.init_app(app)
    CSRFProtect(app)
    app.config["SIGN_IN_DUMMY_HASH"] = generate_password_hash(secrets.token_hex(32), PASSWORD_METHOD)

    from .auth import auth, home_url
    from .control import control
    from .member_portal import member_portal

    app.register_blueprint(auth)
    app.register_blueprint(control)
    app.register_blueprint(member_portal)

    @app.get("/")
    def index():
        return redirect(home_url())

    @app.get("/brand/<image>")
    def brand_image(image):
        if image not in BRAND_IMAGES:
            abort(404)
        original, placeholder = BRAND_IMAGES[image]
        directory = Path(app.instance_path) / "brand"
        if (directory / original).is_file():
            return send_from_directory(directory, original)
        return app.send_static_file(f"brand/{placeholder}")

    @app.after_request
    def protect_response(response):
        if response.mimetype == "text/html":
            response.headers["Cache-Control"] = "no-store"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
            )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    return app
