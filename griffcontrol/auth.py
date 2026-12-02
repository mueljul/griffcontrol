"""Email sign-in and one-time password setup."""

import re
import secrets
import smtplib
import ssl
from datetime import timedelta
from email.message import EmailMessage
from hashlib import sha256
from urllib.parse import urlsplit
import sqlalchemy as sa
from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import undefer
from werkzeug.security import check_password_hash, generate_password_hash

from .audit import identify_write
from .forms import ChangePasswordForm, LoginForm, PasswordResetRequestForm, SetPasswordForm
from models import Account, AccountToken, Member, MemberTenure, db, normalize_email, parse_email
from setup.activity import normalize_academic_year
from setup.setup_db import PASSWORD_METHOD


auth = Blueprint("auth", __name__)
ADMIN_PRIVILEGES = ("Admin", "Superadmin")
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


def chosen_year(value):
    if not value:
        return g.academic_year
    try:
        year = normalize_academic_year(value)
    except ValueError as error:
        abort(400, description=str(error))
    if year not in dict(g.year_choices):
        abort(400, description="Select an academic year from the available range.")
    return year


def tenure_year():
    return sa.func.replace(sa.func.btrim(MemberTenure.academic_year), "-", "/")


def enrolled_in(year, on_day=None):
    tenure = sa.select(MemberTenure.member_year_id).where(
        MemberTenure.member_id == Member.member_id, tenure_year() == year
    )
    if on_day is not None:
        tenure = tenure.where(sa.or_(MemberTenure.left_on.is_(None), MemberTenure.left_on > on_day))
    return tenure.exists()


def member_is_active(member):
    london_day = sa.cast(sa.func.timezone("Europe/London", sa.func.now()), sa.Date)
    return member.archived_at is None and db.session.scalar(
        sa.select(enrolled_in(sa.func.griffcontrol_current_academic_year(), london_day))
        .where(Member.member_id == member.member_id)
    ) is True


def active_admin(role):
    return role if role and role.status == "active" and role.privilege in ADMIN_PRIVILEGES else None


def member_privilege(member):
    role = active_admin(member.admin_role)
    return role.privilege if role else "Member"


def account_for_member(member_id, *, lock=False):
    query = sa.select(Account).where(Account.member_id == member_id)
    return db.session.scalar(query.with_for_update() if lock else query)


def account_access(account):
    member = account.member
    if member is None:
        return None, active_admin(account.admin)
    if account.email == normalize_email(member.email) and member_is_active(member):
        return member, active_admin(member.admin_role)
    return None, None


def home_url():
    if g.admin:
        return url_for("control.index")
    if g.member:
        return url_for("member_portal.index")
    return url_for("auth.login")


@auth.before_app_request
def load_account():
    g.account = g.admin = g.member = None
    account_id = session.get("account_id")
    if account_id is None:
        return
    account = db.session.get(Account, account_id)
    if account is not None and session.get("session_version") == account.session_version:
        g.member, g.admin = account_access(account)
        if g.member or g.admin:
            g.account = account
            g.account_session_version = account.session_version
            return
    session.clear()


@auth.route("/login", methods=["GET", "POST"])
def login():
    if g.account is not None:
        return redirect(home_url())
    form = LoginForm()
    if form.validate_on_submit():
        account = db.session.scalar(
            sa.select(Account).options(undefer(Account.password_hash)).where(
                Account.email == normalize_email(form.email.data)
            )
        )
        password_hash = account.password_hash if account is not None else current_app.config["SIGN_IN_DUMMY_HASH"]
        if check_password_hash(password_hash, form.password.data) and account is not None:
            g.member, g.admin = account_access(account)
            if g.member or g.admin:
                session.clear()
                session.update(account_id=account.account_id, session_version=account.session_version)
                session.permanent = True
                return redirect(home_url())
        flash("Unable to sign in. Check your details or ask an administrator for account access.", "error")
    return render_template("login.html", form=form)


@auth.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


def invalidate_tokens(target, now):
    db.session.execute(sa.update(AccountToken).where(target, AccountToken.used_at.is_(None)).values(used_at=now))


def retire_member_access(member, account):
    now = db.session.scalar(sa.select(sa.func.clock_timestamp()))
    invalidate_tokens(AccountToken.member_id == member.member_id, now)
    if account is not None:
        account.session_version += 1


def issue_password_link(*, member=None, account=None, supersede=True):
    """Issue a private link after the caller authorizes and locks its target."""
    privilege = member_privilege(member) if member is not None else account.admin.privilege
    try:
        email = parse_email(member.email if member is not None else account.email)
    except ValueError:
        abort(409, description="Set a valid contact email before creating a password link.")
    own = account_for_member(member.member_id) if member is not None else account
    email_in_use = db.session.scalar(sa.select(Account.account_id).where(Account.email == email))
    if email_in_use is not None and (own is None or email_in_use != own.account_id):
        abort(409, description="This email already belongs to a different sign-in account.")

    now = db.session.scalar(sa.select(sa.func.clock_timestamp()))
    member_id = member.member_id if member is not None else None
    account_id = account.account_id if account is not None else None
    target = AccountToken.member_id == member_id if member is not None else AccountToken.account_id == account_id
    if supersede:
        invalidate_tokens(target, now)
    else:
        cutoff = now - timedelta(minutes=current_app.config["RESET_INTERVAL_MINUTES"])
        if db.session.scalar(sa.select(sa.select(AccountToken.token_id).where(
            target, AccountToken.date_created > cutoff,
        ).exists())):
            return None
    raw = secrets.token_urlsafe(32)
    lifetime = timedelta(hours=current_app.config["PASSWORD_LINK_HOURS"])
    db.session.add(AccountToken(
        member_id=member_id, account_id=account_id, email=email, privilege=privilege,
        expires_at=now + lifetime, token_digest=sha256(raw.encode()).hexdigest(),
    ))
    db.session.commit()
    base = (current_app.config.get("GRIFFCONTROL_PUBLIC_URL") or request.host_url).rstrip("/")
    link = f"{base}{url_for('auth.set_password')}#{raw}"
    return link, email


def redeem_token(raw, password):
    if not TOKEN_PATTERN.fullmatch(raw):
        return False
    token = db.session.scalar(sa.select(AccountToken).where(AccountToken.token_digest == sha256(raw.encode()).hexdigest()))
    if token is None or token.used_at is not None:
        return False

    member = None
    if token.member_id is not None:
        member = db.session.get(Member, token.member_id, with_for_update=True)
        if member is None or not member_is_active(member):
            return False
        email, privilege, name = normalize_email(member.email), member_privilege(member), member.name
        account = account_for_member(member.member_id, lock=True)
    else:
        account = db.session.get(Account, token.account_id, with_for_update=True)
        if account is None or account.member_id is not None or active_admin(account.admin) is None:
            return False
        email, privilege, name = account.email, account.admin.privilege, account.admin.name

    token = db.session.get(AccountToken, token.token_id, with_for_update=True, populate_existing=True)
    now = db.session.scalar(sa.select(sa.func.clock_timestamp()))
    if token is None or token.used_at is not None or token.expires_at <= now:
        return False
    if token.email != email or token.privilege != privilege:
        return False
    owns_email = db.session.scalar(sa.select(Account.account_id).where(Account.email == email))
    if owns_email is not None and (account is None or account.account_id != owns_email):
        return False

    password_hash = generate_password_hash(password, PASSWORD_METHOD)
    now = db.session.scalar(sa.select(sa.func.clock_timestamp()))
    if token.expires_at <= now:
        return False
    identify_write("auth.set_password", account=account, actor_name=name)
    if account is None:
        account = Account(member_id=member.member_id, email=email, password_hash=password_hash, email_verified_at=now)
        db.session.add(account)
        db.session.flush()
        identify_write("auth.set_password", account=account, actor_name=name)
    else:
        account.email = email
        account.password_hash = password_hash
        account.email_verified_at = now
        account.session_version += 1
    target = AccountToken.member_id == member.member_id if member is not None else AccountToken.account_id == account.account_id
    invalidate_tokens(target, now)
    db.session.commit()
    return True


@auth.route("/set-password", methods=["GET", "POST"])
def set_password():
    form = SetPasswordForm()
    if form.validate_on_submit():
        try:
            success = redeem_token(form.token.data, form.password.data)
        except IntegrityError as error:
            db.session.rollback()
            if getattr(error.orig, "pgcode", None) != "23505":
                raise
            success = False
        if success:
            session.clear()
            flash("Password saved. Sign in with your email and new password.", "success")
            return redirect(url_for("auth.login"))
        form.token.errors.append("This link is no longer valid. Request a new one.")
    return render_template("set_password.html", form=form), 422 if form.errors else 200


@auth.route("/change-password", methods=["GET", "POST"])
def change_password():
    if g.member is None:
        if g.account is not None:
            abort(403)
        return redirect(url_for("auth.login"))

    form = ChangePasswordForm()
    if form.validate_on_submit():
        member = db.session.get(Member, g.member.member_id, with_for_update=True, populate_existing=True)
        account = db.session.get(
            Account, g.account.account_id, options=(undefer(Account.password_hash),),
            with_for_update=True, populate_existing=True,
        )
        if (member is None or account is None or not member_is_active(member)
                or account.email != normalize_email(member.email) or account.session_version != g.account_session_version):
            abort(403)
        if check_password_hash(account.password_hash, form.current_password.data):
            identify_write("auth.change_password", admin=g.admin, account=account, actor_name=member.name)
            account.password_hash = generate_password_hash(form.password.data, PASSWORD_METHOD)
            retire_member_access(member, account)
            db.session.commit()
            session.clear()
            flash("Password changed. Sign in with your new password.", "success")
            return redirect(url_for("auth.login"))
        form.current_password.errors.append("The current password is incorrect.")
    return render_template("change_password.html", form=form), 422 if form.errors else 200


def reset_email_available():
    config = current_app.config
    try:
        public_url = urlsplit(config.get("GRIFFCONTROL_PUBLIC_URL") or "")
    except ValueError:
        return False
    return bool(public_url.scheme == "https" and public_url.hostname
                and config.get("GRIFFCONTROL_SMTP_HOST") and config.get("GRIFFCONTROL_SMTP_FROM"))


def send_reset_email(link, email):
    config = current_app.config
    message = EmailMessage()
    message["From"] = config["GRIFFCONTROL_SMTP_FROM"]
    message["To"] = email
    message["Subject"] = "Reset your Griffcontrol password"
    hours = config["PASSWORD_LINK_HOURS"]
    lifetime = "1 hour" if hours == 1 else f"{hours} hours"
    message.set_content(
        f"Use this one-time link to reset your Griffcontrol password. It expires in {lifetime}.\n\n"
        f"{link}\n\nIf you did not request a reset, you can ignore this email."
    )
    try:
        with smtplib.SMTP_SSL(config["GRIFFCONTROL_SMTP_HOST"], int(config["GRIFFCONTROL_SMTP_PORT"]),
                              timeout=config["GRIFFCONTROL_SMTP_TIMEOUT"], context=ssl.create_default_context()) as smtp:
            if config.get("GRIFFCONTROL_SMTP_USERNAME"):
                smtp.login(config["GRIFFCONTROL_SMTP_USERNAME"], config["GRIFFCONTROL_SMTP_PASSWORD"] or "")
            smtp.send_message(message)
    except (OSError, ValueError):
        current_app.logger.warning("Unable to deliver a Griffcontrol password-reset email.")


def request_member_reset(email):
    try:
        email = parse_email(email)
    except ValueError:
        return
    member_id = db.session.scalar(sa.select(Account.member_id).where(Account.email == email))
    if member_id is None:
        return
    member = db.session.get(Member, member_id, with_for_update=True)
    if member is None or email != normalize_email(member.email) or not member_is_active(member):
        return

    identify_write("auth.forgot_password")
    result = issue_password_link(member=member, supersede=False)
    if result:
        send_reset_email(*result)


@auth.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    form = PasswordResetRequestForm()
    available = reset_email_available()
    if available and form.validate_on_submit():
        request_member_reset(form.email.data)
        flash("If the email belongs to an active member account, a reset link will be sent.", "success")
        return redirect(url_for("auth.forgot_password"))
    return render_template("forgot_password.html", form=form, available=available), 422 if form.errors else 200
