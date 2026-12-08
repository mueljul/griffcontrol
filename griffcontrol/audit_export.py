"""
Export audit entries and their structured fields to linked Excel sheets.
"""

from io import BytesIO

from openpyxl import Workbook
from .report_export import ExportSheet
from setup.activity import LONDON


CREATED_FORMAT = "dd mmm yyyy hh:mm:ss.000"


def log_fields(value, path=""):
    """Yield JSON-pointer paths and typed values, preserving nulls and empty containers."""
    if isinstance(value, dict) and value:
        for key, item in value.items():
            key = key.replace("~", "~0").replace("/", "~1")
            yield from log_fields(item, f"{path}/{key}")
    elif isinstance(value, list) and value:
        for index, item in enumerate(value):
            yield from log_fields(item, f"{path}/{index}")
    elif isinstance(value, dict):
        yield path, (None, "Object")
    elif isinstance(value, list):
        yield path, (None, "Array")
    elif value is None:
        yield path, (None, "Null")
    elif isinstance(value, bool):
        yield path, (value, "Boolean")
    elif isinstance(value, (int, float)):
        yield path, (value, "Number")
    else:
        yield path, (value, "Text")


def export_change_fields(sheet, entry):
    changes = entry.changes
    if isinstance(changes, dict):
        before = dict(log_fields(changes["before"])) if "before" in changes else {}
        after = dict(log_fields(changes["after"])) if "after" in changes else {}
        details = {key: value for key, value in changes.items() if key not in {"before", "after"}}
        detail = dict(log_fields(details)) if details else {}
    else:
        before, after, detail = {}, {}, dict(log_fields(changes))

    missing = (None, None)
    for path in sorted(before.keys() | after.keys() | detail.keys()):
        old_value, old_type = before.get(path, missing)
        new_value, new_type = after.get(path, missing)
        detail_value, detail_type = detail.get(path, missing)
        sheet.append((entry.audit_id, path or "(record)", old_value, new_value, detail_value,
                      old_type, new_type, detail_type))


def export_audit_log(entries):
    workbook = Workbook(write_only=True)
    audit = ExportSheet(
        workbook, "Log",
        ("Audit ID", "Created in London", "Time zone", "Admin ID", "Administrator", "Database role",
         "Action", "Table", "Source", "Member ID", "Actor account ID", "Actor name"),
        (14, 28, 12, 14, 26, 21, 24, 22, 30, 13, 18, 26),
    )
    keys = ExportSheet(workbook, "Record keys", ("Audit ID", "Field path", "Value", "Type"), (14, 30, 28, 15))
    changes = ExportSheet(
        workbook, "Changes",
        ("Audit ID", "Field path", "Before", "After", "Detail", "Before type", "After type", "Detail type"),
        (14, 36, 36, 36, 36, 15, 15, 15),
    )
    for entry in entries:
        created = entry.date_created.astimezone(LONDON)
        audit.append((entry.audit_id, created.replace(tzinfo=None), created.tzname(), entry.admin_id,
                      entry.admin_name, entry.database_role, entry.action, entry.table_name, entry.source,
                      entry.member_id, entry.actor_account_id, entry.actor_name), formats={2: CREATED_FORMAT})
        for path, (value, kind) in log_fields(entry.record_key):
            keys.append((entry.audit_id, path or "(record)", value, kind))
        export_change_fields(changes, entry)

    for sheet in (audit, keys, changes):
        sheet.finish()
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output
