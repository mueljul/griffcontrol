"""Calculate warnings and strikes from confirmed registers and approved decisions."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.orm import joinedload

from .auth import enrolled_in
from .reporting import annual_tenures, ballot_from_record, pitches_in_year, roster_required, vote_records, voter_id_expression
from models import (
    CompliancePolicy, Meeting, MeetingMember, Member, Pitch, StrikeAdjustment,
    VoteComplianceReview, VotingRecord, db,
)
from setup.activity import LONDON


OFFENCES = {
    "late_meeting": "Late to meeting (15+ minutes)",
    "absent": "Unexcused absence",
    "missing": "Missing vote",
    "inadequate": "Inadequate voting response",
}
DEFAULT_LADDER = {
    "late_meeting": ("0", "0.5", "0.5"),
    "absent": ("1", "1", "1"),
    "missing": ("1", "1", "1"),
    "inadequate": ("0", "0.5", "1"),
}
VOTE_COMPLIANCE_LABELS = {
    "received": "Received",
    "inadequate": "Inadequate response",
}


@dataclass(frozen=True)
class VoteCompliance:
    pitch: Pitch
    member_id: int
    status: str


@dataclass(frozen=True)
class StrikeEvent:
    when: datetime
    category: str
    label: str
    source: str
    points: Decimal
    warning: bool = False


@dataclass(frozen=True)
class StrikeBalance:
    member: Member
    sector: str | None
    standing: str
    attendance: Decimal
    voting: Decimal
    adjustments: Decimal
    total: Decimal
    warnings: int
    events: tuple[StrikeEvent, ...]


def compliance_policy(year):
    policy = db.session.get(CompliancePolicy, year)
    return policy if policy is not None else CompliancePolicy(
        academic_year=year, at_risk=Decimal(2), strike_limit=Decimal(3), ladder=DEFAULT_LADDER,
    )


def compliance_members(year):
    members = sa.select(Member).where(enrolled_in(year)).order_by(sa.func.lower(Member.name), Member.member_id)
    return {member.member_id: member for member in db.session.scalars(members)}


def vote_compliance(year, now, tenures, pitch_id=None):
    query = pitches_in_year(year).options(joinedload(Pitch.asset)).where(
        Pitch.counts_for_compliance, Pitch.eligible_member_ids.is_not(None), Pitch.end_voting <= now,
    ).order_by(Pitch.end_voting, Pitch.pitch_id)
    if pitch_id is not None:
        query = query.where(Pitch.pitch_id == pitch_id)
    pitches = db.session.scalars(query).all()
    if not pitches or not tenures:
        return []

    pitch_ids = [pitch.pitch_id for pitch in pitches]
    submissions = set()
    records = vote_records(pitch_ids, VotingRecord.pitch_id, VotingRecord.vote, VotingRecord.vote_state)
    for record in db.session.execute(records.where(voter_id_expression().in_(tenures))):
        ballot = ballot_from_record(record.vote, record.vote_state)
        if ballot is not None and ballot.kind != "missing":
            submissions.add((record.pitch_id, record.member_id))
    inadequate = set(db.session.execute(
        sa.select(VoteComplianceReview.pitch_id, VoteComplianceReview.member_id).where(
            VoteComplianceReview.pitch_id.in_(pitch_ids), VoteComplianceReview.member_id.in_(tenures),
            VoteComplianceReview.inadequate,
        )
    ).tuples())
    rows = []
    for pitch in pitches:
        day = pitch.end_voting.astimezone(LONDON).date()
        for member_id in sorted(set(pitch.eligible_member_ids) & tenures.keys()):
            if not roster_required(tenures[member_id], day):
                continue
            key = pitch.pitch_id, member_id
            if key not in submissions:
                status = "missing"
            else:
                status = "inadequate" if key in inadequate else "received"
            rows.append(VoteCompliance(pitch, member_id, status))
    return rows


def meeting_offences(year, now, tenures):
    entries = db.session.execute(sa.select(MeetingMember, Meeting).join(Meeting).where(
        Meeting.academic_year == year, Meeting.meeting_at <= now, Meeting.counts_for_compliance,
        Meeting.attendance_reviewed, MeetingMember.attended.in_(("late", "absent")),
        MeetingMember.member_id.in_(tenures),
    ))
    for entry, meeting in entries:
        if roster_required(tenures[entry.member_id], meeting.meeting_at.astimezone(LONDON).date()):
            offence = "late_meeting" if entry.attended == "late" else "absent"
            yield entry.member_id, meeting.meeting_at, meeting.meeting_id, "attendance", offence, "Meeting"


def strike_balances(year, now, members, policy, votes=None):
    if not members:
        return []
    tenures = annual_tenures(members, year)
    offences = list(meeting_offences(year, now, tenures))
    if votes is None:
        votes = vote_compliance(year, now, tenures)
    for vote in votes:
        if vote.status in ("missing", "inadequate"):
            offences.append((vote.member_id, vote.pitch.end_voting, vote.pitch.pitch_id, "voting", vote.status,
                             vote.pitch.asset.display_name))
    occurrences = Counter()
    events = defaultdict(list)
    for member_id, when, _, category, offence, name in sorted(offences, key=lambda row: (row[1], row[3], row[2], row[0])):
        key = member_id, offence
        points = Decimal(policy.ladder[offence][min(occurrences[key], 2)])
        occurrences[key] += 1
        events[member_id].append(StrikeEvent(when, category, OFFENCES[offence], name, points, warning=not points))

    for adjustment in db.session.scalars(sa.select(StrikeAdjustment).where(
        StrikeAdjustment.academic_year == year, StrikeAdjustment.member_id.in_(members), StrikeAdjustment.date_created <= now,
    ).order_by(StrikeAdjustment.adjustment_id)):
        label = "Adjustment reversal" if adjustment.reverses_id else "Approved adjustment"
        events[adjustment.member_id].append(StrikeEvent(adjustment.date_created, "adjustments", label, "", adjustment.points))

    balances = []
    today = now.astimezone(LONDON).date()
    for member_id, member in members.items():
        details = tuple(sorted(events[member_id], key=lambda event: event.when, reverse=True))
        tenure = tenures.get(member_id)
        totals = defaultdict(Decimal)
        for event in details:
            totals[event.category] += event.points
        total = sum(totals.values(), Decimal(0))
        if not roster_required(tenure, today):
            standing = "Left"
        elif member.archived_at is not None:
            standing = "Archived"
        elif total >= policy.strike_limit:
            standing = "Executive review"
        elif total >= policy.at_risk:
            standing = "At risk"
        else:
            standing = "Good standing"
        balances.append(StrikeBalance(member, tenure.sector if tenure else None, standing, totals["attendance"],
                                      totals["voting"], totals["adjustments"], total,
                                      sum(event.warning for event in details), details))
    return balances
