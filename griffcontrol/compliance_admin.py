"""Control Center strike rules, adjustments, and vote reviews."""

from collections import Counter, defaultdict
from decimal import Decimal
from secrets import token_hex

import sqlalchemy as sa
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from flask_wtf import FlaskForm
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import joinedload
from wtforms import BooleanField, DecimalField, FieldList, Form, FormField, HiddenField, SelectField, TextAreaField
from wtforms.validators import DataRequired, InputRequired, Length, Regexp, ValidationError

from .auth import chosen_year
from .compliance import (
    OFFENCES, VOTE_COMPLIANCE_LABELS, compliance_members, compliance_policy, strike_balances, vote_compliance,
)
from .forms import clean_text
from .reporting import annual_tenures, build_attendance_report, ratio
from models import CompliancePolicy, Member, Pitch, StrikeAdjustment, VoteComplianceReview, db
from setup.activity import LONDON


compliance_admin = Blueprint("compliance", __name__, url_prefix="/compliance")


def half_point(form, field):
    value = field.data
    if value is None or not value.is_finite() or abs(value) > 100 or value % Decimal("0.5"):
        raise ValidationError("Enter a number in half-strike increments, up to 100 in magnitude.")


def nonnegative(form, field):
    if field.data < 0:
        raise ValidationError("Enter zero or a positive strike amount.")


class LadderForm(Form):
    first = DecimalField("First", places=1, validators=[InputRequired(), half_point, nonnegative])
    second = DecimalField("Second", places=1, validators=[InputRequired(), half_point, nonnegative])
    additional = DecimalField("Third and later", places=1, validators=[InputRequired(), half_point, nonnegative])


class PolicyForm(FlaskForm):
    at_risk = DecimalField("At-risk threshold", places=1, validators=[InputRequired(), half_point])
    strike_limit = DecimalField("Executive review threshold", places=1, validators=[InputRequired(), half_point])
    ladders = FieldList(FormField(LadderForm), min_entries=len(OFFENCES), max_entries=len(OFFENCES))

    def validate_at_risk(self, field):
        if field.data <= 0:
            raise ValidationError("The at-risk threshold must be above zero.")

    def validate_strike_limit(self, field):
        if not self.at_risk.errors and field.data <= self.at_risk.data:
            raise ValidationError("The executive review threshold must exceed the at-risk threshold.")


class ReasonForm(FlaskForm):
    reason = TextAreaField("Reason", validators=[DataRequired(), Length(max=1000)], filters=[clean_text])


class AdjustmentForm(ReasonForm):
    request_key = HiddenField(default=lambda: token_hex(16), validators=[DataRequired(), Regexp(r"^[0-9a-f]{32}$")])
    member_id = SelectField("Member", coerce=int, validators=[DataRequired()])
    points = DecimalField("Strike adjustment (+/−)", places=1, validators=[InputRequired(), half_point])

    def validate_points(self, field):
        if not field.data:
            raise ValidationError("Enter a nonzero adjustment.")


class VoteReviewForm(FlaskForm):
    inadequate = BooleanField("Inadequate voting response")


def overview_context(year):
    policy = compliance_policy(year)
    members = compliance_members(year)
    votes = vote_compliance(year, g.london_now, annual_tenures(members, year))
    balances = strike_balances(year, g.london_now, members, policy, votes)
    attendance = build_attendance_report(year, g.london_now)
    vote_status = Counter(vote.status for vote in votes)
    active = [row for row in balances if row.standing in {"Good standing", "At risk", "Executive review"}]
    sectors = defaultdict(Counter)
    for row in active:
        sector = sectors[row.sector or "Unassigned"]
        sector["members"] += 1
        sector["strikes"] += row.total
        sector["flagged"] += row.standing in {"At risk", "Executive review"}
    responded = vote_status["received"] + vote_status["inadequate"]
    return {
        "active": len(active),
        "meeting_count": sum(result.totals is not None for result in attendance.meetings),
        "attendance_rate": attendance.totals.rate,
        "response_rate": ratio(responded, responded + vote_status["missing"]),
        "at_risk": sum(row.standing == "At risk" for row in active),
        "at_limit": sum(row.standing == "Executive review" for row in active),
        "watchlist": sorted((row for row in active if row.total > 0 or row.warnings),
                            key=lambda row: (-row.total, -row.warnings, row.member.name.casefold()))[:10],
        "sectors": sectors,
    }


@compliance_admin.get("")
def overview():
    year = chosen_year(request.args.get("year"))
    return render_template("strikes.html", year=year, **overview_context(year))


@compliance_admin.route("/rules", methods=["GET", "POST"])
def rules():
    year = chosen_year(request.args.get("year"))
    policy = compliance_policy(year)
    form = PolicyForm(data={
        "at_risk": policy.at_risk, "strike_limit": policy.strike_limit,
        "ladders": [dict(zip(("first", "second", "additional"), map(Decimal, policy.ladder[key]))) for key in OFFENCES],
    })
    if form.validate_on_submit():
        values = {
            "at_risk": form.at_risk.data, "strike_limit": form.strike_limit.data,
            "ladder": {key: [str(entry.first.data), str(entry.second.data), str(entry.additional.data)]
                       for key, entry in zip(OFFENCES, form.ladders)},
        }
        db.session.execute(insert(CompliancePolicy).values(academic_year=year, **values)
                           .on_conflict_do_update(index_elements=[CompliancePolicy.academic_year], set_=values))
        db.session.commit()
        flash("Rules saved. Balances for this year now use these rules.", "success")
        return redirect(url_for("control.compliance.rules", year=year))
    return render_template("compliance_rules.html", year=year, form=form, offences=OFFENCES.values()), 422 if form.errors else 200


def member_choices(form, year):
    form.member_id.choices = [(0, "Select a member")] + [
        (member_id, member.name) for member_id, member in compliance_members(year).items()
    ]


@compliance_admin.route("/adjustments", methods=["GET", "POST"])
def adjustments():
    year = chosen_year(request.args.get("year"))
    form = AdjustmentForm()
    member_choices(form, year)
    if form.validate_on_submit():
        db.session.execute(insert(StrikeAdjustment).values(
            member_id=form.member_id.data, academic_year=year, points=form.points.data,
            reason=form.reason.data, approver_id=g.admin.admin_id, request_key=form.request_key.data,
        ).on_conflict_do_nothing(index_elements=[StrikeAdjustment.request_key]))
        db.session.commit()
        flash("Adjustment recorded.", "success")
        return redirect(url_for("control.compliance.adjustments", year=year))
    entries = db.session.execute(sa.select(StrikeAdjustment, Member.name).options(joinedload(StrikeAdjustment.approver))
                                 .join(Member, Member.member_id == StrikeAdjustment.member_id)
                                 .where(StrikeAdjustment.academic_year == year)
                                 .order_by(StrikeAdjustment.adjustment_id.desc())).all()
    reversed_ids = {entry.reverses_id for entry, _ in entries}
    return render_template("strike_adjustments.html", year=year, form=form, entries=entries, reversed_ids=reversed_ids,
                           reversal=ReasonForm(), london=LONDON), 422 if form.errors else 200


@compliance_admin.post("/adjustments/<int:adjustment_id>/reverse")
def reverse_adjustment(adjustment_id):
    original = db.session.get(StrikeAdjustment, adjustment_id, with_for_update=True)
    if original is None:
        abort(404)
    form = ReasonForm()
    if not form.validate_on_submit():
        flash("Enter a reason for the reversal.", "error")
    elif original.reverses_id is not None or db.session.scalar(sa.select(StrikeAdjustment.adjustment_id)
                                                              .where(StrikeAdjustment.reverses_id == adjustment_id)):
        flash("That adjustment cannot be reversed again.", "error")
    else:
        db.session.add(StrikeAdjustment(member_id=original.member_id, academic_year=original.academic_year,
                                       points=-original.points, reason=form.reason.data, approver_id=g.admin.admin_id,
                                       reverses_id=adjustment_id))
        db.session.commit()
        flash("Reversal recorded.", "success")
    return redirect(url_for("control.compliance.adjustments", year=original.academic_year))


@compliance_admin.route("/votes/<int:pitch_id>/<int:member_id>", methods=["GET", "POST"])
def review_vote(pitch_id, member_id):
    pitch = db.session.get(Pitch, pitch_id, with_for_update=request.method == "POST")
    member = db.session.get(Member, member_id)
    if pitch is None or member is None or not pitch.effective_year:
        abort(404)
    year = chosen_year(pitch.effective_year)
    rows = vote_compliance(year, g.london_now, annual_tenures([member_id], year), pitch_id)
    if not rows or rows[0].status == "missing":
        abort(404)
    review = db.session.get(VoteComplianceReview, (pitch_id, member_id))
    form = VoteReviewForm(obj=review if request.method == "GET" else None)
    if form.validate_on_submit():
        if review is None and form.inadequate.data:
            review = VoteComplianceReview(pitch_id=pitch_id, member_id=member_id)
            db.session.add(review)
        if review is not None:
            review.inadequate = form.inadequate.data
            review.reviewer_id = g.admin.admin_id
        db.session.commit()
        flash("Voting compliance review saved.", "success")
        return redirect(url_for("control.reporting", year=year, report="pitch_results", pitch=pitch_id,
                                _anchor=f"pitch-ballot-{member_id}"))
    return render_template("vote_review.html", form=form, pitch=pitch, member=member, year=year,
                           deadline=pitch.end_voting.astimezone(LONDON),
                           status=VOTE_COMPLIANCE_LABELS[rows[0].status]), 422 if form.errors else 200
