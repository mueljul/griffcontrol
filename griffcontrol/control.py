"""Control Center dashboard and fund administration."""

from collections import Counter
from datetime import date, datetime, time, timezone
from operator import attrgetter

import sqlalchemy as sa
from flask import Blueprint, abort, flash, g, redirect, render_template, request, send_file, url_for
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased, contains_eager, joinedload

from .audit import identify_write, log_download, log_report_download
from .audit_export import export_audit_log
from .auth import (
    account_for_member, active_admin, chosen_year, enrolled_in, issue_password_link, member_is_active,
    member_privilege as active_privilege,
    retire_member_access, tenure_year,
)
from .compliance import compliance_members, compliance_policy, strike_balances, vote_compliance
from .compliance_admin import compliance_admin
from .forms import (
    MEETING_TYPE_LABELS, PITCH_DIRECTION_CHOICES, PITCH_STATUS_CHOICES, AssetForm, ConfirmMemberForm,
    EditMeetingRegisterForm, EnrolmentForm, MeetingAttendanceForm, NewMeetingForm, NewMemberForm, NewPitchForm, PitchEditForm, PitchYearEditForm,
    PrivilegeProfileForm, ProfileForm, TenureForm, fund_function_option, initial_choice, london_instant,
)
from .member_portal import LIVE_SOURCE, normalized_year, save_voter_roster, voter_roster, voting_open
from .report_export import export_report
from .research import research
from .reporting import (
    ATTENDANCE_LEGEND, BALLOTS, PASS_PERCENT, annual_tenures, build_attendance_report, build_pitch_results, build_voting_report,
    member_participation, pitches_in_year, recorded_ballots,
)
from .sentiment import CORE_SENTIMENT_LABELS, DRIVER_LABELS, SENTIMENT_HEADINGS
from models import (
    ATTENDED_STATUSES, EXECUTIVE_FUNCTION_CODES, Account, Admin, Asset, AuditLog, Course, FundFunction, Meeting,
    MeetingMember, Member, MemberTenure, Pitch, SourceRow, StrikeAdjustment, VoteComplianceReview,
    VotingRecord, db, normalize_email,
)
from setup.activity import LONDON, academic_year_choices, current_academic_year, normalize_academic_year

control = Blueprint("control", __name__, url_prefix="/control-center")
control.register_blueprint(compliance_admin)
control.register_blueprint(research)
MEMBER_FILTERS = {
    "all": "All statuses",
    "active": "Active",
    "inactive": "Inactive",
    "archived": "Archived",
}
SORT_COLUMNS = {
    "name": "Name",
    "course": "Course",
    "function": "Fund function",
    "tenure": "Fund tenure",
    "years": "Years active",
    "status": "Status",
}
REPORT_TYPES = {
    "voting": "Voting records", "attendance": "Attendance", "master": "Master List", "pitch_results": "Pitch results",
    "strikes": "Strikes and Warnings",
}
STRIKE_SORT_COLUMNS = {
    "name": ("Member", lambda row: row.member.name.casefold()),
    "sector": ("Sector", lambda row: (row.sector or "").casefold()),
    "attendance": ("Attendance", attrgetter("attendance")),
    "voting": ("Voting", attrgetter("voting")),
    "adjustments": ("Adjustments", attrgetter("adjustments")),
    "total": ("Total", attrgetter("total")),
    "warnings": ("Warnings", attrgetter("warnings")),
    "standing": ("Standing", lambda row: row.standing.casefold()),
}
MEETING_LOCK_NAMESPACE = 782574167


@control.before_request
def require_admin():
    if g.admin is None:
        if g.account is not None:
            abort(403)
        return redirect(url_for("auth.login"))
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        identify_write(request.endpoint, g.admin)
    g.london_now = datetime.now(LONDON)
    g.academic_year = current_academic_year(g.london_now.date())
    g.year_choices = academic_year_choices(g.academic_year)


def tenure_id_for_year(year):
    return sa.select(sa.func.min(MemberTenure.member_year_id)).where(
        MemberTenure.member_id == Member.member_id, tenure_year() == year
    ).correlate(Member).scalar_subquery()


def fund_function_label(tenure):
    role_code = sa.func.lower(sa.func.btrim(FundFunction.name))
    return sa.case(
        (role_code.in_(EXECUTIVE_FUNCTION_CODES), "Executive"),
        (role_code == "s", "Sector Head"),
        (sa.and_(role_code == "a", tenure.is_senior_analyst), "Senior Analyst"),
        (role_code == "a", "Analyst"),
        else_=FundFunction.name,
    )


def status_for_tenure(has_tenure):
    return sa.case(
        (Member.archived_at.is_not(None), "archived"),
        (has_tenure, "active"),
        else_="inactive",
    )


def course_choices():
    return [("", "Select a course")] + [
        (course_id, name)
        for course_id, name in db.session.execute(
            sa.select(Course.course_id, Course.course_name).order_by(Course.course_name)
        )
    ]


def profile_choices(form):
    form.course_id.choices = course_choices()
    form.first_academic_year.choices = [("", "Select first academic year at uni"), *g.year_choices]


@control.get("/")
@control.get("")
def index():
    active_count = db.session.scalar(sa.select(sa.func.count()).select_from(Member).where(
        Member.archived_at.is_(None), enrolled_in(g.academic_year, g.london_now.date())
    ))
    pitches = db.session.scalars(
        sa.select(Pitch).join(Pitch.asset).options(contains_eager(Pitch.asset))
        .where(voting_open(g.london_now)).order_by(Pitch.end_voting, Pitch.pitch_id)
    ).all()
    ballots = recorded_ballots([pitch.pitch_id for pitch in pitches])
    progress = []
    for pitch in pitches:
        roster = voter_roster(pitch, normalized_year(pitch.effective_year))
        received = ballots.get(pitch.pitch_id, {})
        progress.append((pitch, sum(received.get(member_id, BALLOTS["N"]).kind != "missing" for member_id in roster),
                         len(roster)))
    return render_template(
        "overview.html", academic_year=g.academic_year, now=g.london_now, london=LONDON,
        active_count=active_count, progress=progress,
    )


@control.get("/members")
def members():
    selected_year = chosen_year(request.args.get("year"))
    query = request.args.get("q", "").strip()[:200]
    status = request.args.get("status", "all")
    if status not in MEMBER_FILTERS:
        status = "all"
    sort = request.args.get("sort", "name")
    if sort not in SORT_COLUMNS:
        sort = "name"
    direction = "desc" if request.args.get("direction") == "desc" else "asc"

    selected_tenure = aliased(MemberTenure)
    normalized_year = tenure_year()
    history = sa.select(
        MemberTenure.member_id,
        sa.func.string_agg(
            sa.distinct(normalized_year), aggregate_order_by(sa.literal(", "), normalized_year)
        ).label("years_active"),
    ).where(normalized_year.op("~")(r"^[0-9]{4}/[0-9]{2}$")).group_by(MemberTenure.member_id).subquery()

    has_tenure = selected_tenure.member_year_id.is_not(None)
    if selected_year == g.academic_year:
        has_tenure &= sa.or_(selected_tenure.left_on.is_(None), selected_tenure.left_on > g.london_now.date())
    member_status = status_for_tenure(has_tenure)
    function_label = fund_function_label(selected_tenure)
    sort_expressions = {
        "name": sa.func.lower(Member.name),
        "course": sa.func.lower(Course.course_name),
        "function": sa.func.lower(function_label),
        "tenure": selected_tenure.fund_tenure,
        "years": history.c.years_active,
        "status": member_status,
    }
    primary_sort = sort_expressions[sort]
    order = (
        (primary_sort.desc() if direction == "desc" else primary_sort.asc()).nulls_last(),
        sa.func.lower(Member.name),
        Member.member_id,
    )
    members = (
        sa.select(Member.member_id)
        .outerjoin(Course, Course.course_id == Member.course_id)
        .outerjoin(selected_tenure, selected_tenure.member_year_id == tenure_id_for_year(selected_year))
        .outerjoin(FundFunction, FundFunction.fund_function_id == selected_tenure.fund_function_id)
        .outerjoin(history, history.c.member_id == Member.member_id)
    )
    if query:
        members = members.where(
            sa.or_(Member.name.icontains(query, autoescape=True), Member.email.icontains(query, autoescape=True))
        )
    if status != "all":
        members = members.where(member_status == status)
    page = db.paginate(members.order_by(*order), per_page=20, max_per_page=20, error_out=False)
    rows = db.session.execute(
        members.with_only_columns(
            Member, Course.course_name, function_label, selected_tenure.fund_tenure,
            history.c.years_active, member_status,
        ).where(Member.member_id.in_(page.items)).order_by(*order)
    ).all() if page.items else []
    return render_template(
        "control_center.html", academic_year=g.academic_year,
        page=page, rows=rows, query=query, status=status, filters=MEMBER_FILTERS, selected_year=selected_year,
        sort=sort, direction=direction, sort_columns=SORT_COLUMNS,
    )


def asset_display_name():
    return sa.func.coalesce(
        sa.func.nullif(Asset.name, ""), sa.func.nullif(Asset.original_value, ""),
        sa.func.nullif(Asset.lseg_ticker, ""), sa.func.nullif(Asset.corrected_google_ticker, ""),
        sa.func.concat("Asset ", Asset.asset_id),
    )


@control.get("/assets")
def assets():
    query = request.args.get("q", "").strip()[:200]
    name = asset_display_name()
    columns = {
        "name": ("Asset", name),
        "lseg_ticker": ("LSEG ticker", Asset.lseg_ticker),
        "google_ticker": ("Google ticker", Asset.corrected_google_ticker),
        "type": ("Type", Asset.asset_type),
        "country": ("Country", Asset.country),
        "currency": ("Currency", Asset.currency),
        "status": ("Status", Asset.status),
    }
    sort = request.args.get("sort", "name")
    if sort not in columns:
        sort = "name"
    direction = "desc" if request.args.get("direction") == "desc" else "asc"
    column = sa.func.lower(sa.func.nullif(sa.func.btrim(columns[sort][1]), ""))
    order = column.desc() if direction == "desc" else column.asc()
    entries = sa.select(Asset).order_by(order.nulls_last(), Asset.asset_id)
    if query:
        entries = entries.where(sa.or_(
            name.icontains(query, autoescape=True),
            Asset.original_value.icontains(query, autoescape=True),
            Asset.lseg_ticker.icontains(query, autoescape=True),
            Asset.corrected_google_ticker.icontains(query, autoescape=True),
        ))
    page = db.paginate(entries, per_page=20, error_out=False)
    return render_template(
        "assets.html", page=page, query=query, sort=sort, direction=direction,
        sort_columns={key: label for key, (label, _) in columns.items()},
    )


@control.route("/assets/new", defaults={"asset_id": None}, methods=["GET", "POST"], endpoint="new_asset")
@control.route("/assets/<int:asset_id>/edit", methods=["GET", "POST"])
def edit_asset(asset_id):
    adding = asset_id is None
    asset = Asset() if adding else db.get_or_404(Asset, asset_id)
    form = AssetForm(obj=asset if request.method == "GET" else None)
    unmatched = form.select_existing_values() if request.method == "GET" else {}
    if form.validate_on_submit():
        form.save_asset(asset)
        if adding:
            db.session.add(asset)
        try:
            db.session.commit()
        except IntegrityError as error:
            db.session.rollback()
            constraint = getattr(error.orig.diag, "constraint_name", None)
            if constraint in {
                "uq_assets_lseg_ticker", "uq_assets_lseg_exchange_lseg_ticker",
                "assets_lseg_ticker_key", "assets_lseg_exchange_lseg_ticker_key",
            }:
                form.lseg_ticker.errors.append("An asset already uses this LSEG ticker.")
            elif constraint in {"uq_assets_corrected_google_ticker", "assets_corrected_google_ticker_key"}:
                form.corrected_google_ticker.errors.append("An asset already uses this Google ticker.")
            elif constraint == "uq_assets_identity_fields":
                form.name.errors.append("An asset already has these details.")
            else:
                raise
        else:
            flash("Asset added." if adding else "Asset updated.", "success")
            return redirect(url_for("control.edit_asset", asset_id=asset.asset_id))
    return render_template(
        "asset.html", asset=asset, form=form, adding=adding, unmatched=unmatched,
    ), 422 if form.errors else 200


def refresh_pitch_statuses(now):
    is_open = sa.func.coalesce(voting_open(now), sa.false())
    identify_write("pitch_status_refresh")
    db.session.execute(
        sa.update(Pitch)
        .where(Pitch.pitch_status.is_distinct_from(is_open))
        .values(pitch_status=is_open)
    )
    db.session.commit()


def pitch_year():
    return sa.func.replace(sa.func.nullif(sa.func.btrim(Pitch.effective_year), ""), "-", "/")


@control.get("/pitches")
def pitch_station():
    now = g.london_now.astimezone(timezone.utc)
    refresh_pitch_statuses(now)
    year = pitch_year()
    side = sa.func.nullif(sa.func.btrim(Pitch.side), "")
    asset_name = asset_display_name()
    vote_totals = (
        sa.select(VotingRecord.pitch_id, sa.func.count().label("received"))
        .where(
            sa.func.nullif(sa.func.btrim(VotingRecord.vote), "").is_not(None),
            sa.func.lower(sa.func.btrim(VotingRecord.vote_state)).is_distinct_from("no vote"),
            VotingRecord.duplicate_of_record_id.is_(None),
        )
        .group_by(VotingRecord.pitch_id)
        .subquery()
    )
    received_votes = sa.func.coalesce(vote_totals.c.received, 0)
    columns = {
        "asset": ("Asset", sa.func.lower(asset_name)),
        "side": ("Side", sa.func.lower(side)),
        "year": ("Academic year", year),
        "date": ("Pitch date", Pitch.recorded_date),
        "begin_voting": ("Begin Voting", Pitch.begin_voting),
        "end_voting": ("End Voting", Pitch.end_voting),
        "status": ("Status", sa.not_(Pitch.pitch_status)),
        "votes": ("Votes", received_votes),
    }
    years = db.session.scalars(sa.select(year).where(year.is_not(None)).distinct().order_by(year.desc())).all()
    sides = db.session.scalars(sa.select(side).where(side.is_not(None)).distinct().order_by(side)).all()
    statuses = {"": "All statuses", **dict(PITCH_STATUS_CHOICES)}
    filters = {key: request.args.get(key, "").strip() for key in ("q", "year", "side", "status")}
    filters["q"] = filters["q"][:200]
    for key, choices in (("year", years), ("side", sides), ("status", statuses)):
        if filters[key] not in choices:
            filters[key] = ""

    sort = request.args.get("sort", "date")
    if sort not in columns:
        sort = "date"
    direction = request.args.get("direction", "desc" if sort == "date" else "asc")
    direction = "desc" if direction == "desc" else "asc"
    column = columns[sort][1]
    order = ((column.desc() if direction == "desc" else column.asc()).nulls_last(), Pitch.pitch_id.desc())
    pitches = sa.select(Pitch.pitch_id).join(Pitch.asset)
    if sort == "votes":
        pitches = pitches.outerjoin(vote_totals, vote_totals.c.pitch_id == Pitch.pitch_id)
    if query := filters["q"]:
        pitches = pitches.where(sa.or_(
            asset_name.icontains(query, autoescape=True),
            Asset.lseg_ticker.icontains(query, autoescape=True),
            Asset.corrected_google_ticker.icontains(query, autoescape=True),
        ))
    if filters["year"]:
        pitches = pitches.where(year == filters["year"])
    if filters["side"]:
        pitches = pitches.where(side == filters["side"])
    if filters["status"]:
        pitches = pitches.where(Pitch.pitch_status.is_(filters["status"] == "active"))

    page = db.paginate(pitches.order_by(*order), per_page=20, error_out=False)
    next_boundary = sa.case((Pitch.begin_voting > now, Pitch.begin_voting), (Pitch.end_voting > now, Pitch.end_voting))
    active_pitch_count, next_change = db.session.execute(sa.select(
        sa.func.count(Pitch.pitch_id).filter(Pitch.pitch_status),
        sa.func.min(next_boundary).filter(Pitch.begin_voting < Pitch.end_voting),
    )).one()
    refresh_ms = int((next_change - now).total_seconds() * 1000) + 1 if next_change else None
    eligible_year = tenure_year()
    eligible_totals = (
        sa.select(eligible_year.label("year"), sa.func.count(sa.distinct(Member.member_id)).label("eligible"))
        .select_from(MemberTenure)
        .join(Member, Member.member_id == MemberTenure.member_id)
        .where(Member.archived_at.is_(None))
        .group_by(eligible_year)
        .subquery()
    )
    rows = db.session.execute(
        sa.select(Pitch, received_votes, sa.func.coalesce(
            sa.func.cardinality(Pitch.eligible_member_ids), eligible_totals.c.eligible,
        ))
        .join(Pitch.asset)
        .options(contains_eager(Pitch.asset))
        .outerjoin(vote_totals, vote_totals.c.pitch_id == Pitch.pitch_id)
        .outerjoin(eligible_totals, eligible_totals.c.year == year)
        .where(Pitch.pitch_id.in_(page.items))
        .order_by(*order)
    ).all() if page.items else []
    return render_template(
        "pitch_station.html", page=page, rows=rows, active_pitch_count=active_pitch_count, refresh_ms=refresh_ms,
        filters=filters, years=years, sides=sides, statuses=statuses,
        sort_columns={key: label for key, (label, _) in columns.items()}, sort=sort, direction=direction,
        display_year=display_year, london=LONDON,
    )


def pitch_voting_window(form, existing=None):
    begin = london_instant(form.begin_voting, existing.begin_voting if existing else None).astimezone(timezone.utc)
    end = london_instant(form.end_voting, existing.end_voting if existing else None).astimezone(timezone.utc)
    if not form.errors and end <= begin:
        form.end_voting.errors.append("End Voting must be after Begin Voting.")
    return begin, end


def pitch_asset_choices():
    choices = []
    for asset in db.session.scalars(sa.select(Asset)):
        ticker = asset.preferred_ticker
        name = asset.display_name
        label = f"{name} ({ticker})" if ticker and ticker != name else name
        choices.append((asset.asset_id, label))
    return [("", "Select an asset"), *sorted(choices, key=lambda choice: (choice[1].casefold(), choice[0]))]


def eligible_members_for_year(year, on_day=None):
    tenure = aliased(MemberTenure)
    on_day = on_day or g.london_now.date()
    return db.session.execute(
        sa.select(Member.member_id, Member.name, fund_function_label(tenure).label("fund_function"))
        .select_from(Member)
        .join(tenure, tenure.member_year_id == tenure_id_for_year(year))
        .outerjoin(FundFunction, FundFunction.fund_function_id == tenure.fund_function_id)
        .where(Member.archived_at.is_(None), sa.or_(tenure.left_on.is_(None), tenure.left_on > on_day))
        .order_by(sa.func.lower(Member.name), Member.member_id)
    ).all()


@control.get("/eligible-members")
def eligible_roster():
    try:
        day = date.fromisoformat(request.args["date"]) if request.args.get("date") else None
    except ValueError:
        abort(400, description="Choose a valid event date.")
    members = eligible_members_for_year(chosen_year(request.args.get("year")), day)
    return render_template(
        "_roster_members.html", eligible_members=members, selected_member_ids={member.member_id for member in members},
    )


def configure_eligible_roster(form, year, day=None):
    members = eligible_members_for_year(year, day) if year in dict(g.year_choices) else []
    form.eligible_member_ids.choices = [(member.member_id, member.name) for member in members]
    if request.method == "GET":
        form.eligible_member_ids.data = [member.member_id for member in members]
    return members


def pitching_member_query():
    return sa.select(Member.member_id, Member.name, Member.email, Member.archived_at)


def pitching_member_eligible(year):
    return sa.and_(Member.archived_at.is_(None), enrolled_in(year, g.london_now.date())) if year else sa.false()


@control.get("/pitches/member-search")
def pitch_member_search():
    try:
        year = normalize_academic_year(request.args.get("year", ""))
    except ValueError as error:
        abort(400, description=str(error))
    query = request.args.get("q", "").strip()[:200]
    if not query:
        return ""
    members = db.session.execute(
        pitching_member_query().where(
            pitching_member_eligible(year),
            sa.or_(Member.name.icontains(query, autoescape=True), Member.email.icontains(query, autoescape=True)),
        ).order_by(sa.func.lower(Member.name), Member.member_id).limit(20)
    ).all()
    return render_template("_pitch_member_results.html", pitching_members=members)


def configure_pitching_members(form, year, saved_ids=()):
    selected_ids = list(dict.fromkeys(form.pitching_member_ids.data or []))
    checked_ids = [member_id for member_id in selected_ids if 0 < member_id <= 2_147_483_647]
    members = []
    if checked_ids:
        query = pitching_member_query().where(
            Member.member_id.in_(checked_ids),
            sa.or_(pitching_member_eligible(year), Member.member_id.in_(saved_ids)),
        ).order_by(Member.member_id)
        if request.method == "POST":
            query = query.with_for_update(read=True, key_share=True, of=Member)
        by_id = {member.member_id: member for member in db.session.execute(query)}
        members = [by_id[member_id] for member_id in checked_ids if member_id in by_id]
    form.pitching_member_ids.choices = [(member.member_id, member.name) for member in members]
    return members


def lock_meeting_day(day):
    # Several meetings can share a date. Serialize meeting creation and lookup for that date.
    db.session.execute(sa.select(sa.func.pg_advisory_xact_lock(MEETING_LOCK_NAMESPACE, day.toordinal())))


def meeting_for_new_pitch(pitch):
    day = pitch.recorded_date
    lock_meeting_day(day)
    local_date = sa.cast(sa.func.timezone(LONDON.key, Meeting.meeting_at), sa.Date)
    meetings = db.session.scalars(
        sa.select(Meeting).where(Meeting.academic_year == pitch.effective_year, local_date == day)
        .order_by(Meeting.meeting_at)
    ).all()
    if meetings:
        meeting = next((item for item in reversed(meetings) if item.meeting_at <= pitch.begin_voting), meetings[0])
    else:
        voting_start = pitch.begin_voting.astimezone(LONDON)
        meeting_at = voting_start if voting_start.date() == day else datetime.combine(day, time(17, 30), LONDON)
        meeting = Meeting(meeting_at=meeting_at, academic_year=pitch.effective_year, meeting_type="pitch")

    required = set(pitch.eligible_member_ids) | set(pitch.pitching_member_ids)
    existing = {entry.member_id for entry in meeting.roster}
    meeting.roster.extend(MeetingMember(member_id=member_id) for member_id in sorted(required - existing))
    return meeting


@control.route("/pitches/new", methods=["GET", "POST"])
def new_pitch():
    form = NewPitchForm(data={"recorded_date": g.london_now.date(), "effective_year": g.academic_year})
    form.asset_id.choices = pitch_asset_choices()
    form.effective_year.choices = g.year_choices
    year = form.effective_year.data if form.effective_year.data in dict(g.year_choices) else None
    members = configure_eligible_roster(form, year, form.recorded_date.data)
    pitching_members = configure_pitching_members(form, year)
    if form.validate_on_submit():
        begin, end = pitch_voting_window(form)
        duplicate_message = "A pitch already exists for this asset, date, academic year, and direction."
        same_pitch = sa.select(Pitch.pitch_id).where(
            Pitch.asset_id == form.asset_id.data,
            Pitch.recorded_date == form.recorded_date.data,
            pitch_year() == form.effective_year.data,
            sa.func.lower(sa.func.btrim(Pitch.side)) == form.side.data.lower(),
        ).exists()
        if not form.errors and db.session.scalar(sa.select(same_pitch)):
            form.recorded_date.errors.append(duplicate_message)
        if not form.errors:
            pitch = Pitch(
                asset_id=form.asset_id.data,
                recorded_date=form.recorded_date.data,
                effective_year=form.effective_year.data,
                side=form.side.data,
                begin_voting=begin,
                end_voting=end,
                pitch_status=begin <= g.london_now.astimezone(timezone.utc) < end,
                counts_for_compliance=form.counts_for_compliance.data,
                eligible_member_ids=sorted(set(form.eligible_member_ids.data)),
                pitching_member_ids=[member.member_id for member in pitching_members],
            )
            save_voter_roster(pitch, pitch.effective_year)
            try:
                pitch.meeting = meeting_for_new_pitch(pitch)
                db.session.add(pitch)
                db.session.commit()
            except IntegrityError as error:
                db.session.rollback()
                constraint = getattr(error.orig.diag, "constraint_name", None)
                if constraint == "uq_pitches_event_and_source":
                    form.recorded_date.errors.append(duplicate_message)
                elif constraint == "fk_pitches_asset_id_assets":
                    form.asset_id.choices = pitch_asset_choices()
                    form.asset_id.errors.append("Choose an available asset.")
                elif constraint == "uq_meetings_meeting_at":
                    form.recorded_date.errors.append("A meeting at that time belongs to a different academic year.")
                elif constraint == "fk_meeting_members_member_id_members":
                    members = configure_eligible_roster(form, year, form.recorded_date.data)
                    pitching_members = configure_pitching_members(form, year)
                    form.eligible_member_ids.errors.append(
                        "The roster changed. Review the eligible members and presenters.")
                else:
                    raise
            else:
                flash("Pitch added.", "success")
                return redirect(url_for("control.edit_pitch", pitch_id=pitch.pitch_id))
    return render_template(
        "pitch_edit.html", pitch=None, form=form, station_url=url_for("control.pitch_station"),
        eligible_members=members, selected_member_ids=set(form.eligible_member_ids.data or []),
        pitching_members=pitching_members, pitching_year=year, pitching_year_field=form.effective_year.name,
    ), 422 if form.errors else 200


@control.route("/pitches/<int:pitch_id>/edit", methods=["GET", "POST"])
def edit_pitch(pitch_id):
    pitch = db.session.get(Pitch, pitch_id, with_for_update=request.method == "POST")
    if pitch is None:
        abort(404)
    now = g.london_now.astimezone(timezone.utc)
    if request.method == "GET":
        refresh_pitch_statuses(now)
    station_url = url_for("control.pitch_station", **{
        key: request.args[key]
        for key in ("q", "year", "side", "status", "sort", "direction", "page") if key in request.args
    })
    try:
        saved_year = normalize_academic_year(pitch.effective_year or "")
    except ValueError:
        saved_year = None
    form_class = PitchEditForm if saved_year else PitchYearEditForm
    saved_ids = pitch.pitching_member_ids or []
    form = form_class(data={
        "side": initial_choice(pitch.side, PITCH_DIRECTION_CHOICES) or "Buy",
        "begin_voting": pitch.begin_voting.astimezone(LONDON) if pitch.begin_voting else None,
        "end_voting": pitch.end_voting.astimezone(LONDON) if pitch.end_voting else None,
        "pitch_status": "active" if pitch.pitch_status else "closed",
        "counts_for_compliance": pitch.counts_for_compliance,
        "pitching_member_ids": saved_ids,
    })
    year = saved_year
    if not saved_year:
        form.effective_year.choices = [("", "Select academic year"), *g.year_choices]
        if form.effective_year.data in dict(g.year_choices):
            year = form.effective_year.data
    pitching_members = configure_pitching_members(form, year, saved_ids)
    if form.validate_on_submit():
        begin, end = pitch_voting_window(form, pitch)
        active = form.pitch_status.data == "active"
        is_open = begin <= now < end
        if not form.errors and active != is_open:
            form.pitch_status.errors.append(
                "Choose Active while voting is open."
                if is_open else "Choose Closed before voting begins or once voting ends."
            )
        direction_changed = form.side.data.casefold() != (pitch.side or "").strip().casefold()
        if direction_changed and db.session.scalar(sa.select(sa.select(VotingRecord.record_id).where(
                VotingRecord.pitch_id == pitch_id,
                sa.or_(VotingRecord.source_kind == LIVE_SOURCE, VotingRecord.submitted_at.is_not(None)),
        ).exists())):
            form.side.errors.append("The pitch direction is locked after the first online ballot.")
        if not form.errors:
            pitch.side = form.side.data
            pitch.begin_voting = begin
            pitch.end_voting = end
            pitch.pitch_status = active
            pitch.counts_for_compliance = form.counts_for_compliance.data
            pitch.pitching_member_ids = [member.member_id for member in pitching_members]
            if not saved_year:
                pitch.effective_year = year
            if end > now:
                save_voter_roster(pitch, year)
            try:
                db.session.commit()
            except IntegrityError as error:
                db.session.rollback()
                if getattr(error.orig.diag, "constraint_name", None) != "uq_pitches_event_and_source":
                    raise
                form.side.errors.append(
                    "A pitch with this direction already exists for the same asset, date, academic year, and source."
                )
            else:
                flash("Pitch updated.", "success")
                return redirect(station_url)
    return render_template(
        "pitch_edit.html", pitch=pitch, form=form, station_url=station_url, display_year=display_year,
        pitching_members=pitching_members, pitching_year=year,
        pitching_year_field=form.effective_year.name if not saved_year else None,
    )


@control.get("/meetings")
def meetings():
    page = db.paginate(sa.select(Meeting).order_by(Meeting.meeting_at.desc()), per_page=20, error_out=False)
    attendance = {
        meeting_id: (attended, eligible)
        for meeting_id, attended, eligible in db.session.execute(
            sa.select(
                MeetingMember.meeting_id, sa.func.count().filter(MeetingMember.attended.in_(ATTENDED_STATUSES)),
                sa.func.count(),
            )
            .where(MeetingMember.meeting_id.in_([meeting.meeting_id for meeting in page.items]))
            .group_by(MeetingMember.meeting_id)
        )
    } if page.items else {}
    return render_template(
        "meetings.html", page=page, attendance=attendance, meeting_types=MEETING_TYPE_LABELS, london=LONDON,
    )


@control.route("/meetings/new", methods=["GET", "POST"])
def new_meeting():
    form = NewMeetingForm(data={"academic_year": g.academic_year})
    form.academic_year.choices = g.year_choices
    day = form.meeting_at.data.date() if form.meeting_at.data else None
    members = configure_eligible_roster(form, form.academic_year.data, day)
    if form.validate_on_submit():
        meeting_at = london_instant(form.meeting_at)
        if not form.errors:
            meeting = Meeting(
                meeting_at=meeting_at, academic_year=form.academic_year.data, meeting_type=form.meeting_type.data,
                term_week=form.term_week.data or None, counts_for_compliance=form.counts_for_compliance.data,
                roster=[MeetingMember(member_id=member_id) for member_id in sorted(set(form.eligible_member_ids.data))],
            )
            try:
                lock_meeting_day(meeting_at.date())
                db.session.add(meeting)
                db.session.commit()
            except IntegrityError as error:
                db.session.rollback()
                constraint = getattr(error.orig.diag, "constraint_name", None)
                if constraint == "uq_meetings_meeting_at":
                    form.meeting_at.errors.append("A meeting already exists at this date and time.")
                elif constraint == "fk_meeting_members_member_id_members":
                    members = configure_eligible_roster(form, form.academic_year.data, day)
                    form.eligible_member_ids.errors.append(
                        "The roster changed. Review the eligible members and try again.")
                else:
                    raise
            else:
                flash("Meeting added.", "success")
                return redirect(url_for("control.edit_meeting", meeting_id=meeting.meeting_id))
    return render_template(
        "meeting.html", meeting=None, form=form, eligible_members=members,
        selected_member_ids=set(form.eligible_member_ids.data or []),
    ), 422 if form.errors else 200


@control.route("/meetings/<int:meeting_id>/edit", methods=["GET", "POST"])
def edit_meeting(meeting_id):
    query = sa.select(Meeting).where(Meeting.meeting_id == meeting_id)
    if request.method == "POST":
        query = query.with_for_update()
    meeting = db.session.scalar(query)
    if meeting is None:
        abort(404)

    tenure = aliased(MemberTenure)
    entries = db.session.execute(
        sa.select(MeetingMember, Member.name, fund_function_label(tenure).label("fund_function"))
        .select_from(MeetingMember)
        .join(Member, Member.member_id == MeetingMember.member_id)
        .outerjoin(tenure, tenure.member_year_id == tenure_id_for_year(meeting.academic_year))
        .outerjoin(FundFunction, FundFunction.fund_function_id == tenure.fund_function_id)
        .where(MeetingMember.meeting_id == meeting.meeting_id)
        .order_by(sa.func.lower(Member.name), Member.member_id)
    ).all()
    submitting = request.method == "POST"
    register = EditMeetingRegisterForm(obj=meeting)
    forms = [
        MeetingAttendanceForm(request.form if submitting else None, obj=entry, prefix=f"member-{entry.member_id}-")
        for entry, _, _ in entries
    ]
    if submitting:
        valid = register.validate_on_submit()
        if register.attendance_reviewed.data and meeting.meeting_at > g.london_now:
            register.attendance_reviewed.errors.append("Confirm the register after the meeting starts.")
            valid = False
        valid = all([form.validate() for form in forms]) and valid
    if submitting and valid:
        for (entry, _, _), form in zip(entries, forms):
            form.save_attendance(entry)
        meeting.term_week = register.term_week.data or None
        meeting.counts_for_compliance = register.counts_for_compliance.data
        meeting.attendance_reviewed = register.attendance_reviewed.data
        db.session.commit()
        flash("Attendance saved.", "success")
        return redirect(url_for("control.meetings"))
    return render_template(
        "meeting.html", meeting=meeting, register=register, meeting_types=MEETING_TYPE_LABELS, london=LONDON,
        attendance_rows=[(name, role, form) for (_, name, role), form in zip(entries, forms)],
    ), 422 if submitting else 200


def master_list(year):
    tenure = aliased(MemberTenure)
    members = db.session.execute(
        sa.select(
            Member, Course.course_name, fund_function_label(tenure).label("fund_function"),
            tenure.member_year_id, tenure.sector, tenure.covering, tenure.exec_function,
            tenure.fund_tenure, tenure.university_year, tenure.identity_status.label("tenure_status"),
            enrolled_in(g.academic_year, g.london_now.date()).label("currently_enrolled"),
        )
        .select_from(Member)
        .join(tenure, tenure.member_year_id == tenure_id_for_year(year))
        .outerjoin(Course, Course.course_id == Member.course_id)
        .outerjoin(FundFunction, FundFunction.fund_function_id == tenure.fund_function_id)
        .where(Member.archived_at.is_(None))
        .order_by(sa.func.lower(Member.name), Member.member_id)
    ).all()
    statistics = member_participation(year, g.london_now, {row.Member.member_id for row in members})
    return [(row, statistics[row.Member.member_id]) for row in members]


def selected_report(*, downloading=False):
    year = chosen_year(request.args.get("year"))
    report_type = request.args.get("report", "voting")
    if report_type not in REPORT_TYPES:
        abort(400, description="Select an available report.")
    pitches = []
    if report_type == "pitch_results":
        pitches = db.session.scalars(pitches_in_year(year).options(joinedload(Pitch.asset))
                                    .order_by(Pitch.recorded_date.desc().nulls_last(), Pitch.pitch_id.desc())).all()
        requested = request.args.get("pitch")
        pitch = next((entry for entry in pitches if str(entry.pitch_id) == requested), None)
        if downloading and (not pitches or (requested and pitch is None)):
            abort(404, description="Select a pitch from this academic year.")
        if pitch is None and pitches:
            pitch = pitches[0]
        report = build_pitch_results(pitch, year) if pitch is not None else None
    elif report_type == "strikes":
        if downloading:
            abort(403)
        report = strike_balances(year, g.london_now, compliance_members(year), compliance_policy(year))
    elif report_type == "master":
        report = master_list(year)
    elif report_type == "attendance":
        report = build_attendance_report(year, g.london_now)
    else:
        report = build_voting_report(year, g.london_now)
    return year, report_type, report, pitches


def sort_strike_report(rows):
    query = request.args.get("q", "").strip()[:150]
    search = query.casefold()
    column = request.args.get("sort", "total")
    if column not in STRIKE_SORT_COLUMNS:
        column = "total"
    direction = request.args.get("direction")
    if direction not in {"asc", "desc"}:
        direction = "desc" if column == "total" else "asc"

    filtered = [row for row in rows if search in row.member.name.casefold() or search in (row.sector or "").casefold()]
    filtered.sort(key=lambda row: (-row.warnings if column == "total" else 0, row.member.name.casefold(), row.member.member_id))
    filtered.sort(key=STRIKE_SORT_COLUMNS[column][1], reverse=direction == "desc")
    return filtered, {"query": query, "column": column, "direction": direction}


@control.get("/reporting")
def reporting():
    year, report_type, report, pitches = selected_report()
    pitch_view = "sentiment" if report_type == "pitch_results" and request.args.get("view") == "sentiment" else "ballots"
    strike_filters = None
    reviewable_votes = {}
    if report_type == "strikes":
        report, strike_filters = sort_strike_report(report)
    elif report_type == "pitch_results" and pitch_view == "ballots" and report is not None:
        pitch = report.pitch
        if pitch.counts_for_compliance and pitch.eligible_member_ids and pitch.end_voting and pitch.end_voting <= g.london_now:
            tenures = annual_tenures(pitch.eligible_member_ids, year)
            reviewable_votes = {vote.member_id: vote for vote in vote_compliance(year, g.london_now, tenures, pitch.pitch_id)
                                if vote.status != "missing"}
    labels = [
        " · ".join(part for part in (
            pitch.asset.display_name, pitch.side,
            pitch.recorded_date.strftime("%d %b %Y") if pitch.recorded_date else None,
        ) if part)
        for pitch in pitches
    ]
    counts = Counter(labels)
    pitch_choices = [
        (pitch.pitch_id, f"{label} (#{pitch.pitch_id})" if counts[label] > 1 else label)
        for pitch, label in zip(pitches, labels)
    ]
    return render_template(
        "reporting.html", year=year, report=report, report_type=report_type,
        report_types=REPORT_TYPES,
        pitch_choices=pitch_choices, reviewable_votes=reviewable_votes, pitch_view=pitch_view,
        sentiment_labels=CORE_SENTIMENT_LABELS, sentiment_drivers=DRIVER_LABELS, sentiment_headings=SENTIMENT_HEADINGS,
        strike_filters=strike_filters, strike_columns=STRIKE_SORT_COLUMNS,
        pass_percent=PASS_PERCENT, meeting_types=MEETING_TYPE_LABELS, attendance_legend=ATTENDANCE_LEGEND, london=LONDON,
        anonymous=request.args.get("anonymous") == "1",
    )


@control.get("/reporting/download")
def download_report():
    year, report_type, report, _ = selected_report(downloading=True)
    label = REPORT_TYPES[report_type]
    pitch_id = report.pitch.pitch_id if report_type == "pitch_results" else None
    anonymous = request.args.get("anonymous") == "1"
    output = export_report(report_type, label, report, year, g.academic_year, anonymous)
    suffix = "-anonymised" if anonymous else ""
    pitch_suffix = f"-pitch-{pitch_id}" if pitch_id is not None else ""
    filename = f"{label.lower().replace(' ', '-')}-{year.replace('/', '-')}{pitch_suffix}{suffix}.xlsx"
    response = send_file(
        output, as_attachment=True, download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.method == "GET":
        log_report_download(g.admin, report_type, year, anonymous=anonymous, filename=filename, pitch_id=pitch_id)
    return response


def audit_log_selection():
    if g.admin.privilege != "Superadmin":
        abort(403)
    actor = sa.func.coalesce(AuditLog.admin_name, AuditLog.actor_name, AuditLog.database_role)
    columns = {
        "created": ("Date created", AuditLog.date_created),
        "id": ("Entry ID", AuditLog.audit_id),
        "admin": ("Actor", sa.func.lower(actor)),
        "action": ("Action", sa.func.lower(AuditLog.action)),
        "table": ("Table", sa.func.lower(AuditLog.table_name)),
        "record": ("Record", AuditLog.record_key),
        "source": ("Source", sa.func.lower(AuditLog.source)),
    }
    sort = request.args.get("sort", "created")
    if sort not in columns:
        sort = "created"
    default_direction = "desc" if sort == "created" else "asc"
    direction = "desc" if request.args.get("direction", default_direction) == "desc" else "asc"
    column = columns[sort][1]
    order = (column.desc() if direction == "desc" else column.asc()).nulls_last()
    query = sa.select(AuditLog).order_by(order, AuditLog.audit_id.desc())

    filters = {key: request.args.get(key, "").strip()[:200] for key in
               ("admin", "action", "table_name", "date_from", "date_to")}
    for key, expression in (("admin", actor), ("action", AuditLog.action), ("table_name", AuditLog.table_name)):
        if value := filters[key]:
            query = query.where(expression.icontains(value, autoescape=True))

    dates, errors = {}, {}
    for key in ("date_from", "date_to"):
        if value := filters[key]:
            try:
                dates[key] = date.fromisoformat(value)
                filters[key] = dates[key].isoformat()
            except ValueError:
                errors[key] = "Enter a valid date."
    start, end = dates.get("date_from"), dates.get("date_to")
    if start and end and start > end:
        errors["date_to"] = "End date must be on or after the start date."
    if start:
        query = query.where(AuditLog.date_created >= datetime.combine(start, time.min, LONDON))
    if end:
        query = query.where(AuditLog.date_created <= datetime.combine(end, time.max, LONDON))
    return query, filters, sort, direction, {key: label for key, (label, _) in columns.items()}, errors


@control.get("/log")
def audit_log():
    query, filters, sort, direction, sort_columns, errors = audit_log_selection()
    page = None if errors else db.paginate(query, per_page=50, max_per_page=50, error_out=False)
    return render_template(
        "audit_log.html", page=page, filters=filters, sort=sort, direction=direction, sort_columns=sort_columns,
        errors=errors, london=LONDON,
    ), 422 if errors else 200


@control.get("/log/download")
def download_audit_log():
    query, filters, sort, direction, _, errors = audit_log_selection()
    if errors:
        abort(422, description=next(iter(errors.values())))
    entries = db.session.scalars(query.execution_options(yield_per=500))
    with entries:
        output = export_audit_log(entries)
    filename = "audit-log.xlsx"
    response = send_file(
        output, as_attachment=True, download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.method == "GET":
        log_download(
            g.admin, table_name="audit_log", record_key={"format": "xlsx"}, source="control.download_audit_log",
            details={"filename": filename, "filters": {key: value for key, value in filters.items() if value},
                     "sort": sort, "direction": direction},
        )
    return response


def can_change_privilege(member):
    return (
            g.admin.privilege == "Superadmin"
            and member.archived_at is None
            and active_privilege(member) != "Superadmin"
    )


def revoke_admin_role(member):
    if member.admin_role is not None and member.admin_role.privilege == "Admin":
        member.admin_role.status = "revoked"


def set_privilege(member, privilege):
    if privilege == "Member":
        revoke_admin_role(member)
    elif member.admin_role is None:
        member.admin_role = Admin(name=member.name, privilege="Admin", status="active")
    else:
        member.admin_role.status = "active"


def email_is_available(form, account=None):
    account_id = db.session.scalar(sa.select(Account.account_id).where(Account.email == form.email.data))
    if account_id is not None and (account is None or account.account_id != account_id):
        form.email.errors.append("This email already belongs to a different sign-in account.")
        return False
    return True


def commit_profile(form):
    try:
        db.session.commit()
    except IntegrityError as error:
        db.session.rollback()
        if getattr(error.orig.diag, "constraint_name", None) != "uq_members_normalized_email":
            raise
        form.email.errors.append("A member already uses this email address.")
        return False
    return True


def enrolment_year_choices():
    return [
        (year, label) for year, label in g.year_choices
        if g.admin.privilege == "Superadmin" or year >= g.academic_year
    ]


@control.route("/members/new", methods=["GET", "POST"])
def new_member():
    form = NewMemberForm()
    profile_choices(form)
    form.enrolment_year.choices = [("", "Select enrolment year"), *enrolment_year_choices()]
    if request.method == "GET":
        form.enrolment_year.data = g.academic_year
    if form.validate_on_submit() and email_is_available(form):
        member = Member()
        form.save_profile(member)
        tenure = MemberTenure(
            academic_year=form.enrolment_year.data,
            note=form.enrolment_note.data or None,
        )
        form.save_fund_details(tenure)
        member.tenures.append(tenure)
        db.session.add(member)
        if commit_profile(form):
            flash("Member added. Use Sign-in access to create their setup link when they are active.", "success")
            return redirect(url_for("control.edit_member", member_id=member.member_id, year=tenure.academic_year))
    return render_template("member.html", profile=form), 422 if form.errors else 200


def member_history(member_id):
    tenure_ids = sa.select(MemberTenure.member_year_id).where(MemberTenure.member_id == member_id)
    sources = sa.select(SourceRow.source_row_id).where(
        sa.or_(SourceRow.member_id == member_id, SourceRow.member_year_id.in_(tenure_ids))
    ).exists()
    votes = sa.select(VotingRecord.record_id).where(
        sa.or_(VotingRecord.student_id == member_id, VotingRecord.member_year_id.in_(tenure_ids))
    ).exists()
    meetings = sa.select(MeetingMember.member_id).where(MeetingMember.member_id == member_id).exists()
    pitches = sa.select(Pitch.pitch_id).where(sa.any_(Pitch.pitching_member_ids) == member_id).exists()
    compliance = [sa.select(model.member_id).where(model.member_id == member_id).exists()
                  for model in (StrikeAdjustment, VoteComplianceReview)]
    return db.session.scalar(sa.select(sa.or_(sources, votes, meetings, pitches, *compliance)))


def display_year(year):
    try:
        return normalize_academic_year(year)
    except ValueError:
        return year


def existing_tenure_form(tenure):
    form = TenureForm(formdata=None, obj=tenure)
    form.fund_function.data = fund_function_option(tenure)
    form.fund_tenure.data = initial_choice(tenure.fund_tenure, form.fund_tenure.choices) or 0
    form.identity_status.data = initial_choice(tenure.identity_status, form.identity_status.choices)
    return form


def enrolment_choices(form, member, enrolled_years):
    try:
        first_year = normalize_academic_year(member.first_academic_year) if member.first_academic_year else None
    except ValueError:
        first_year = None
    available = [
        (year, label) for year, label in enrolment_year_choices()
        if year not in enrolled_years and (not first_year or year >= first_year)
    ]
    form.academic_year.choices = [("", "Select enrolment year"), *available]


def render_member(member, profile=None, tenure_error=None, enrolment=None, confirm=None, status=200):
    privilege = active_privilege(member)
    can_change = can_change_privilege(member)
    if profile is None:
        form_type = PrivilegeProfileForm if can_change else ProfileForm
        profile = form_type(formdata=None, obj=member)
        profile_choices(profile)
        profile.first_academic_year.data = initial_choice(
            display_year(member.first_academic_year or ""), profile.first_academic_year.choices
        )
        sex = (member.gender or "").strip().lower()
        profile.gender.data = {"male": "M", "female": "F"}.get(sex, initial_choice(sex, profile.gender.choices))
        profile.course_status.data = initial_choice(member.course_status, profile.course_status.choices)
        if can_change:
            profile.privilege.data = privilege
    profile.course_id.data = profile.course_id.data or 0

    years = sorted({display_year(tenure.academic_year) for tenure in member.tenures}, reverse=True)
    if tenure_error:
        selected_year = next(
            display_year(tenure.academic_year) for tenure in member.tenures if tenure.member_year_id == tenure_error[0]
        )
    else:
        selected_year = display_year(request.args.get("year") or g.academic_year)
    if selected_year not in years:
        selected_year = None
    lookup_year = selected_year or (years[0] if years else None)

    tiles = []
    for tenure in sorted(member.tenures, key=lambda entry: (display_year(entry.academic_year), entry.member_year_id),
                         reverse=True):
        year = display_year(tenure.academic_year)
        if year != selected_year:
            continue
        form = tenure_error[1] if tenure_error and tenure_error[0] == tenure.member_year_id else existing_tenure_form(
            tenure)
        tiles.append((tenure.member_year_id, year, form))

    if enrolment is None:
        enrolment = EnrolmentForm(formdata=None)
        enrolment_choices(enrolment, member, years)
        if g.academic_year in dict(enrolment.academic_year.choices):
            enrolment.academic_year.data = g.academic_year

    action = None
    if g.admin.privilege == "Superadmin" and member.archived_at is None and privilege != "Superadmin":
        action = "archive" if member_history(member.member_id) else "delete"
    if confirm is None:
        confirm = ConfirmMemberForm(formdata=None, action=action)
    current_status = db.session.scalar(
        sa.select(status_for_tenure(enrolled_in(g.academic_year, g.london_now.date())))
        .where(Member.member_id == member.member_id)
    )
    account = account_for_member(member.member_id)
    can_manage_access = current_status == "active" and (
            privilege == "Member" or g.admin.privilege == "Superadmin"
    )
    return render_template(
        "member.html", member=member, profile=profile, tiles=tiles, enrolled_years=years,
        selected_year=selected_year, lookup_year=lookup_year, enrolment=enrolment, action=action, confirm=confirm,
        privilege=privilege, can_change_privilege=can_change, current_status=MEMBER_FILTERS[current_status],
        can_manage_access=can_manage_access, account_configured=account is not None and account.email == member.email,
    ), status


def member_for_update(member_id):
    member = db.session.scalar(
        sa.select(Member).where(Member.member_id == member_id).with_for_update()
    )
    if member is None:
        abort(404)
    if member.archived_at is not None:
        abort(409, description="This member is archived.")
    return member


@control.route("/members/<int:member_id>", methods=["GET", "POST"])
def edit_member(member_id):
    if request.method == "GET":
        return render_member(db.get_or_404(Member, member_id))

    member = member_for_update(member_id)
    can_change = can_change_privilege(member)
    if not can_change and "privilege" in request.form:
        abort(403)
    form = PrivilegeProfileForm(obj=member) if can_change else ProfileForm(obj=member)
    profile_choices(form)
    if form.validate_on_submit():
        account = account_for_member(member_id, lock=True)
        previous_privilege = active_privilege(member)
        email_changed = form.email.data != normalize_email(member.email)
        if email_changed and previous_privilege != "Member" and g.admin.privilege != "Superadmin":
            form.email.errors.append("Only a Superadmin can change the email of an administrator.")
            return render_member(member, profile=form, status=422)
        if not email_is_available(form, account):
            return render_member(member, profile=form, status=422)
        first_year = form.first_academic_year.data
        if first_year != display_year(member.first_academic_year or ""):
            for tenure in member.tenures:
                try:
                    enrolment_year = normalize_academic_year(tenure.academic_year)
                except ValueError:
                    continue
                if enrolment_year < first_year:
                    form.first_academic_year.errors.append(
                        "The first academic year at uni cannot be after an existing fund enrolment.")
                    return render_member(member, profile=form, status=422)
        form.save_profile(member)
        if can_change:
            set_privilege(member, form.privilege.data)
        if member.admin_role is not None and member.admin_role.privilege == "Admin":
            member.admin_role.name = member.name
        if email_changed or active_privilege(member) != previous_privilege:
            retire_member_access(member, account)
        if commit_profile(form):
            flash("Member details saved.", "success")
            if email_changed and account is not None:
                flash("Create a setup link to verify the new sign-in email.", "success")
            return redirect(url_for("control.edit_member", member_id=member_id, year=request.args.get("year")))
    return render_member(member, profile=form, status=422)


def valid_departure(form, year):
    if form.left_on.data is not None:
        try:
            start = int(normalize_academic_year(year)[:4])
        except ValueError:
            form.left_on.errors.append("This enrolment needs a valid academic year before recording a departure.")
            return False
        if not date(start, 9, 15) <= form.left_on.data < date(start + 1, 9, 15):
            form.left_on.errors.append("Enter a leaving date within this enrolment year.")
            return False
    return True


def commit_tenure(tenure, form):
    form.save_tenure(tenure)
    db.session.add(tenure)
    db.session.commit()


@control.post("/members/<int:member_id>/tenure/<int:tenure_id>")
def save_tenure(member_id, tenure_id):
    member = member_for_update(member_id)
    tenure = db.session.scalar(sa.select(MemberTenure).where(
        MemberTenure.member_year_id == tenure_id, MemberTenure.member_id == member_id
    ))
    if tenure is None:
        abort(404)
    form = TenureForm()
    if not form.validate_on_submit() or not valid_departure(form, tenure.academic_year):
        return render_member(member, tenure_error=(tenure_id, form), status=422)
    commit_tenure(tenure, form)
    flash("Enrolment modified.", "success")
    return redirect(url_for("control.edit_member", member_id=member_id, year=display_year(tenure.academic_year)))


@control.post("/members/<int:member_id>/tenure")
def enrol_member(member_id):
    member = member_for_update(member_id)
    enrolled_years = {display_year(tenure.academic_year) for tenure in member.tenures}
    form = EnrolmentForm()
    enrolment_choices(form, member, enrolled_years)
    valid = form.validate_on_submit()
    year = form.academic_year.data
    if year in enrolled_years:
        form.academic_year.errors = ["This member already has tenure for that academic year."]
        return render_member(member, enrolment=form, status=409)
    if not valid or not valid_departure(form, year):
        return render_member(member, enrolment=form, status=422)

    tenure = MemberTenure(member_id=member_id, academic_year=year)
    commit_tenure(tenure, form)
    flash("Member enrolled.", "success")
    return redirect(url_for("control.edit_member", member_id=member_id, year=year))


@control.post("/members/<int:member_id>/remove")
def remove_member(member_id):
    if g.admin.privilege != "Superadmin":
        abort(403)
    member = member_for_update(member_id)
    if active_privilege(member) == "Superadmin":
        abort(403)
    form = ConfirmMemberForm()
    if not form.validate_on_submit():
        return render_member(member, confirm=form, status=422)

    if form.action.data == "archive":
        member.archived_at = datetime.now(timezone.utc)
        member.active = False
        revoke_admin_role(member)
        retire_member_access(member, account_for_member(member_id, lock=True))
        db.session.commit()
        flash("Member archived.", "success")
        return redirect(url_for("control.members", status="archived"))

    if member_history(member_id):
        flash("This member has linked history. You can archive their record to preserve it.", "error")
        return redirect(url_for("control.edit_member", member_id=member_id))
    try:
        revoke_admin_role(member)
        db.session.execute(sa.delete(Account).where(Account.member_id == member_id))
        db.session.execute(
            sa.delete(MemberTenure).where(MemberTenure.member_id == member_id).execution_options(
                synchronize_session=False)
        )
        # Keep the ORM from trying to unlink the tenure rows already removed in this transaction.
        db.session.expire(member, ["tenures"])
        db.session.delete(member)
        db.session.commit()
    except IntegrityError as error:
        db.session.rollback()
        if getattr(error.orig, "pgcode", None) != "23503":
            raise
        flash("Linked records prevent deletion. You can archive this member.", "error")
        return redirect(url_for("control.edit_member", member_id=member_id))

    flash("Member deleted.", "success")
    return redirect(url_for("control.members"))


@control.post("/members/<int:member_id>/password-link")
def member_password_link(member_id):
    member = member_for_update(member_id)
    if active_privilege(member) != "Member" and g.admin.privilege != "Superadmin":
        abort(403)
    if not member_is_active(member):
        abort(409, description="This member must be enrolled in the current academic year.")
    link, email = issue_password_link(member=member)
    return render_template(
        "password_link.html", link=link, email=email, name=member.name,
        back_url=url_for("control.edit_member", member_id=member_id),
    )


@control.get("/accounts")
def accounts():
    if g.admin.privilege != "Superadmin":
        abort(403)
    standalone = db.session.execute(
        sa.select(Account, Admin).join(Account.admin)
        .where(Admin.status == "active", Admin.privilege.in_(("Admin", "Superadmin")))
        .order_by(Admin.name, Account.account_id)
    ).all()
    return render_template("accounts.html", accounts=standalone)


@control.post("/accounts/<int:account_id>/password-link")
def admin_password_link(account_id):
    if g.admin.privilege != "Superadmin":
        abort(403)
    account = db.session.get(Account, account_id, with_for_update=True)
    if account is None or account.member_id is not None or active_admin(account.admin) is None:
        abort(404)
    link, email = issue_password_link(account=account)
    return render_template(
        "password_link.html", link=link, email=email, name=account.admin.name,
        back_url=url_for("control.accounts"),
    )
