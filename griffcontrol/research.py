"""Download individual application tables from the Superadmin area."""

import csv
import json
from io import BytesIO, StringIO

import sqlalchemy as sa
from flask import Blueprint, abort, g, render_template, request, send_file

from models import db

from .audit import log_download


research = Blueprint("research", __name__, url_prefix="/research")
CREDENTIAL_COLUMNS = {"accounts": {"password_hash"}, "account_tokens": {"token_digest"}}


@research.before_request
def require_superadmin():
    if g.admin.privilege != "Superadmin":
        abort(403)


@research.get("")
def index():
    return render_template("research.html", tables=sorted(db.metadata.tables))


def csv_cell(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and (
        value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@"))
    ):
        return "'" + value
    return value


@research.post("/download")
def download():
    table = db.metadata.tables.get(request.form.get("table"))
    if table is None:
        abort(400, description="Choose an application table to export.")

    excluded = CREDENTIAL_COLUMNS.get(table.name, ())
    columns = [column for column in table.columns if column.name not in excluded]
    query = sa.select(*columns).order_by(*table.primary_key.columns)
    with StringIO(newline="") as output:
        writer = csv.writer(output)
        writer.writerow(column.name for column in columns)
        row_count = 0
        for row in db.session.execute(query):
            writer.writerow(csv_cell(value) for value in row)
            row_count += 1
        content = BytesIO(output.getvalue().encode("utf-8"))

    filename = f"{table.name}.csv"
    log_download(
        g.admin, table_name=table.name, record_key={"table": table.name}, source="control.research.download",
        details={"filename": filename, "row_count": row_count},
    )
    response = send_file(content, as_attachment=True, download_name=filename, mimetype="text/csv")
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response
