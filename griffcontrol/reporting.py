"""Build voting and attendance statistics for one academic year."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.orm import joinedload, selectinload

from models import (
    ATTENDED_STATUSES, EXCUSED_STATUSES, Course, EXECUTIVE_FUNCTION_CODES, Meeting, MeetingMember, Member, MemberTenure,
    Pitch, SourceRow, VotingRecord, db,
)
from .sentiment import CORE_SENTIMENT_LABELS, DRIVER_LABELS
from setup.activity import LONDON


@dataclass(frozen=True)
class Ballot:
    code: str
    label: str
    kind: str


BALLOTS = {
    "B": Ballot("B", "Buy", "for"),
    "S": Ballot("S", "Sell", "for"),
    "DB": Ballot("DB", "Don't buy", "against"),
    "H": Ballot("H", "Hold", "against"),
    "N": Ballot("N", "No vote", "missing"),
    "For": Ballot("For", "For the pitch", "for"),
    "Against": Ballot("Against", "Against the pitch", "against"),
    "Abstain": Ballot("Abstain", "Abstained", "abstain"),
}
VOTE_CODES = {
    "b": "B", "buy": "B", "s": "S", "sell": "S", "db": "DB", "don't buy": "DB", "do not buy": "DB",
    "h": "H", "hold": "H", "n": "N", "no vote": "N", "for": "For", "against": "Against",
    "abstain": "Abstain", "abstained": "Abstain",
}
MEMBER_GROUPS = ("Executive Committee", "Sector Heads", "Senior Analysts", "Analysts", "Other members", "Unmatched voters")
PASS_PERCENT = 51
ATTENDANCE_MARKS = {
    "present": ("P", "Present", "for"),
    "late": ("L", "Late 15+ minutes", "for"),
    "excused": ("E", "Excused absence", "excused"),
    "duty": ("D", "VC duty", "missing"),
    "unrecorded": ("U", "Unrecorded", "missing"),
    "absent": ("A", "Unexcused absence", "against"),
}
ATTENDANCE_LEGEND = {code: (label, style) for code, label, style in ATTENDANCE_MARKS.values()}
ATTENDANCE_LEGEND["S"] = ("Scheduled", "missing")


def ratio(numerator, denominator):
    return Decimal(numerator) / Decimal(denominator) if denominator else None


@dataclass(frozen=True)
class VoteTotals:
    votes_for: int | Decimal
    votes_against: int | Decimal
    no_votes: int | Decimal
    abstentions: int | Decimal = 0

    @property
    def decisive(self):
        return self.votes_for + self.votes_against

    @property
    def cast(self):
        return self.decisive + self.abstentions

    @property
    def available(self):
        return self.cast + self.no_votes

    @property
    def turnout(self):
        return ratio(self.cast, self.available)

    @property
    def support(self):
        return ratio(self.votes_for, self.decisive)

    @property
    def outcome(self):
        if not self.decisive:
            return None
        return "Passed" if self.votes_for * 100 >= self.decisive * PASS_PERCENT else "Did not pass"


@dataclass(frozen=True)
class PitchResult:
    pitch: Pitch
    presenters: tuple[str, ...]
    weighted: VoteTotals
    unweighted: VoteTotals
    pending: bool


@dataclass(frozen=True)
class PitchBallotResult:
    member_id: int | None
    name: str
    sex: str | None
    course: str | None
    fund_year: int | None
    uni_year: int | None
    recorded_at: datetime | None
    vote: str
    reason: str | None
    feedback: str | None
    source_row_id: int | None = None
    sentiment_scores: dict[str, Decimal | None] = field(default_factory=dict)


@dataclass(frozen=True)
class PitchResults:
    pitch: Pitch
    ballots: tuple[PitchBallotResult, ...]
    sentiment: dict | None = None


@dataclass(frozen=True)
class VoteCell:
    ballot: Ballot | None
    outside_roster: bool


@dataclass(frozen=True)
class MemberResult:
    name: str
    fund_year: int | None
    uni_year: int | None
    turnout: Decimal | None
    cells: tuple[VoteCell | str | None, ...]
    member_id: int | None


@dataclass(frozen=True)
class VotingReport:
    members: tuple
    pitches: tuple[PitchResult, ...]
    weighted_turnout: Decimal | None
    unweighted_turnout: Decimal | None


@dataclass(frozen=True)
class AttendanceTotals:
    eligible: int
    attended: int
    excused: int

    @property
    def absent(self):
        return self.eligible - self.attended - self.excused

    @property
    def rate(self):
        return ratio(self.attended, self.eligible)


@dataclass(frozen=True)
class MeetingResult:
    meeting: Meeting
    totals: AttendanceTotals | None
    scheduled: bool


@dataclass(frozen=True)
class AttendanceReport:
    members: tuple
    meetings: tuple[MeetingResult, ...]
    totals: AttendanceTotals


@dataclass(frozen=True)
class VotingParticipation:
    required: int
    submitted: int

    @property
    def rate(self):
        return ratio(self.submitted, self.required)


@dataclass(frozen=True)
class MemberParticipation:
    attendance: AttendanceTotals
    voting: VotingParticipation


def member_group_and_weight(tenure):
    role = tenure.fund_function if tenure else None
    code = role.name.strip().lower() if role else ""
    if code in EXECUTIVE_FUNCTION_CODES:
        group, default = "Executive Committee", 5
    elif code in {"s", "sh", "sector head"}:
        group, default = "Sector Heads", 4
    elif (tenure and tenure.is_senior_analyst) or code == "senior analyst":
        group, default = "Senior Analysts", 3
    elif code in {"a", "analyst"}:
        group, default = "Analysts", 2 if tenure.fund_tenure in range(2, 7) else 1
    else:
        group, default = "Other members", 1
    weight = role.voting_weight if role and role.voting_weight is not None else default
    return group, weight


def member_names(member_ids):
    return dict(db.session.execute(
        sa.select(Member.member_id, Member.name).where(Member.member_id.in_(member_ids))
    ).all())


def annual_tenures(member_ids, year):
    tenures = {}
    for tenure in db.session.scalars(
        sa.select(MemberTenure).options(joinedload(MemberTenure.fund_function))
        .where(
            MemberTenure.member_id.in_(member_ids),
            sa.func.replace(sa.func.btrim(MemberTenure.academic_year), "-", "/") == year,
        )
        .order_by(MemberTenure.member_year_id)
    ):
        tenures.setdefault(tenure.member_id, tenure)
    return tenures


def snapshot_weights(member_ids, year):
    tenures = annual_tenures(member_ids, year)
    return {str(member_id): str(member_group_and_weight(tenures.get(member_id))[1]) for member_id in member_ids}


def grouped_rows(groups):
    return tuple((group, sorted(groups[group], key=lambda row: row.name.casefold()))
                 for group in MEMBER_GROUPS if groups[group])


def ballot_from_record(vote, vote_state):
    state = (vote_state or "").strip().lower()
    if state in {"blank", "annotation", "unrecognised", "unrecognized"}:
        return None
    code = "N" if state == "no vote" else VOTE_CODES.get((vote or "").strip().lower())
    return BALLOTS.get(code)


def voter_id_expression():
    return sa.func.coalesce(VotingRecord.student_id, SourceRow.member_id, MemberTenure.member_id)


def vote_records(pitch_ids, *columns):
    return (
        sa.select(*columns, voter_id_expression().label("member_id")).select_from(VotingRecord)
        .outerjoin(SourceRow, SourceRow.source_row_id == VotingRecord.source_row_id)
        .outerjoin(MemberTenure, MemberTenure.member_year_id == VotingRecord.member_year_id)
        .where(VotingRecord.pitch_id.in_(pitch_ids), VotingRecord.duplicate_of_record_id.is_(None))
        .order_by(VotingRecord.record_id)
    )


def recorded_ballots(pitch_ids):
    if not pitch_ids:
        return {}
    records = db.session.execute(vote_records(
        pitch_ids, VotingRecord.pitch_id, VotingRecord.student_id, VotingRecord.source_row_id,
        VotingRecord.vote, VotingRecord.vote_state,
    ))
    selected = defaultdict(dict)
    for record in records:
        ballot = ballot_from_record(record.vote, record.vote_state)
        if ballot is None:
            continue
        voter = record.member_id if record.member_id is not None else ("source", record.source_row_id)
        pitch_ballots = selected[record.pitch_id]
        # Prefer a cast ballot to a placeholder when both refer to the same voter.
        priority = (ballot.kind != "missing", record.student_id is not None)
        if voter not in pitch_ballots or priority > pitch_ballots[voter][0]:
            pitch_ballots[voter] = (priority, ballot)
    return {pitch_id: {voter: value[1] for voter, value in ballots.items()} for pitch_id, ballots in selected.items()}


def pitch_vote_label(record, ballot):
    if ballot is not None:
        return ballot.label
    if record is not None and (record.vote_state or "").strip().lower() not in {"blank", "annotation"}:
        return record.vote_description or record.vote or "No vote"
    return "No vote"


def summarise_sentiment(ballots):
    ratings_by_code = defaultdict(list)
    ballot_count = 0

    for ballot in ballots:
        if not ballot.sentiment_scores:
            continue
        ballot_count += 1
        for code, score in ballot.sentiment_scores.items():
            ratings_by_code[code].append(score)

    if ballot_count == 0:
        return None

    def summary_row(code, label):
        submitted = ratings_by_code.get(code, ())
        scored = [score for score in submitted if score is not None]
        return {
            "label": label,
            "mean": ratio(sum(scored), len(scored)),
            "rated": len(scored),
            "insufficient": len(submitted) - len(scored),
            "selected_share": ratio(len(submitted), ballot_count),
        }

    return {
        "ballots": ballot_count,
        "categories": [
            summary_row(code, label) for code, label in CORE_SENTIMENT_LABELS.items()
        ],
        "drivers": [
            {"category": code.partition(".")[0], **summary_row(code, label)}
            for code, label in DRIVER_LABELS.items()
            if code in ratings_by_code
        ],
    }


def build_pitch_results(pitch, year):
    selected = {}
    query = vote_records([pitch.pitch_id], VotingRecord).options(
        selectinload(VotingRecord.sentiment_ratings)
    )
    for record, member_id in db.session.execute(query):
        ballot = ballot_from_record(record.vote, record.vote_state)
        voter = member_id if member_id is not None else ("source", record.source_row_id)
        # The latest online save takes precedence over imported entries and placeholders.
        priority = (
            record.submitted_at or datetime.min.replace(tzinfo=timezone.utc),
            ballot is not None and ballot.kind != "missing",
            ballot is not None,
            record.student_id is not None,
        )
        previous = selected.get(voter)
        if previous is None or priority > previous[0]:
            selected[voter] = (priority, record, ballot)

    ids = set(pitch.eligible_member_ids or ())
    ids.update(voter for voter in selected if isinstance(voter, int))
    details = {
        member_id: (name, sex, course)
        for member_id, name, sex, course in db.session.execute(
            sa.select(Member.member_id, Member.name, Member.gender, Course.course_name)
            .outerjoin(Member.course).where(Member.member_id.in_(ids))
        )
    }
    tenures = annual_tenures(ids, year)

    def result_row(member_id, record, ballot):
        source_id = record.source_row_id if record is not None else None
        if member_id is None:
            name, sex, course = f"Unmatched voter {source_id}", None, None
        else:
            name, sex, course = details.get(member_id, (f"Member {member_id}", None, None))
        tenure = tenures.get(member_id)
        recorded_at = None
        scores = {}
        if record is not None:
            recorded_at = record.submitted_at.astimezone(LONDON) if record.submitted_at else record.vote_recorded
            if ballot is not None and ballot.kind != "missing" and "overall" in record.sentiment_ratings:
                scores = {code: rating.score for code, rating in record.sentiment_ratings.items()}
        return PitchBallotResult(
            member_id, name, sex, course, tenure.fund_tenure if tenure else None,
            tenure.university_year if tenure else None, recorded_at, pitch_vote_label(record, ballot),
            record.reason if record else None, record.feedback if record else None, source_id,
            sentiment_scores=scores,
        )

    rows = []
    for member_id in ids:
        _, record, ballot = selected.get(member_id, (None, None, None))
        rows.append(result_row(member_id, record, ballot))
    rows.extend(
        result_row(None, record, ballot) for voter, (_, record, ballot) in selected.items()
        if not isinstance(voter, int)
    )
    rows.sort(key=lambda row: (row.member_id is None, row.name.casefold(), row.member_id or row.source_row_id or 0))
    return PitchResults(pitch, tuple(rows), summarise_sentiment(rows))


def required_ballots(pitch, recorded):
    if pitch.eligible_member_ids is None:
        return recorded
    return {member_id: recorded.get(member_id, BALLOTS["N"]) for member_id in pitch.eligible_member_ids}


def pitches_in_year(year):
    return sa.select(Pitch).where(sa.func.replace(sa.func.btrim(Pitch.effective_year), "-", "/") == year)


def totals(counts):
    return VoteTotals(counts["for"], counts["against"], counts["missing"], counts["abstain"])


def pitch_weight(pitch, voter, fallback):
    saved = (pitch.voting_weights or {}).get(str(voter))
    return Decimal(saved) if saved is not None else fallback


def pitch_totals(pitch, required, tenures):
    unweighted, weighted = Counter(), Counter()
    for voter, ballot in required.items():
        default = member_group_and_weight(tenures.get(voter))[1]
        unweighted[ballot.kind] += 1
        weighted[ballot.kind] += pitch_weight(pitch, voter, default)
    return totals(unweighted), totals(weighted)


def average_turnout(summaries):
    turnouts = [summary.turnout for summary in summaries if summary.turnout is not None]
    return ratio(sum(turnouts), len(turnouts))


def build_voting_report(year, now):
    pitches = db.session.scalars(
        pitches_in_year(year).options(joinedload(Pitch.asset))
        .order_by(Pitch.recorded_date.asc().nulls_last(), Pitch.pitch_id)
    ).all()
    if not pitches:
        return VotingReport((), (), None, None)

    pitch_ids = [pitch.pitch_id for pitch in pitches]
    ballots = recorded_ballots(pitch_ids)
    required = {pitch.pitch_id: required_ballots(pitch, ballots.get(pitch.pitch_id, {})) for pitch in pitches}
    voters = {voter for recorded in ballots.values() for voter in recorded}
    voters.update(voter for eligible in required.values() for voter in eligible)
    member_ids = {voter for voter in voters if isinstance(voter, int)}
    presenter_ids = {member_id for pitch in pitches for member_id in (pitch.pitching_member_ids or [])}
    names = member_names(member_ids | presenter_ids)
    tenures = annual_tenures(member_ids, year)

    groups = defaultdict(list)
    for voter in voters:
        tenure = tenures.get(voter)
        if isinstance(voter, int):
            name = names.get(voter, f"Member {voter}")
            group = member_group_and_weight(tenure)[0]
        else:
            name, group = f"Unmatched voter {voter[1]}", "Unmatched voters"
        eligible_count = cast_count = 0
        cells = []
        for pitch_id in pitch_ids:
            recorded = ballots.get(pitch_id, {}).get(voter)
            ballot = required[pitch_id].get(voter)
            cells.append(VoteCell(ballot or recorded, ballot is None and recorded is not None))
            if ballot is not None:
                eligible_count += 1
                cast_count += ballot.kind != "missing"
        member_id = voter if isinstance(voter, int) else None
        groups[group].append(MemberResult(
            name, tenure.fund_tenure if tenure else None, tenure.university_year if tenure else None,
            ratio(cast_count, eligible_count), tuple(cells), member_id,
        ))

    results = []
    for pitch in pitches:
        unweighted, weighted = pitch_totals(pitch, required[pitch.pitch_id], tenures)
        presenters = tuple(names.get(member_id, f"Member {member_id}") for member_id in (pitch.pitching_member_ids or ()))
        pending = bool((pitch.begin_voting and now < pitch.begin_voting) or (pitch.end_voting and now < pitch.end_voting))
        results.append(PitchResult(pitch, presenters, weighted, unweighted, pending))
    return VotingReport(
        grouped_rows(groups), tuple(results), average_turnout(pitch.weighted for pitch in results),
        average_turnout(pitch.unweighted for pitch in results),
    )


def attendance_mark(entry):
    return ATTENDANCE_MARKS[entry.attended][0]


def attendance_totals(counts):
    attended = sum(counts[ATTENDANCE_MARKS[status][0]] for status in ATTENDED_STATUSES)
    excused = sum(counts[ATTENDANCE_MARKS[status][0]] for status in EXCUSED_STATUSES)
    return AttendanceTotals(attended + excused + counts["A"], attended, excused)


def attendance_counted(meeting, now):
    return meeting.meeting_at <= now and meeting.counts_for_compliance and meeting.attendance_reviewed


def roster_required(tenure, day):
    return tenure is None or tenure.left_on is None or day < tenure.left_on


def build_attendance_report(year, now):
    meetings = db.session.scalars(
        sa.select(Meeting).options(selectinload(Meeting.roster))
        .where(Meeting.academic_year == year)
        .order_by(Meeting.meeting_at)
    ).all()
    results, roster_marks = [], []
    member_ids = {entry.member_id for meeting in meetings for entry in meeting.roster}
    names = member_names(member_ids)
    tenures = annual_tenures(member_ids, year)
    for meeting in meetings:
        scheduled = meeting.meeting_at > now
        day = meeting.meeting_at.astimezone(LONDON).date()
        marks = {entry.member_id: "S" if scheduled else attendance_mark(entry) for entry in meeting.roster
                 if roster_required(tenures.get(entry.member_id), day)}
        roster_marks.append(marks)
        meeting_totals = attendance_totals(Counter(marks.values())) if attendance_counted(meeting, now) else None
        results.append(MeetingResult(meeting, meeting_totals, scheduled))

    groups = defaultdict(list)
    for member_id in member_ids:
        tenure = tenures.get(member_id)
        group, _ = member_group_and_weight(tenure)
        cells = tuple(marks.get(member_id) for marks in roster_marks)
        rate = attendance_totals(Counter(cell for cell, result in zip(cells, results) if result.totals is not None)).rate
        groups[group].append(MemberResult(
            names[member_id], tenure.fund_tenure if tenure else None, tenure.university_year if tenure else None,
            rate, cells, member_id,
        ))

    held = [result.totals for result in results if result.totals is not None]
    return AttendanceReport(
        grouped_rows(groups), tuple(results), AttendanceTotals(
            sum(total.eligible for total in held), sum(total.attended for total in held), sum(total.excused for total in held),
        ),
    )


def member_participation(year, now, member_ids):
    if not member_ids:
        return {}
    attendance = defaultdict(Counter)
    tenures = annual_tenures(member_ids, year)
    for entry, when in db.session.execute(
        sa.select(MeetingMember, Meeting.meeting_at).join(Meeting)
        .where(Meeting.academic_year == year, Meeting.meeting_at <= now, MeetingMember.member_id.in_(member_ids),
               Meeting.counts_for_compliance, Meeting.attendance_reviewed)
    ):
        if roster_required(tenures.get(entry.member_id), when.astimezone(LONDON).date()):
            attendance[entry.member_id][attendance_mark(entry)] += 1

    pitches = db.session.scalars(pitches_in_year(year).where(sa.or_(
        Pitch.begin_voting <= now,
        sa.and_(Pitch.begin_voting.is_(None), sa.or_(Pitch.recorded_date <= now.date(), Pitch.recorded_date.is_(None))),
    ))).all()
    ballots = recorded_ballots([pitch.pitch_id for pitch in pitches]) if pitches else {}
    voting = defaultdict(Counter)
    for pitch in pitches:
        for member_id, ballot in required_ballots(pitch, ballots.get(pitch.pitch_id, {})).items():
            cutoff = pitch.end_voting.astimezone(LONDON).date() if pitch.end_voting else pitch.recorded_date
            if member_id in member_ids and (cutoff is None or roster_required(tenures.get(member_id), cutoff)):
                voting[member_id][ballot.kind] += 1

    rows = {}
    for member_id in member_ids:
        votes = voting[member_id]
        required = sum(votes.values())
        rows[member_id] = MemberParticipation(
            attendance_totals(attendance[member_id]),
            VotingParticipation(required, required - votes["missing"]),
        )
    return rows
