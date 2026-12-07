"""
Active members' profile, enrolments and pitch ballots.
"""

from datetime import datetime, timezone

import sqlalchemy as sa
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy.orm import joinedload, selectinload


from .forms import BallotForm, CORE_ITEMS, FUND_FUNCTION_CHOICES, fund_function_option, read_sentiment
from .sentiment import CATEGORY_LABELS, DRIVERS_BY_CATEGORY, DRIVER_LABELS
from models import Account, Member, MemberTenure, Pitch, SourceRow, VoteSentiment, VotingRecord, db, normalize_email
from .audit import identify_write
from .auth import enrolled_in, member_is_active, tenure_year
from .compliance import compliance_policy, strike_balances

from .reporting import (
    BALLOTS, PASS_PERCENT, annual_tenures, ballot_from_record, member_names, pitch_totals,
    recorded_ballots, required_ballots, snapshot_weights, voter_id_expression,
)
from setup.activity import LONDON, current_academic_year, normalize_academic_year


member_portal = Blueprint("member_portal", __name__, url_prefix="/member")
LIVE_SOURCE = "web"
DIRECTION_BALLOTS = {"buy": ("B", "DB"), "sell": ("S", "H")}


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


def ballot_saved_at(record):
    saved = record.submitted_at or record.vote_recorded
    if saved is not None:
        return (saved if saved.tzinfo is not None else saved.replace(tzinfo=LONDON)).astimezone(timezone.utc)


def ballot_history_order(entry):
    record, _ = entry
    return ballot_saved_at(record) or datetime.min.replace(tzinfo=timezone.utc), record.record_id


def pitch_name(pitch):
    return pitch.asset.display_name.casefold(), (pitch.side or "").casefold()


def overall_sentiment(entry):
    record, ballot = entry
    if ballot.kind != "missing" and (overall := record.sentiment_ratings.get("overall")) is not None:
        return overall.score


HISTORY_COLUMNS = {
    "date": ("Pitch date", lambda row: row[0].pitch.recorded_date),
    "pitch": ("Pitch", lambda row: pitch_name(row[0].pitch)),
    "vote": ("Your vote", lambda row: row[1].label.casefold()),
    "saved": ("Last saved (London)", lambda row: ballot_saved_at(row[0])),
    "sentiment": ("Overall sentiment", overall_sentiment),
    "reason": ("Reason", lambda row: row[0].reason.casefold() if row[0].reason else None),
    "feedback": ("Feedback", lambda row: row[0].feedback.casefold() if row[0].feedback else None),
}
RESULT_COLUMNS = {
    "date": ("Pitch date", lambda row: row[0].recorded_date),
    "pitch": ("Pitch", lambda row: pitch_name(row[0])),
    "turnout": ("Turnout", lambda row: row[1].turnout),
    "for": ("For", lambda row: row[1].votes_for),
    "against": ("Against", lambda row: row[1].votes_against),
    "abstained": ("Abstained", lambda row: row[1].abstentions),
    "unweighted": ("Unweighted support", lambda row: row[1].support),
    "weighted": ("Weighted support", lambda row: row[2].support),
    "outcome": ("Outcome", lambda row: (row[2].outcome or "No decision").casefold()),
}


def sort_voting_table(rows, columns, prefix, default_column):
    column = request.args.get(f"{prefix}_sort", default_column)
    if column not in columns:
        column = default_column
    direction = request.args.get(f"{prefix}_direction")
    if direction not in {"asc", "desc"}:
        direction = "desc" if column == default_column else "asc"
    key = columns[column][1]
    present, missing = [], []
    for row in rows:
        value = key(row)
        if value is None:
            missing.append(row)
        else:
            present.append((value, row))
    present.sort(key=lambda item: item[0], reverse=direction == "desc")
    return [row for _, row in present] + missing, {"column": column, "direction": direction}


def member_years(member_id):
    years = db.session.scalars(sa.select(MemberTenure.academic_year).where(MemberTenure.member_id == member_id))
    return {year for value in years if (year := normalized_year(value))}


def own_ballots(member_id, pitch_ids=None):
    if pitch_ids is not None and not pitch_ids:
        return {}
    query = member_vote_records(member_id)
    if pitch_ids is None:
        query = query.options(
            joinedload(VotingRecord.pitch).joinedload(Pitch.asset),
            selectinload(VotingRecord.sentiment_ratings),
        )
    else:
        query = query.where(VotingRecord.pitch_id.in_(pitch_ids))
    own = {}
    for record in db.session.scalars(query):
        ballot = ballot_from_record(record.vote, record.vote_state)
        previous = own.get(record.pitch_id)
        if ballot and (previous is None or (previous[1].kind == "missing" and ballot.kind != "missing")):
            own[record.pitch_id] = (record, ballot)
    return own


@member_portal.get("")
@member_portal.get("/")
def index():
    member_id = g.member.member_id
    now = db.session.scalar(sa.select(sa.func.clock_timestamp()))
    years = member_years(member_id)
    open_pitches = db.session.scalars(
        sa.select(Pitch).options(joinedload(Pitch.asset))
        .where(voting_open(now),
               sa.or_(Pitch.eligible_member_ids.is_(None), member_id == sa.any_(Pitch.eligible_member_ids),
                      member_id == sa.any_(Pitch.pitching_member_ids)),
               sa.func.replace(sa.func.btrim(Pitch.effective_year), "-", "/").in_(years),
               sa.func.lower(sa.func.btrim(Pitch.side)).in_(tuple(DIRECTION_BALLOTS)))
        .order_by(Pitch.end_voting, Pitch.pitch_id)
    ).all()
    own = own_ballots(member_id, [pitch.pitch_id for pitch in open_pitches])
    presenters = member_names({member_id for pitch in open_pitches for member_id in pitch.pitching_member_ids or []})
    return render_template("member_portal.html", open_pitches=open_pitches, own=own, presenters=presenters, london=LONDON)


@member_portal.get("/details")
def details():
    member_id = g.member.member_id
    tenures = db.session.scalars(
        sa.select(MemberTenure).options(joinedload(MemberTenure.fund_function))
        .where(MemberTenure.member_id == member_id)
        .order_by(tenure_year().desc(), MemberTenure.member_year_id.desc())
    ).all()
    return render_template("member_details.html", member=g.member, tenures=tenures, role_name=role_name)


@member_portal.get("/voting-history")
def voting_history():
    member_id = g.member.member_id
    now = db.session.scalar(sa.select(sa.func.clock_timestamp()))
    years = member_years(member_id)
    own = own_ballots(member_id)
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
    required = {pitch.pitch_id: required_ballots(pitch, ballots.get(pitch.pitch_id, {})) for pitch in closed_pitches}
    ids_by_year = {}
    for pitch in closed_pitches:
        if pitch.voting_weights is None:
            ids = ids_by_year.setdefault(normalized_year(pitch.effective_year), set())
            ids.update(voter for voter in required[pitch.pitch_id] if isinstance(voter, int))
    annual = {year: annual_tenures(ids, year) for year, ids in ids_by_year.items() if year and ids}
    closed = []
    for pitch in closed_pitches:
        tenures = annual.get(normalized_year(pitch.effective_year), {})
        closed.append((pitch, *pitch_totals(pitch, required[pitch.pitch_id], tenures)))
    history = sorted(own.values(), key=ballot_history_order, reverse=True)
    history, history_sort = sort_voting_table(history, HISTORY_COLUMNS, "history", "saved")
    closed, results_sort = sort_voting_table(closed, RESULT_COLUMNS, "results", "date")
    return render_template("member_voting_history.html", history=history, closed=closed, london=LONDON,
                           history_columns=HISTORY_COLUMNS, result_columns=RESULT_COLUMNS, history_sort=history_sort,
                           results_sort=results_sort, pass_percent=PASS_PERCENT,
                           category_labels=CATEGORY_LABELS, drivers_by_category=DRIVERS_BY_CATEGORY)


@member_portal.get("/compliance")
def compliance():
    now = datetime.now(LONDON)
    years = sorted(member_years(g.member.member_id), reverse=True)
    if not years:
        abort(404)
    requested = request.args.get("year")
    current = current_academic_year(now.date())
    year = normalized_year(requested) if requested else (current if current in years else years[0])
    if year not in years:
        abort(404)
    policy = compliance_policy(year)
    balance = strike_balances(year, now, {g.member.member_id: g.member}, policy)[0]
    return render_template("member_compliance.html", years=years, year=year, balance=balance, policy=policy, london=LONDON)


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
    form.vote.choices = [(code, BALLOTS[code].label) for code in choices]

    ratings = None
    sentiment_error = None

    if writing:
        selected_drivers = set(request.form.getlist("driver")) & DRIVER_LABELS.keys()
        insufficient = set(request.form.getlist("sentiment_insufficient"))
        sentiment_values = {
            code: "insufficient" if code in insufficient else request.form.get(f"sentiment.{code}")
            for code in (*CORE_ITEMS, *selected_drivers)
        }
        try:
            ratings = read_sentiment(request.form)
        except ValueError as error:
            sentiment_error = str(error)
    else:
        saved_ratings = record.sentiment_ratings if record is not None else {}
        sentiment_values = {
            code: "insufficient" if rating.score is None else str(rating.score)
            for code, rating in saved_ratings.items()
        }
        selected_drivers = set(saved_ratings) & DRIVER_LABELS.keys()

    if form.validate_on_submit() and ratings is not None:
        now = db.session.scalar(sa.select(sa.func.clock_timestamp()))
        if not pitch.begin_voting <= now < pitch.end_voting:
            abort(409, description="Voting is closed for this pitch.")

        identify_write("member_portal.vote", account=g.account, actor_name=g.member.name)
        save_voter_roster(pitch, year)

        if record is None:
            record = VotingRecord(
                pitch_id=pitch_id,
                effective_year=year,
                side=pitch.side,
                match_status="matched",
                source_kind=LIVE_SOURCE,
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

        saved_ratings = record.sentiment_ratings
        for code in saved_ratings.keys() - ratings.keys():
            del saved_ratings[code]
        for code, score in ratings.items():
            if code in saved_ratings:
                saved_ratings[code].score = score
            else:
                saved_ratings[code] = VoteSentiment(item_code=code, score=score)

        db.session.commit()
        flash("Your ballot was saved.", "success")
        return redirect(url_for(
            "member_portal.voting_history",
            _anchor=f"ballot-history-{pitch_id}",
        ))

    return render_template(
        "ballot.html",
        pitch=pitch,
        form=form,
        record=record,
        london=LONDON,
        presenters=member_names(pitch.pitching_member_ids or []),
        category_labels=CATEGORY_LABELS,
        drivers_by_category=DRIVERS_BY_CATEGORY,
        sentiment_values=sentiment_values,
        selected_drivers=selected_drivers,
        open_categories={code.split(".", 1)[0] for code in selected_drivers},
        sentiment_error=sentiment_error,
    ), 422 if writing else 200
