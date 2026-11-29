"""Attribute database changes and report downloads to the person who made them."""

import sqlalchemy as sa
from flask_sqlalchemy.session import Session

from models import AuditLog, db
from setup.audit import set_audit_context


@sa.event.listens_for(Session, "after_begin")
def restore_audit_context(session, transaction, connection):
    if not transaction.nested and (context := session.info.get("audit_context")):
        set_audit_context(connection, context)


def identify_write(source, admin=None, *, account=None, actor_name=None):
    context = {"source": source}
    if admin is not None:
        context.update(admin_id=admin.admin_id, admin_name=admin.name)
    if account is not None:
        context.update(account_id=account.account_id, actor_name=actor_name)
    elif actor_name is not None:
        context["actor_name"] = actor_name
    session = db.session()
    in_transaction = session.in_transaction()
    session.info["audit_context"] = context
    connection = session.connection()
    if in_transaction:
        set_audit_context(connection, context)


def log_download(admin, *, table_name, record_key, source, details):
    db.session.add(AuditLog(
        table_name=table_name,
        record_key=record_key,
        admin_id=admin.admin_id,
        admin_name=admin.name,
        database_role=db.session.scalar(sa.select(sa.literal_column("session_user"))),
        source=source,
        action="download",
        changes={"before": None, "after": details},
    ))
    db.session.commit()


def log_report_download(admin, report_type, academic_year, *, anonymous, filename, pitch_id=None):
    record_key = {"report": report_type, "academic_year": academic_year}
    if pitch_id is not None:
        record_key["pitch_id"] = pitch_id
    log_download(
        admin, table_name="reporting", record_key=record_key,
        source="control.download_report", details={"anonymised": anonymous, "filename": filename},
    )
