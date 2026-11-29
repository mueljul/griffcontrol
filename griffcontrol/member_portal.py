"""Active members' profile, enrolments and pitch ballots."""

from datetime import date, datetime, time, timezone

import sqlalchemy as sa
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy.orm import joinedload

from .audit import identify_write
from .auth import enrolled_in, member_is_active, tenure_year
from .forms import BallotForm, FUND_FUNCTION_CHOICES, fund_function_option
from .reporting import (
    BALLOTS, PASS_PERCENT, annual_tenures, ballot_from_record, member_names, pitch_totals,
    recorded_ballots, snapshot_weights, voter_id_expression,
)
from models import Account, Member, MemberTenure, Pitch, SourceRow, VotingRecord, db, normalize_email
from setup.activity import LONDON, normalize_academic_year


member_portal = Blueprint("member_portal", __name__, url_prefix="/member")
LIVE_SOURCE = "web"
DIRECTION_BALLOTS = {"buy": ("B", "DB", "Abstain"), "sell": ("S", "H", "Abstain")}


def voting_open(now):
    return sa.and_(Pitch.begin_voting <= now, Pitch.end_voting > now)


def normalized_year(value):
    try:
        return normalize_academic_year(value or "")
    except ValueError:
        return None


def voter_roster(pitch, year):
    """Use the saved roster or annual enrolments, and include enrolled presenters."""
    saved = set(pitch.eligible_member_ids or [])
    if not year:
        return sorted(saved)
    members = sa.select(Member.member_id).where(Member.archived_at.is_(None), enrolled_in(year))
    if pitch.eligible_member_ids is not None:
        missing_presenters = set(pitch.pitching_member_ids or []) - saved
        if not missing_presenters:
            return sorted(saved)
        members = members.where(Member.member_id.in_(missing_presenters))
    return sorted(saved.union(db.session.scalars(members)))


def save_voter_roster(pitch, year):
    roster = voter_roster(pitch, year)
    if pitch.eligible_member_ids != roster:
        pitch.eligible_member_ids = roster
    weights = pitch.voting_weights or {}
    missing = [member_id for member_id in roster if str(member_id) not in weights]
    if pitch.voting_weights is None or missing:
        pitch.voting_weights = weights | snapshot_weights(missing, year)


def role_name(tenure):
    return dict(FUND_FUNCTION_CHOICES).get(fund_function_option(tenure)) or (
        tenure.fund_function.name if tenure.fund_function else None
    )


@member_portal.before_request
def require_member():
    if g.member is None:
        if g.account is not None:
            abort(403)
        return redirect(url_for("auth.login"))


def member_vote_records(member_id):
    return (
        sa.select(VotingRecord)
        .outerjoin(SourceRow, SourceRow.source_row_id == VotingRecord.source_row_id)
        .outerjoin(MemberTenure, MemberTenure.member_year_id == VotingRecord.member_year_id)
        .where(voter_id_expression() == member_id, VotingRecord.duplicate_of_record_id.is_(None))
        .order_by(
            VotingRecord.submitted_at.desc().nulls_last(),
            VotingRecord.student_id.is_not(None).desc(),
            VotingRecord.record_id,
        )
    )


def ballot_history_order(entry):
    record, _ = entry
    saved = record.submitted_at or record.vote_recorded or datetime.combine(record.pitch.recorded_date or date.min, time.min)
    if saved.tzinfo is None:
        saved = saved.replace(tzinfo=LONDON)
    return saved.astimezone(timezone.utc), record.record_id


@member_portal.get("")
@member_portal.get("/")
def index():
    member_id = g.member.member_id
    tenures = db.session.scalars(
        sa.select(MemberTenure).options(joinedload(MemberTenure.fund_function))
        .where(MemberTenure.member_id == member_id)
        .order_by(tenure_year().desc(), MemberTenure.member_year_id.desc())
    ).all()
    own = {}
    records = db.session.scalars(
        member_vote_records(member_id).options(joinedload(VotingRecord.pitch).joinedload(Pitch.asset))
    )
    for record in records:
        ballot = ballot_from_record(record.vote, record.vote_state)
        previous = own.get(record.pitch_id)
        if ballot and (previous is None or (previous[1].kind == "missing" and ballot.kind != "missing")):
            own[record.pitch_id] = (record, ballot)
    now = db.session.scalar(sa.select(sa.func.clock_timestamp()))
    years = {year for tenure in tenures if (year := normalized_year(tenure.academic_year))}
    open_pitches = db.session.scalars(
        sa.select(Pitch).options(joinedload(Pitch.asset))
        .where(voting_open(now),
               sa.or_(Pitch.eligible_member_ids.is_(None), member_id == sa.any_(Pitch.eligible_member_ids),
                      member_id == sa.any_(Pitch.pitching_member_ids)),
               sa.func.replace(sa.func.btrim(Pitch.effective_year), "-", "/").in_(years),
               sa.func.lower(sa.func.btrim(Pitch.side)).in_(tuple(DIRECTION_BALLOTS)))
        .order_by(Pitch.end_voting, Pitch.pitch_id)
    ).all()
    closed_pitches = db.session.scalars(
        sa.select(Pitch).options(joinedload(Pitch.asset))
        .where(
            sa.or_(
                Pitch.end_voting <= now,
                sa.and_(Pitch.begin_voting.is_(None), Pitch.end_voting.is_(None), Pitch.recorded_date.is_not(None),
                        Pitch.recorded_date <= now.astimezone(LONDON).date()),
            ),
            sa.or_(member_id == sa.any_(Pitch.eligible_member_ids), Pitch.pitch_id.in_(own),
                   sa.func.replace(sa.func.btrim(Pitch.effective_year), "-", "/").in_(years)),
        )
        .order_by(Pitch.recorded_date.desc().nulls_last(), Pitch.pitch_id.desc())
    ).all()
    ballots = recorded_ballots([pitch.pitch_id for pitch in closed_pitches])
    ids_by_year = {}
    for pitch in closed_pitches:
        ids = ids_by_year.setdefault(normalized_year(pitch.effective_year), set())
        if pitch.voting_weights is None:
            roster = pitch.eligible_member_ids
            ids.update(voter for voter in (ballots.get(pitch.pitch_id, {}) if roster is None else roster)
                       if isinstance(voter, int))
    annual = {year: annual_tenures(ids, year) for year, ids in ids_by_year.items() if year and ids}
    closed = [
        (pitch, *pitch_totals(pitch, ballots.get(pitch.pitch_id, {}), annual.get(normalized_year(pitch.effective_year), {})))
        for pitch in closed_pitches
    ]
    history = sorted(own.values(), key=ballot_history_order, reverse=True)
    presenters = member_names({member_id for pitch in open_pitches for member_id in pitch.pitching_member_ids or []})
    return render_template(
        "member_portal.html", member=g.member, tenures=tenures, role_name=role_name, open_pitches=open_pitches, own=own,
        history=history, closed=closed, presenters=presenters, london=LONDON, pass_percent=PASS_PERCENT,
    )


@member_portal.route("/pitches/<int:pitch_id>/vote", methods=["GET", "POST"])
def vote(pitch_id):
    writing = request.method == "POST"
    member_id = g.member.member_id
    if writing:
        member = db.session.get(Member, member_id, with_for_update={"key_share": True}, populate_existing=True)
        account = db.session.get(Account, g.account.account_id, with_for_update=True, populate_existing=True)
        if (member is None or account is None or not member_is_active(member)
                or account.email != normalize_email(member.email) or account.session_version != g.account_session_version):
            abort(403)
    pitch = db.session.get(Pitch, pitch_id, with_for_update=writing)
    if pitch is None:
        abort(404)
    choices = DIRECTION_BALLOTS.get((pitch.side or "").strip().lower())
    year = normalized_year(pitch.effective_year)
    if member_id not in voter_roster(pitch, year):
        abort(404)
    tenure = annual_tenures([member_id], year).get(member_id)
    if choices is None or tenure is None or pitch.begin_voting is None or pitch.end_voting is None:
        abort(404)
    now = db.session.scalar(sa.select(sa.func.clock_timestamp()))
    if not pitch.begin_voting <= now < pitch.end_voting:
        if writing:
            abort(409, description="Voting is closed for this pitch.")
        flash("Voting is outside the scheduled window for this pitch.", "error")
        return redirect(url_for("member_portal.index"))

    record = db.session.scalar(sa.select(VotingRecord).where(
        VotingRecord.pitch_id == pitch_id, VotingRecord.student_id == member_id,
    ))
    if record is None:
        linked_records = db.session.scalars(
            member_vote_records(member_id).where(VotingRecord.pitch_id == pitch_id)
        ).all()
        if linked_records:
            record = next(
                (entry for entry in linked_records
                 if (ballot := ballot_from_record(entry.vote, entry.vote_state)) and ballot.kind != "missing"),
                linked_records[0],
            )
    form = BallotForm(obj=None if writing else record)
    if not writing and record is not None:
        saved_ballot = ballot_from_record(record.vote, record.vote_state)
        form.vote.data = saved_ballot.code if saved_ballot and saved_ballot.code in choices else ""
    form.vote.choices = [(code, BALLOTS[code].label if code != "Abstain" else code) for code in choices]
    if form.validate_on_submit():
        now = db.session.scalar(sa.select(sa.func.clock_timestamp()))
        if not pitch.begin_voting <= now < pitch.end_voting:
            abort(409, description="Voting is closed for this pitch.")
        identify_write("member_portal.vote", account=g.account, actor_name=g.member.name)
        save_voter_roster(pitch, year)
        if record is None:
            record = VotingRecord(
                pitch_id=pitch_id, effective_year=year, side=pitch.side, match_status="matched", source_kind=LIVE_SOURCE,
            )
            db.session.add(record)
        record.student_id = member_id
        record.member_year_id = tenure.member_year_id
        record.duplicate_of_record_id = None
        record.vote = form.vote.data
        record.vote_description = BALLOTS[record.vote].label
        record.vote_state = "valid"
        record.reason = form.reason.data
        record.feedback = form.feedback.data or None
        record.submitted_at = now
        record.vote_recorded = now.astimezone(LONDON).replace(tzinfo=None)
        db.session.commit()
        flash("Your ballot was saved.", "success")
        return redirect(url_for("member_portal.index", _anchor=f"ballot-history-{pitch_id}"))
    return render_template(
        "ballot.html", pitch=pitch, form=form, record=record, london=LONDON,
        presenters=member_names(pitch.pitching_member_ids or []),
    ), 422 if form.errors else 200
