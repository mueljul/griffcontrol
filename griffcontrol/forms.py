"""Forms for signing in and administering the fund."""

import click
import sqlalchemy as sa
from flask_wtf import FlaskForm
from sqlalchemy.dialects.postgresql import insert
from wtforms import (
    BooleanField, DateField, DateTimeLocalField, Form, HiddenField, PasswordField, RadioField, SelectField,
    SelectMultipleField, StringField, TextAreaField,
)
from decimal import Decimal, InvalidOperation
from wtforms.fields import EmailField
from wtforms.validators import AnyOf, DataRequired, EqualTo, InputRequired, Length, Optional, ValidationError

from .asset_choices import COUNTRIES, CURRENCIES
from .sentiment import CATEGORY_LABELS, DRIVER_LABELS
from models import ATTENDANCE_CHOICES, ATTENDED_STATUSES, EXECUTIVE_FUNCTION_CODES, FundFunction, Member, db, parse_email
from setup.activity import LONDON
from setup.setup_db import validate_password as password_policy


SEX_CHOICES = [
    ("", "Select sex"),
    ("M", "M"),
    ("F", "F")
]
COURSE_STATUS_CHOICES = [
    ("", "Select course status"),
    ("Assigned", "Assigned"),
    ("Provisional", "Provisional")
]
TENURE_CHOICES = [(0, "Select fund tenure")] + [(year, str(year)) for year in range(1, 7)]
FUND_FUNCTION_CHOICES = [
    ("", "Select a fund function"),
    ("e", "Executive"),
    ("s", "Sector Head"),
    ("a", "Analyst"),
    ("senior_analyst", "Senior Analyst"),
]
MEETING_TYPE_CHOICES = [
    ("training", "Training"),
    ("weekly", "Weekly meeting"),
    ("workshop", "Workshop"),
    ("social", "Social"),
    ("agm", "AGM"),
    ("other", "Other")
]
MEETING_TYPE_LABELS = {**dict(MEETING_TYPE_CHOICES), "pitch": "Pitch meeting"}
PITCH_DIRECTION_CHOICES = [
    ("Buy", "Buy"),
    ("Sell", "Sell")
]
PITCH_STATUS_CHOICES = [
    ("active", "Active"),
    ("closed", "Closed")
]
ASSET_CONFIRMATION_MESSAGE = "Add the asset first, then confirm it is correct."

CORE_ITEMS = ("overall", *CATEGORY_LABELS)


def london_instant(field, existing=None):
    if existing and field.data == existing.astimezone(LONDON).replace(tzinfo=None, second=0, microsecond=0):
        return existing
    instant = field.data.replace(tzinfo=LONDON)
    if instant.utcoffset() != instant.replace(fold=1).utcoffset():
        field.errors.append("Choose a time outside the London clock change.")
    return instant


def clean_text(value):
    return value.strip() if isinstance(value, str) else value


def initial_choice(value, choices):
    if not value:
        return ""
    return next((key for key, _ in choices if str(key).casefold() == str(value).strip().casefold()), "")


def fund_function_option(tenure):
    if tenure is None or tenure.fund_function is None:
        return ""
    code = tenure.fund_function.name.strip().lower()
    if code in EXECUTIVE_FUNCTION_CODES:
        return "e"
    return "senior_analyst" if code == "a" and tenure.is_senior_analyst else initial_choice(code, FUND_FUNCTION_CHOICES)


def set_fund_function(tenure, selection):
    code = "a" if selection == "senior_analyst" else selection
    normalized_name = sa.func.lower(sa.func.btrim(FundFunction.name))
    lookup = sa.select(FundFunction.fund_function_id).where(normalized_name == code)
    function_id = db.session.scalar(lookup)
    if function_id is None:
        function_id = db.session.scalar(
            insert(FundFunction).values(name=code)
            .on_conflict_do_nothing(index_elements=[normalized_name])
            .returning(FundFunction.fund_function_id)
        ) or db.session.scalar(lookup)
    tenure.fund_function_id = function_id
    tenure.is_senior_analyst = selection == "senior_analyst"


class PasswordResetRequestForm(FlaskForm):
    email = EmailField("Email", validators=[DataRequired(), Length(max=254)], filters=[clean_text])


class LoginForm(PasswordResetRequestForm):
    password = PasswordField("Password", validators=[InputRequired(), Length(max=1024)])


class NewPasswordForm(FlaskForm):
    password = PasswordField("New password", validators=[InputRequired(), Length(max=1024)])
    confirm_password = PasswordField("Confirm password", validators=[InputRequired(), EqualTo("password")])

    def validate_password(self, field):
        try:
            password_policy(field.data)
        except click.BadParameter as error:
            raise ValidationError(error.message) from error


class SetPasswordForm(NewPasswordForm):
    token = HiddenField(validators=[InputRequired(), Length(min=43, max=43)])


class ChangePasswordForm(NewPasswordForm):
    current_password = PasswordField("Current password", validators=[InputRequired(), Length(max=1024)])


def read_sentiment(form_data):
    drivers = set(form_data.getlist("driver"))
    insufficient = set(form_data.getlist("sentiment_insufficient"))

    if drivers - DRIVER_LABELS.keys():
        raise ValueError("Select drivers from the list.")

    items = (*CORE_ITEMS, *sorted(drivers))
    if insufficient.difference(CORE_ITEMS):
        raise ValueError("Choose a rating for each selected driver.")

    driver_categories = {code.split(".", 1)[0] for code in drivers}
    ratings = {}
    for code in items:
        values = form_data.getlist(f"sentiment.{code}")

        if code in insufficient:
            if any(values):
                raise ValueError("Choose either a score or Insufficient information.")
            ratings[code] = None
            continue

        if len(values) != 1 or not values[0]:
            if code in DRIVER_LABELS:
                raise ValueError(f"Choose a rating for {DRIVER_LABELS[code]}.")
            raise ValueError("Choose a rating or Insufficient information for each category and the overall gauge.")

        try:
            score = Decimal(values[0])
        except InvalidOperation as error:
            raise ValueError("Enter a score from −2 to +2.") from error

        if not score.is_finite() or not -2 <= score <= 2 or score.as_tuple().exponent < -2:
            raise ValueError("Enter a score from −2 to +2, with up to two decimal places.")

        if code in CATEGORY_LABELS and code not in driver_categories:
            raise ValueError(f"Select at least one driver for {CATEGORY_LABELS[code]}.")

        ratings[code] = score

    return ratings

class BallotForm(FlaskForm):
    vote = RadioField("Your vote", validators=[InputRequired(message="Choose your vote.")])
    reason = TextAreaField(
        "Reason", validators=[DataRequired(message="Enter a reason."), Length(max=4000)], filters=[clean_text],
    )
    feedback = TextAreaField("Feedback (optional)", validators=[Optional(), Length(max=4000)], filters=[clean_text])


class ProfileForm(FlaskForm):
    name = StringField("Full name", validators=[DataRequired(), Length(max=200)], filters=[clean_text])
    email = EmailField("Email", validators=[DataRequired(), Length(max=254)], filters=[clean_text])
    course_id = SelectField("Course", coerce=lambda value: int(value or 0), default=0, validators=[DataRequired()])
    first_academic_year = SelectField("First academic year at uni", validators=[DataRequired()])
    gender = SelectField("Sex", choices=SEX_CHOICES, validators=[DataRequired()])
    course_status = SelectField("Course status", choices=COURSE_STATUS_CHOICES, validators=[DataRequired()])
    identity_note = TextAreaField("Notes", validators=[Optional(), Length(max=4000)], filters=[clean_text])

    def validate_email(self, field):
        try:
            field.data = parse_email(field.data)
        except ValueError as error:
            raise ValidationError(str(error)) from error

    def save_profile(self, member: Member):
        for key in ("name", "email", "course_id", "first_academic_year", "gender", "course_status",
                    "identity_note"):
            setattr(member, key, self[key].data or None)


class PrivilegeProfileForm(ProfileForm):
    privilege = SelectField("Privilege", choices=[("Member", "Member"), ("Admin", "Admin")], validators=[DataRequired()])


class FundTenureFields:
    fund_function = SelectField("Fund function", choices=FUND_FUNCTION_CHOICES, validators=[DataRequired()])
    fund_tenure = SelectField("Fund tenure", choices=TENURE_CHOICES, coerce=int, validators=[DataRequired()])
    sector = StringField("Sector", validators=[Optional(), Length(max=150)], filters=[clean_text])
    covering = StringField("Covering", validators=[Optional(), Length(max=300)], filters=[clean_text])
    exec_function = StringField("Exec Function", validators=[Optional(), Length(max=150)], filters=[clean_text])

    def save_fund_details(self, tenure):
        set_fund_function(tenure, self.fund_function.data)
        tenure.fund_tenure = self.fund_tenure.data
        for key in ("sector", "covering"):
            if self[key].raw_data:
                setattr(tenure, key, self[key].data or None)
        if self.fund_function.data == "e" and self.exec_function.raw_data:
            tenure.exec_function = self.exec_function.data or None


class NewMemberForm(FundTenureFields, ProfileForm):
    enrolment_year = SelectField("Enrolment", validators=[DataRequired()])
    enrolment_note = TextAreaField("Notes", validators=[Optional(), Length(max=4000)], filters=[clean_text])

    def validate_enrolment_year(self, field):
        if not self.first_academic_year.errors and field.data < self.first_academic_year.data:
            raise ValidationError("Enrolment cannot be earlier than the first academic year at uni.")


class TenureForm(FundTenureFields, FlaskForm):
    identity_status = SelectField(
        "Tenure status",
        choices=[("", "Select tenure status"), ("Confirmed", "Confirmed"), ("Provisional", "Provisional")],
        validators=[DataRequired()],
    )
    note = TextAreaField("Notes", validators=[Optional(), Length(max=4000)], filters=[clean_text])
    left_on = DateField("Left on", validators=[Optional()])

    def save_tenure(self, tenure):
        self.save_fund_details(tenure)
        tenure.identity_status = self.identity_status.data
        tenure.note = self.note.data or None
        tenure.left_on = self.left_on.data


class EnrolmentForm(TenureForm):
    academic_year = SelectField("Enrolment year", validators=[DataRequired()])


class ConfirmMemberForm(FlaskForm):
    action = HiddenField(validators=[AnyOf(("archive", "delete"))])
    confirmed = BooleanField("I confirm this action", validators=[DataRequired()])


def asset_select(label, choices):
    placeholder = ("", f"Select {label.lower()}", {"disabled": True, "hidden": True})
    return SelectField(label, choices=[placeholder, *choices], default="", validators=[DataRequired()])


class AssetForm(FlaskForm):
    asset_fields = (
        "name", "asset_type", "country", "currency", "lseg_ticker", "lseg_exchange",
        "corrected_google_ticker", "status",
    )
    ticker_confirmation = "Have you double checked that the ticker is correct?"

    name = StringField("Asset name", filters=[clean_text], validators=[DataRequired()])
    asset_type = asset_select(
        "Asset type", ((kind, kind) for kind in ("Equity", "Fixed Income", "FX", "Commodities", "Crypto")),
    )
    country = asset_select("Country", COUNTRIES)
    currency = asset_select("Currency", ((code, code) for code in CURRENCIES))
    lseg_ticker = StringField("LSEG ticker", filters=[clean_text], validators=[DataRequired()])
    lseg_exchange = StringField("LSEG exchange", filters=[clean_text], validators=[DataRequired()])
    corrected_google_ticker = StringField("Google ticker", filters=[clean_text], validators=[DataRequired()])
    status = asset_select("Status", ((status, status) for status in ("Active", "Delisted")))
    lseg_ticker_confirmed = BooleanField(
        ticker_confirmation, validators=[DataRequired(message="Confirm that the LSEG ticker is correct.")],
    )
    google_ticker_confirmed = BooleanField(
        ticker_confirmation, validators=[DataRequired(message="Confirm that the Google ticker is correct.")],
    )

    def select_existing_values(self):
        unmatched = {}
        for name in ("asset_type", "country", "currency", "status"):
            field = self[name]
            previous = (field.data or "").strip()
            value = previous.casefold()
            if name == "country" and value == "uk":
                value = "gb"
            field.data = next((code for code, label, *_ in field.choices
                               if value in (code.casefold(), label.casefold())), "")
            if previous and not field.data:
                unmatched[name] = previous
        return unmatched

    def save_asset(self, asset):
        for name in self.asset_fields:
            value = self[name].data
            if value != clean_text(getattr(asset, name)):
                setattr(asset, name, value)


class PitchForm(FlaskForm):
    counts_for_compliance = BooleanField("Counts towards voting compliance", default=True)
    pitching_member_ids = SelectMultipleField(
        "Pitching members", coerce=int, validators=[DataRequired(message="Add at least one pitching member.")],
    )
    side = SelectField("Direction", choices=PITCH_DIRECTION_CHOICES, default="Buy", validators=[InputRequired()])
    begin_voting = DateTimeLocalField("Begin Voting", format="%Y-%m-%dT%H:%M", validators=[InputRequired()])
    end_voting = DateTimeLocalField("End Voting", format="%Y-%m-%dT%H:%M", validators=[InputRequired()])


class PitchEditForm(PitchForm):
    pitch_status = SelectField("Status", choices=PITCH_STATUS_CHOICES, validators=[InputRequired()])


class PitchYearEditForm(PitchEditForm):
    effective_year = SelectField("Academic year", validators=[InputRequired()])

class NewPitchForm(PitchForm):
    asset_id = SelectField("Asset", coerce=lambda value: int(value or 0), default=0, validators=[DataRequired()])
    asset_confirmed = BooleanField(
        "Asset correct?", default=False, validators=[DataRequired(message=ASSET_CONFIRMATION_MESSAGE)],
        render_kw={"data-asset-confirmation": ASSET_CONFIRMATION_MESSAGE},
    )
    recorded_date = DateField("Pitch date", validators=[InputRequired()])
    effective_year = SelectField("Academic year", validators=[InputRequired()])
    eligible_member_ids = SelectMultipleField(
        "Eligible members", coerce=int, validators=[DataRequired(message="Include at least one eligible member.")],
    )


class MeetingRegisterForm(FlaskForm):
    term_week = StringField("Term / Week", validators=[Optional(), Length(max=50)], filters=[clean_text])
    counts_for_compliance = BooleanField("Counts towards attendance and strikes", default=True)


class EditMeetingRegisterForm(MeetingRegisterForm):
    attendance_reviewed = BooleanField("Confirm this register for reporting")


class NewMeetingForm(MeetingRegisterForm):
    meeting_at = DateTimeLocalField("Meeting date and time", format="%Y-%m-%dT%H:%M", validators=[InputRequired()])
    academic_year = SelectField("Academic year", validators=[InputRequired()])
    meeting_type = SelectField("Type", choices=MEETING_TYPE_CHOICES, default="weekly", validators=[InputRequired()])
    eligible_member_ids = SelectMultipleField(
        "Eligible members", coerce=int, validators=[DataRequired(message="Include at least one eligible member.")],
    )


class MeetingAttendanceForm(Form):
    attended = SelectField(
        "Attendance status",
        choices=[("", "Select attendance status"), *ATTENDANCE_CHOICES],
        validators=[DataRequired()],
        render_kw={"data-attended-statuses": " ".join((*ATTENDED_STATUSES, "unrecorded"))},
    )

    absence_reason = TextAreaField("Reason for absence", filters=[clean_text], validators=[Optional(), Length(max=4000)])
    notes = TextAreaField("Notes", filters=[clean_text], validators=[Optional(), Length(max=4000)])

    def save_attendance(self, member):
        member.attended = self.attended.data
        member.absence_reason = None if member.attended in (*ATTENDED_STATUSES, "unrecorded") else self.absence_reason.data or None
        member.notes = self.notes.data or None
