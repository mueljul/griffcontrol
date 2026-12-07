from email.errors import HeaderParseError
from email.headerregistry import Address

import sqlalchemy as sa
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import deferred, validates, attribute_keyed_dict


db = SQLAlchemy(
    metadata=sa.MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "pk": "pk_%(table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
        }
    )
)
EXECUTIVE_FUNCTION_CODES = ("e", "ec", "executive", "executive committee")
ATTENDANCE_CHOICES = (
    ("unrecorded", "Unrecorded"),
    ("present", "Present"),
    ("late", "Late 15+ minutes"),
    ("excused", "Excused"),
    ("absent", "Absent (no reason)"),
    ("duty", "VC duty"),
)
ATTENDANCE_STATUSES = tuple(status for status, _ in ATTENDANCE_CHOICES)
ATTENDED_STATUSES = ("present", "late")
EXCUSED_STATUSES = ("excused",)


def normalize_email(value):
    return (value.strip().lower() or None) if value is not None else None



def parse_email(value):
    email = normalize_email(value)
    if email and not any(character.isspace() for character in email):
        try:
            address = Address(addr_spec=email)
        except (ValueError, HeaderParseError):
            pass
        else:
            if address.username and address.domain and address.addr_spec == email:
                return email
    raise ValueError("Enter an email address.")


class Timestamped:
    date_created = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    date_modified = sa.Column(
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
        server_onupdate=sa.FetchedValue(),
    )


class Admin(Timestamped, db.Model):
    __tablename__ = "admins"
    __table_args__ = (
        sa.CheckConstraint("privilege IN ('Superadmin', 'Admin')", name="privilege"),
        sa.CheckConstraint("status IN ('active', 'revoked')", name="status"),
        sa.CheckConstraint("privilege <> 'Superadmin' OR status = 'active'", name="superadmin_active"),
    )

    admin_id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.Text, nullable=False)
    privilege = sa.Column(sa.Text, nullable=False)
    status = sa.Column(sa.Text, nullable=False, server_default=sa.text("'active'"))


class Discipline(Timestamped, db.Model):
    __tablename__ = "discipline"

    discipline_id = sa.Column(sa.Integer, primary_key=True)
    discipline_name = sa.Column(sa.Text, nullable=False)

    __table_args__ = (
        sa.Index("uq_discipline_normalized_name", sa.func.lower(sa.func.btrim(discipline_name)), unique=True),
    )


class Course(Timestamped, db.Model):
    __tablename__ = "courses"

    course_id = sa.Column(sa.Integer, primary_key=True)
    course_name = sa.Column(sa.Text, nullable=False)
    discipline_id = sa.Column(sa.ForeignKey("discipline.discipline_id"))

    __table_args__ = (
        sa.Index(
            "uq_courses_discipline_normalized_name",
            discipline_id,
            sa.func.lower(sa.func.btrim(course_name)),
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
    )


class FundFunction(Timestamped, db.Model):
    __tablename__ = "fund_function"
    fund_function_id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.Text, nullable=False)
    voting_weight = sa.Column(sa.Numeric)

    __table_args__ = (
        sa.CheckConstraint("voting_weight >= 0", name="nonnegative_weight"),
        sa.Index("uq_fund_function_normalized_name", sa.func.lower(sa.func.btrim(name)), unique=True),
    )


class Member(Timestamped, db.Model):
    __tablename__ = "members"
    member_id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.Text, nullable=False)
    first_academic_year = sa.Column(sa.Text)
    email = sa.Column(sa.Text)
    gender = sa.Column(sa.Text)
    course_id = sa.Column(sa.ForeignKey("courses.course_id"))
    course_status = sa.Column(sa.Text)
    cross_year_status = sa.Column(sa.Text)
    identity_note = sa.Column(sa.Text)
    active = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    archived_at = sa.Column(sa.DateTime(timezone=True))
    admin_role_id = sa.Column(sa.ForeignKey("admins.admin_id"), unique=True)

    course = db.relationship(Course)
    admin_role = db.relationship(Admin)
    tenures = db.relationship("MemberTenure", order_by="MemberTenure.member_year_id")

    __table_args__ = (
        sa.CheckConstraint("archived_at IS NULL OR NOT active", name="archive_inactive"),
        sa.Index(
            "uq_members_normalized_email",
            sa.func.lower(sa.func.btrim(email)),
            unique=True,
            postgresql_where=sa.func.btrim(email) != "",
        ),
    )

    @validates("email")
    def normalize_contact_email(self, _key, value):
        return normalize_email(value)


class Account(Timestamped, db.Model):
    __tablename__ = "accounts"
    __table_args__ = (
        sa.CheckConstraint("(admin_id IS NULL) <> (member_id IS NULL)", name="one_profile"),
        sa.CheckConstraint("email <> '' AND email = lower(btrim(email))", name="normalized_email"),
    )

    account_id = sa.Column(sa.Integer, primary_key=True)
    email = sa.Column(sa.Text, nullable=False, unique=True)
    password_hash = deferred(sa.Column(sa.Text, nullable=False))
    email_verified_at = sa.Column(sa.DateTime(timezone=True))
    session_version = sa.Column(sa.Integer, nullable=False, server_default=sa.text("1"))
    admin_id = sa.Column(sa.ForeignKey("admins.admin_id"), unique=True)
    member_id = sa.Column(sa.ForeignKey("members.member_id"), unique=True)

    admin = db.relationship(Admin)
    member = db.relationship(Member)

    @validates("email")
    def normalize_login_email(self, _key, value):
        return normalize_email(value)


class AccountToken(Timestamped, db.Model):
    __tablename__ = "account_tokens"
    __table_args__ = (
        sa.CheckConstraint("(account_id IS NULL) <> (member_id IS NULL)", name="one_target"),
    )

    token_id = sa.Column(sa.Integer, primary_key=True)
    token_digest = sa.Column(sa.Text, nullable=False, unique=True)
    member_id = sa.Column(sa.ForeignKey("members.member_id", ondelete="CASCADE"), index=True)
    account_id = sa.Column(sa.ForeignKey("accounts.account_id", ondelete="CASCADE"), index=True)
    email = sa.Column(sa.Text, nullable=False)
    privilege = sa.Column(sa.Text, nullable=False)
    expires_at = sa.Column(sa.DateTime(timezone=True), nullable=False)
    used_at = sa.Column(sa.DateTime(timezone=True))


class FundSettings(Timestamped, db.Model):
    __tablename__ = "fund_settings"
    __table_args__ = (
        sa.CheckConstraint("settings_id = 1", name="single_row"),
        sa.CheckConstraint("academic_year ~ '^[0-9]{4}/[0-9]{2}$'", name="academic_year_format"),
    )

    settings_id = sa.Column(sa.Integer, primary_key=True, autoincrement=False)
    academic_year = sa.Column(sa.Text, nullable=False)


class MemberTenure(Timestamped, db.Model):
    __tablename__ = "members_tenure"
    __table_args__ = (sa.UniqueConstraint("member_id", "academic_year"),)

    member_year_id = sa.Column(sa.Integer, primary_key=True)
    member_id = sa.Column(sa.ForeignKey("members.member_id"))
    academic_year = sa.Column(sa.Text, nullable=False)
    fund_status = sa.Column(sa.Text)
    university_year = sa.Column(sa.Integer)
    fund_tenure = sa.Column(sa.Integer)
    fund_function_id = sa.Column(sa.ForeignKey("fund_function.fund_function_id"))
    sector = sa.Column(sa.Text)
    covering = sa.Column(sa.Text)
    exec_function = sa.Column(sa.Text)
    left_on = sa.Column(sa.Date)
    is_senior_analyst = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    identity_status = sa.Column(sa.Text)
    note = sa.Column(sa.Text)

    fund_function = db.relationship(FundFunction)


class Meeting(Timestamped, db.Model):
    __tablename__ = "meetings"
    __table_args__ = (
        sa.CheckConstraint("academic_year ~ '^[0-9]{4}/[0-9]{2}$'", name="academic_year_format"),
        sa.CheckConstraint("meeting_type IN ('training', 'weekly', 'workshop', 'social', 'agm', 'other', 'pitch')", name="type"),
    )

    meeting_id = sa.Column(sa.Integer, primary_key=True)
    meeting_at = sa.Column(sa.DateTime(timezone=True), nullable=False, unique=True)
    academic_year = sa.Column(sa.Text, nullable=False)
    meeting_type = sa.Column(sa.Text, nullable=False)
    term_week = sa.Column(sa.Text)
    counts_for_compliance = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    attendance_reviewed = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())

    roster = db.relationship("MeetingMember")


class MeetingMember(Timestamped, db.Model):
    __tablename__ = "meeting_members"

    meeting_id = sa.Column(sa.ForeignKey("meetings.meeting_id"), primary_key=True)
    member_id = sa.Column(sa.ForeignKey("members.member_id"), primary_key=True, index=True)
    attended = sa.Column(sa.Text, nullable=False, server_default=sa.text("'unrecorded'"))
    absence_reason = sa.Column(sa.Text)
    notes = sa.Column(sa.Text)

    __table_args__ = (
        sa.CheckConstraint(
            attended.in_(ATTENDANCE_STATUSES)
            & (attended.not_in((*ATTENDED_STATUSES, "unrecorded")) | absence_reason.is_(None)),
            name="attendance_and_absence_reason",
        ),
    )


class CompliancePolicy(Timestamped, db.Model):
    __tablename__ = "compliance_policies"
    __table_args__ = (
        sa.CheckConstraint("at_risk > 0 AND strike_limit > at_risk", name="thresholds"),
    )

    academic_year = sa.Column(sa.Text, primary_key=True)
    at_risk = sa.Column(sa.Numeric(4, 1), nullable=False)
    strike_limit = sa.Column(sa.Numeric(4, 1), nullable=False)
    ladder = sa.Column(JSONB, nullable=False)


class VoteComplianceReview(Timestamped, db.Model):
    __tablename__ = "vote_compliance_reviews"

    pitch_id = sa.Column(sa.ForeignKey("pitches.pitch_id"), primary_key=True)
    member_id = sa.Column(sa.ForeignKey("members.member_id"), primary_key=True, index=True)
    inadequate = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    reviewer_id = sa.Column(sa.ForeignKey("admins.admin_id"), nullable=False)


class StrikeAdjustment(Timestamped, db.Model):
    __tablename__ = "strike_adjustments"
    __table_args__ = (sa.CheckConstraint("points <> 0 AND mod(points, 0.5) = 0", name="points"),)

    adjustment_id = sa.Column(sa.Integer, primary_key=True)
    member_id = sa.Column(sa.ForeignKey("members.member_id"), nullable=False, index=True)
    academic_year = sa.Column(sa.Text, nullable=False, index=True)
    points = sa.Column(sa.Numeric(4, 1), nullable=False)
    reason = sa.Column(sa.Text, nullable=False)
    approver_id = sa.Column(sa.ForeignKey("admins.admin_id"), nullable=False)
    reverses_id = sa.Column(sa.ForeignKey("strike_adjustments.adjustment_id"), unique=True)
    request_key = sa.Column(sa.Text, unique=True)
    approver = db.relationship(Admin)


class AuditLog(Timestamped, db.Model):
    __tablename__ = "audit_log"

    audit_id = sa.Column(sa.Integer, primary_key=True)
    table_name = sa.Column(sa.Text, nullable=False, index=True)
    record_key = sa.Column(JSONB, nullable=False)
    # These are snapshots, so deleting the subject or administrator does not erase the history.
    member_id = sa.Column(sa.Integer, index=True)
    admin_id = sa.Column(sa.Integer)
    admin_name = sa.Column(sa.Text)
    actor_account_id = sa.Column(sa.Integer)
    actor_name = sa.Column(sa.Text)
    database_role = sa.Column(sa.Text)
    source = sa.Column(sa.Text, nullable=False, server_default=sa.text("'database'"))
    action = sa.Column(sa.Text, nullable=False)
    changes = sa.Column(JSONB, nullable=False)


class Asset(Timestamped, db.Model):
    __tablename__ = "assets"

    asset_id = sa.Column(sa.Integer, primary_key=True)
    original_value = sa.Column(sa.Text)
    name = sa.Column(sa.Text)
    country = sa.Column(sa.Text)
    currency = sa.Column(sa.Text)
    asset_type = sa.Column(sa.Text)
    corrected_google_ticker = sa.Column(sa.Text, unique=True)
    status = sa.Column(sa.Text)
    lseg_ticker = sa.Column(sa.Text, unique=True)
    lseg_exchange = sa.Column(sa.Text)

    __table_args__ = (
        sa.UniqueConstraint("lseg_exchange", "lseg_ticker"),
        sa.UniqueConstraint(
            "original_value", "name", "country", "currency", "asset_type",
            "corrected_google_ticker", "lseg_ticker", "lseg_exchange",
            name="uq_assets_identity_fields",
            postgresql_nulls_not_distinct=True,
        ),
    )

    @property
    def preferred_ticker(self):
        return self.lseg_ticker or self.corrected_google_ticker

    @property
    def display_name(self):
        return self.name or self.original_value or self.preferred_ticker or f"Asset {self.asset_id}"


class Pitch(Timestamped, db.Model):
    __tablename__ = "pitches"

    pitch_id = sa.Column(sa.Integer, primary_key=True)
    asset_id = sa.Column(sa.ForeignKey("assets.asset_id"), nullable=False)
    meeting_id = sa.Column(sa.ForeignKey("meetings.meeting_id"), index=True)
    recorded_date = sa.Column(sa.Date)
    begin_voting = sa.Column(sa.DateTime(timezone=True))
    end_voting = sa.Column(sa.DateTime(timezone=True))
    pitch_status = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    counts_for_compliance = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    eligible_member_ids = sa.Column(sa.ARRAY(sa.Integer))
    voting_weights = sa.Column(JSONB)
    pitching_member_ids = sa.Column(sa.ARRAY(sa.Integer))
    effective_year = sa.Column(sa.Text)
    side = sa.Column(sa.Text)
    source_file = sa.Column(sa.Text)
    source_sheet = sa.Column(sa.Text)
    source_column = sa.Column(sa.Text)
    header_cell = sa.Column(sa.Text)
    issue = sa.Column(sa.Text)

    asset = db.relationship(Asset)
    meeting = db.relationship(Meeting)

    __table_args__ = (
        sa.CheckConstraint("cardinality(pitching_member_ids) > 0", name="pitching_members_present"),
        sa.UniqueConstraint("source_file", "source_sheet", "header_cell"),
        sa.UniqueConstraint(
            "asset_id", "recorded_date", "effective_year", "side", "source_file",
            "source_sheet", "source_column", "header_cell",
            name="uq_pitches_event_and_source",
            postgresql_nulls_not_distinct=True,
        ),
    )


class SourceRow(Timestamped, db.Model):
    __tablename__ = "source_rows"
    __table_args__ = (sa.UniqueConstraint("source_file", "source_sheet", "excel_row"),)

    source_row_id = sa.Column(sa.Integer, primary_key=True)
    member_id = sa.Column(sa.ForeignKey("members.member_id"))
    match_status = sa.Column(sa.Text)
    file_year = sa.Column(sa.Text)
    effective_year = sa.Column(sa.Text)
    side = sa.Column(sa.Text)
    source_file = sa.Column(sa.Text, nullable=False)
    source_sheet = sa.Column(sa.Text, nullable=False)
    excel_row = sa.Column(sa.Integer, nullable=False)
    paired_source_row_id = sa.Column(sa.ForeignKey("source_rows.source_row_id"))
    match_method = sa.Column(sa.Text)
    note = sa.Column(sa.Text)
    member_year_id = sa.Column(sa.ForeignKey("members_tenure.member_year_id"))
    source_kind = sa.Column(sa.Text)


class VotingRecord(Timestamped, db.Model):
    __tablename__ = "voting_records"
    __table_args__ = (
        sa.UniqueConstraint("student_id", "pitch_id"),
        sa.UniqueConstraint("source_row_id", "source_cell"),
        sa.CheckConstraint(
            "student_id IS NOT NULL OR (source_row_id IS NOT NULL AND source_cell IS NOT NULL)",
            name="member_or_source",
        ),
    )

    record_id = sa.Column(sa.Integer, primary_key=True)
    source_row_id = sa.Column(sa.ForeignKey("source_rows.source_row_id"))
    student_id = sa.Column(sa.ForeignKey("members.member_id"))
    member_year_id = sa.Column(sa.ForeignKey("members_tenure.member_year_id"))
    pitch_id = sa.Column(sa.ForeignKey("pitches.pitch_id"), nullable=False)
    match_status = sa.Column(sa.Text)
    file_year = sa.Column(sa.Text)
    effective_year = sa.Column(sa.Text)
    side = sa.Column(sa.Text)
    vote = sa.Column(sa.Text)
    reason = sa.Column(sa.Text)
    feedback = sa.Column(sa.Text)
    vote_recorded = sa.Column(sa.DateTime(timezone=False))
    submitted_at = sa.Column(sa.DateTime(timezone=True))
    vote_description = sa.Column(sa.Text)
    vote_state = sa.Column(sa.Text)
    source_kind = sa.Column(sa.Text)
    duplicate_of_record_id = sa.Column(sa.ForeignKey("voting_records.record_id"))
    source_file = sa.Column(sa.Text)
    source_sheet = sa.Column(sa.Text)
    excel_row = sa.Column(sa.Integer)
    source_cell = sa.Column(sa.Text)

    primary_driver_code = sa.Column(sa.Text)
    sentiment_ratings = db.relationship(
        "VoteSentiment",
        collection_class=attribute_keyed_dict("item_code"),
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    pitch = db.relationship(Pitch)


class VoteSentiment(Timestamped, db.Model):
    __tablename__ = "vote_sentiments"
    __table_args__ = (
        sa.CheckConstraint("score BETWEEN -2 AND 2", name="score_range"),
    )

    record_id = sa.Column(
        sa.ForeignKey("voting_records.record_id", ondelete="CASCADE"),
        primary_key=True,
    )
    item_code = sa.Column(sa.Text, primary_key=True)
    score = sa.Column(sa.Numeric(4, 2))