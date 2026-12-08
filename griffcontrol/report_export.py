"""
Write the selected reporting view to an Excel workbook.
"""

from io import BytesIO

import sqlalchemy as sa
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .forms import MEETING_TYPE_LABELS
from .reporting import ATTENDANCE_LEGEND, PASS_PERCENT
from .sentiment import CATEGORY_LABELS, CORE_SENTIMENT_LABELS, DRIVERS_BY_CATEGORY
from models import Course, Member, db
from setup.activity import LONDON


HEADER_FILL = PatternFill("solid", fgColor="195244")
HEADER_FONT = Font(bold=True, color="FFFFFF")
SECTION_FILL = PatternFill("solid", fgColor="EDF4EF")
SECTION_FONT = Font(bold=True, color="195244")
PERCENT_FORMAT = "0.0%"
SENTIMENT_FORMAT = "+0.00;-0.00;0.00"
DATE_FORMAT = "dd mmm yyyy"
MEETING_FORMAT = "dd mmm yyyy hh:mm"
VOTE_DATETIME_FORMAT = "dd mmm yyyy hh:mm:ss"
MATRIX_COLUMNS = 7
EXCEL_ROW_LIMIT = 1_048_576


def write_row(sheet, values, *, heading=False, section=False, formats=None):
    values = [ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value for value in values]
    sheet.append(values)
    row = sheet.max_row
    for index, value in enumerate(values, 1):
        cell = sheet.cell(row, index)
        if isinstance(value, str):
            # Keep exported names and other user input as literal text, including values beginning with '='.
            cell.data_type = "s"
        if heading:
            cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        elif section:
            cell.fill, cell.font = SECTION_FILL, SECTION_FONT
        if formats and index in formats:
            cell.number_format = formats[index]


def matrix_details(groups):
    ids = {row.member_id for _, members in groups for row in members if row.member_id is not None}
    if not ids:
        return {}
    return {
        member_id: (sex, course)
        for member_id, sex, course in db.session.execute(
            sa.select(Member.member_id, Member.gender, Course.course_name)
            .outerjoin(Course, Course.course_id == Member.course_id)
            .where(Member.member_id.in_(ids))
        )
    }


def matrix_header(sheet, label, event_values, *, summary=None, fmt=None):
    values = [label, *[None] * (MATRIX_COLUMNS - 2), summary, *event_values]
    formats = {column: fmt for column in range(MATRIX_COLUMNS + 1, len(values) + 1)} if fmt else {}
    if fmt == PERCENT_FORMAT:
        formats[MATRIX_COLUMNS] = fmt
    write_row(sheet, values, formats=formats)


def matrix_members(sheet, groups, year, anonymous, rate_label, columns, cell_value=None):
    details = matrix_details(groups)
    identity = "Member ID" if anonymous else "Member"
    write_row(sheet, [identity, "Academic year", "Sex", "Study course", "Fund Year", "Uni Year", rate_label,
                      *[None] * columns], heading=True)
    sheet.freeze_panes = f"{get_column_letter(MATRIX_COLUMNS + 1)}{sheet.max_row + 1}"
    for group, members in groups:
        write_row(sheet, [group, *[None] * (MATRIX_COLUMNS + columns - 1)], section=True)
        if anonymous:
            members = sorted(members, key=lambda row: (row.member_id is None, row.member_id or 0, row.name))
        for member in members:
            sex, course = details.get(member.member_id, (None, None))
            identity = member.member_id if anonymous and member.member_id is not None else member.name
            cells = map(cell_value, member.cells) if cell_value else member.cells
            write_row(sheet, [identity, year, sex, course, member.fund_year, member.uni_year, member.turnout, *cells],
                      formats={MATRIX_COLUMNS: PERCENT_FORMAT})
    set_widths(sheet, [26, 16, 9, 27, 13, 15, 14, *[23] * columns])


def set_widths(sheet, widths):
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width


class ExportSheet:
    """
    Stream rows and start a continuation sheet at Excel's row limit.
    """

    def __init__(self, workbook, title, headers, widths):
        self.workbook = workbook
        self.title = title
        self.headers = headers
        self.widths = widths
        self.part = 0
        self.open_sheet()

    def open_sheet(self):
        self.part += 1
        title = self.title if self.part == 1 else f"{self.title} {self.part}"
        self.sheet = self.workbook.create_sheet(title)
        self.sheet.freeze_panes = "A2"
        set_widths(self.sheet, self.widths)
        self.rows = 0
        self.append(self.headers, heading=True)

    def append(self, values, *, heading=False, formats=None):
        if self.rows == EXCEL_ROW_LIMIT:
            self.finish()
            self.open_sheet()
        cells = []
        for index, value in enumerate(values, 1):
            if isinstance(value, str):
                value = ILLEGAL_CHARACTERS_RE.sub("", value)
            cell = WriteOnlyCell(self.sheet, value=value)
            if isinstance(value, str):
                cell.data_type = "s"
            if heading:
                cell.fill, cell.font = HEADER_FILL, HEADER_FONT
            if formats and index in formats:
                cell.number_format = formats[index]
            cells.append(cell)
        self.sheet.append(cells)
        self.rows += 1

    def finish(self):
        self.sheet.auto_filter.ref = f"A1:{get_column_letter(len(self.headers))}{self.rows}"
        self.sheet.close()


def vote_cell(cell):
    if cell.ballot is None:
        return None
    return f"{cell.ballot.code}*" if cell.outside_roster else cell.ballot.code


def voting_sheet(sheet, report, year, anonymous):
    results = report.pitches
    matrix_header(sheet, "Pitch date", [r.pitch.recorded_date for r in results], fmt=DATE_FORMAT)
    matrix_header(sheet, "Asset", [r.pitch.asset.display_name for r in results])
    matrix_header(sheet, "Ticker", [r.pitch.asset.preferred_ticker for r in results])
    matrix_header(sheet, "Asset class", [r.pitch.asset.asset_type for r in results])
    matrix_header(sheet, "Pitch direction", [(r.pitch.side or "").strip().upper() for r in results])
    matrix_header(sheet, "Pitch member", [
        ", ".join(map(str, r.pitch.pitching_member_ids or ())) if anonymous else ", ".join(r.presenters)
        for r in results
    ])
    matrix_members(sheet, report.members, year, anonymous, "Turnout", len(results), vote_cell)
    for heading, measure, average in (
        ("Weighted statistics", "weighted", report.weighted_turnout),
        ("Unweighted statistics", "unweighted", report.unweighted_turnout),
    ):
        write_row(sheet, [heading, *[None] * (MATRIX_COLUMNS + len(results) - 1)], section=True)
        for label, key, fmt in (
            ("Votes for", "votes_for", None), ("Votes against", "votes_against", None), ("Abstentions", "abstentions", None), ("No votes", "no_votes", None),
            ("Votes cast", "cast", None), ("Available votes", "available", None), ("Turnout", "turnout", PERCENT_FORMAT),
            ("% for", "support", PERCENT_FORMAT), ("Vote outcome", "outcome", None),
        ):
            values = ["Pending" if key == "outcome" and r.pending else getattr(getattr(r, measure), key) for r in results]
            matrix_header(sheet, label, values, summary=average if key == "turnout" else None, fmt=fmt)
    write_row(sheet, [f"Passing requires at least {PASS_PERCENT}% support. * marks a ballot outside the saved voter roster."])


def attendance_sheet(sheet, report, year, anonymous):
    results = report.meetings
    matrix_header(sheet, "Meeting", [r.meeting.meeting_at.astimezone(LONDON).replace(tzinfo=None) for r in results],
                  fmt=MEETING_FORMAT)
    matrix_header(sheet, "Type", [MEETING_TYPE_LABELS[r.meeting.meeting_type] for r in results])
    matrix_header(sheet, "Term / Week", [r.meeting.term_week for r in results])
    matrix_header(sheet, "Counts towards totals", ["Yes" if r.totals is not None else "No" for r in results])
    matrix_members(sheet, report.members, year, anonymous, "Rate", len(results))
    write_row(sheet, ["Attendance statistics", *[None] * (MATRIX_COLUMNS + len(results) - 1)], section=True)
    for label, key in (
        ("Eligible members", "eligible"), ("Attended", "attended"), ("Excused absences", "excused"),
        ("Unexcused absences", "absent"), ("Attendance rate", "rate"),
    ):
        values = [getattr(r.totals, key, None) for r in results]
        average = report.totals.rate if key == "rate" else None
        matrix_header(sheet, label, values, summary=average, fmt=PERCENT_FORMAT if key == "rate" else None)
    legend = ". ".join(f"{code} = {label}" for code, (label, _) in ATTENDANCE_LEGEND.items())
    write_row(sheet, [f"{legend}. Empty cells are outside the roster."])
    write_row(sheet, ["Late counts as attended. VC duty and unrecorded entries are excluded from the rate."])


def master_sheet(sheet, report, anonymous, current_year):
    headers = ["Member ID"] if anonymous else ["Member", "Email"]
    headers.extend([
        "Sex", "Study course", "Course status", "First academic year", "Fund function", "Sector", "Covering",
        "Exec Function", "Fund Year", "Uni Year", "Tenure status", f"Enrolled {current_year}",
        "Meetings attended", "Eligible meetings", "Attendance rate", "Unexcused absences",
        "Votes submitted", "Required pitches", "Voting participation",
    ])
    write_row(sheet, headers, heading=True)
    sheet.freeze_panes = "B3"
    formats = {headers.index("Attendance rate") + 1: PERCENT_FORMAT, len(headers): PERCENT_FORMAT}
    if anonymous:
        report = sorted(report, key=lambda pair: pair[0].Member.member_id)
    for entry, stats in report:
        member = entry.Member
        identity = [member.member_id] if anonymous else [member.name, member.email]
        write_row(sheet, [*identity,
            member.gender, entry.course_name, member.course_status, member.first_academic_year, entry.fund_function,
            entry.sector, entry.covering, entry.exec_function if entry.fund_function == "Executive" else None,
            entry.fund_tenure, entry.university_year, entry.tenure_status, "Yes" if entry.currently_enrolled else "No",
            stats.attendance.attended, stats.attendance.eligible, stats.attendance.rate, stats.attendance.absent,
            stats.voting.submitted, stats.voting.required, stats.voting.rate,
        ], formats=formats)
    sheet.auto_filter.ref = f"A2:{get_column_letter(len(headers))}{sheet.max_row}"
    set_widths(sheet, [24] + ([] if anonymous else [33]) + [9, 26, 16, 22, 20, 20, 25, 22, 13, 15, 16, 18,
                                                          20, 18, 18, 22, 18, 18, 23])


def sentiment_summary_sheet(sheet, sentiment):
    sheet.sheet_view.showGridLines = False
    set_widths(sheet, [52, 16, 14, 27, 17])
    write_row(sheet, ["Ballots with sentiment responses", sentiment["ballots"] if sentiment else 0])
    if sentiment is None:
        write_row(sheet, ["No sentiment responses recorded for this pitch."])
        return

    write_row(sheet, ["Scores range from −2 to +2, with 0 indicating neutral sentiment."])
    write_row(sheet, ["Category", "Mean score", "Rated", "Insufficient information"], heading=True)
    for item in sentiment["categories"]:
        write_row(sheet, [item["label"], item["mean"], item["rated"], item["insufficient"]],
                  formats={2: SENTIMENT_FORMAT})

    if sentiment["drivers"]:
        sheet.append([])
        write_row(sheet, ["Driver", "Mean score", "Rated", "Insufficient information", "Selected"], heading=True)
        for item in sentiment["drivers"]:
            write_row(sheet, [item["label"], item["mean"], item["rated"], item["insufficient"],
                              item["selected_share"]], formats={2: SENTIMENT_FORMAT, 5: PERCENT_FORMAT})
        write_row(sheet, ["Selection percentages use all ballots with sentiment responses."])


def pitch_results_sheet(sheet, drivers_sheet, report, year, anonymous):
    pitch = report.pitch
    write_row(sheet, ["Asset", pitch.asset.display_name])
    write_row(sheet, ["Pitch direction", pitch.side])
    write_row(sheet, ["Pitch date", pitch.recorded_date], formats={2: DATE_FORMAT})
    identity_header = "Member ID" if anonymous else "Member"
    headers = [
        identity_header, "Academic year", "Sex", "Study course", "Fund Year", "Uni Year",
        "Vote recorded (London)", "Vote result", "Reason", "Feedback", *CORE_SENTIMENT_LABELS.values(),
    ]
    write_row(sheet, headers, heading=True)
    heading = sheet.max_row
    sheet.freeze_panes = f"B{heading + 1}"

    write_row(drivers_sheet, [identity_header, "Category", "Driver", "Score"], heading=True)
    drivers_sheet.freeze_panes = "B2"
    drivers_sheet.sheet_view.showGridLines = False
    set_widths(drivers_sheet, [27, 38, 52, 27])

    rows = report.ballots
    if anonymous:
        rows = sorted(rows, key=lambda row: (row.member_id is None, row.member_id or row.source_row_id or 0))
    wrap = Alignment(wrap_text=True, vertical="top")
    formats = {7: VOTE_DATETIME_FORMAT}
    first_score_column = len(headers) - len(CORE_SENTIMENT_LABELS) + 1
    formats.update({column: SENTIMENT_FORMAT for column in range(first_score_column, len(headers) + 1)})
    for row in rows:
        identity = row.member_id if anonymous and row.member_id is not None else row.name
        time = row.recorded_at.replace(tzinfo=None) if row.recorded_at else None
        scores = {code: "Insufficient information" if score is None else score
                  for code, score in row.sentiment_scores.items()}
        write_row(sheet, [identity, year, row.sex, row.course, row.fund_year, row.uni_year,
                          time, row.vote, row.reason, row.feedback, *(scores.get(code) for code in CORE_SENTIMENT_LABELS)],
                  formats=formats)
        for cell in sheet[sheet.max_row][8:10]:
            cell.alignment = wrap
        for category, drivers in DRIVERS_BY_CATEGORY.items():
            for code, label in drivers:
                if code in scores:
                    write_row(drivers_sheet, [identity, CATEGORY_LABELS[category], label, scores[code]],
                              formats={4: SENTIMENT_FORMAT})

    sheet.auto_filter.ref = f"A{heading}:{get_column_letter(len(headers))}{sheet.max_row}"
    drivers_sheet.auto_filter.ref = f"A1:D{drivers_sheet.max_row}"
    category_widths = [max(27, len(label) + 7) for label in CORE_SENTIMENT_LABELS.values()]
    set_widths(sheet, [27, 16, 9, 26, 13, 13, 26, 18, 45, 45, *category_widths])


def export_report(report_type, label, report, year, current_year, anonymous):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = label
    write_row(sheet, [label, year])
    if report_type == "master":
        master_sheet(sheet, report, anonymous, current_year)
    elif report_type == "attendance":
        attendance_sheet(sheet, report, year, anonymous)
    elif report_type == "pitch_results":
        drivers = workbook.create_sheet("Driver ratings")
        pitch_results_sheet(sheet, drivers, report, year, anonymous)
        sentiment_summary_sheet(workbook.create_sheet("Sentiment summary"), report.sentiment)
    else:
        voting_sheet(sheet, report, year, anonymous)
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output
