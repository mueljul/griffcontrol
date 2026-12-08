"""
Export the research dataset for superadmins.
"""

import json
from datetime import datetime
from io import BytesIO

import sqlalchemy as sa
from flask import Blueprint, abort, g, render_template, send_file
from openpyxl import Workbook

from models import db

from .audit import log_download
from .report_export import ExportSheet


research = Blueprint("research", __name__, url_prefix="/research")
EXCLUDED_TABLES = {
    "account_tokens", "accounts", "admins", "audit_log", "compliance_policies", "fund_settings", "source_rows",
}


@research.before_request
def require_superadmin():
    if g.admin.privilege != "Superadmin":
        abort(403)


@research.get("")
def index():
    return render_template("research.html")


def excel_value(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def export_tables(connection):
    workbook = Workbook(write_only=True)
    row_counts = {}
    for name in sorted(db.metadata.tables.keys() - EXCLUDED_TABLES):
        table = db.metadata.tables[name]
        headers = [column.name for column in table.columns]
        widths = [
            max(len(column.name) + 4, 38 if isinstance(column.type, (sa.Text, sa.DateTime, sa.JSON, sa.ARRAY)) else 15)
            for column in table.columns
        ]
        dates = {
            index: "yyyy-mm-dd"
            for index, column in enumerate(table.columns, 1)
            if isinstance(column.type, sa.Date)
        }
        sheet = ExportSheet(workbook, name, headers, widths)
        query = sa.select(table).order_by(*table.primary_key.columns).execution_options(yield_per=1000)
        with connection.execute(query) as rows:
            count = 0
            for row in rows:
                sheet.append(map(excel_value, row), formats=dates)
                count += 1
        sheet.finish()
        row_counts[name] = count

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output, row_counts


@research.post("/download")
def download():
    # Read related tables from one PostgreSQL snapshot.
    with db.engine.connect() as connection:
        connection = connection.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
        content, row_counts = export_tables(connection)

    filename = "griffcontrol-research.xlsx"
    log_download(
        g.admin, table_name="research", record_key={"tables": list(row_counts)}, source="control.research.download",
        details={"filename": filename, "row_count": sum(row_counts.values()), "table_rows": row_counts},
    )
    response = send_file(
        content, as_attachment=True, download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response
