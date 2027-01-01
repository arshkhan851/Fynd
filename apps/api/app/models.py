from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.auth.models import User
from app.database import Base


def _initial_publication_state(context):
    """Keep existing ORM inserts specifying only is_published compatible."""
    published = context.get_current_parameters().get("is_published") is True
    return "published" if published else "unpublished"


class Competition(Base):
    __tablename__ = "competitions"
    __table_args__ = (
        CheckConstraint("revision >= 0", name="ck_competitions_revision"),
        CheckConstraint(
            "publication_state IN ('unpublished', 'published', 'cancelled', 'removed')",
            name="ck_competitions_publication_state",
        ),
        CheckConstraint(
            "is_published = (publication_state IN ('published', 'cancelled'))",
            name="ck_competitions_publication_compatibility",
        ),
        CheckConstraint(
            "format IS NULL OR format IN ('online', 'offline', 'hybrid')",
            name="ck_competitions_format",
        ),
        CheckConstraint(
            "NOT (registration_opens_at IS NOT NULL AND registration_opens_on IS NOT NULL)",
            name="ck_competitions_registration_opens_precision",
        ),
        CheckConstraint(
            "NOT (registration_deadline_at IS NOT NULL AND registration_deadline_on IS NOT NULL)",
            name="ck_competitions_registration_deadline_precision",
        ),
        CheckConstraint(
            "NOT (event_starts_at IS NOT NULL AND event_starts_on IS NOT NULL)",
            name="ck_competitions_event_starts_precision",
        ),
        CheckConstraint(
            "NOT (event_ends_at IS NOT NULL AND event_ends_on IS NOT NULL)",
            name="ck_competitions_event_ends_precision",
        ),
        CheckConstraint(
            "duplicate_of_id IS NULL OR duplicate_of_id <> id",
            name="ck_competitions_no_self_redirect",
        ),
        CheckConstraint(
            "event_starts_at IS NULL OR event_ends_at IS NULL "
            "OR event_ends_at >= event_starts_at",
            name="ck_competitions_event_timestamp_order",
        ),
        CheckConstraint(
            "event_starts_on IS NULL OR event_ends_on IS NULL "
            "OR event_ends_on >= event_starts_on",
            name="ck_competitions_event_date_order",
        ),
        CheckConstraint(
            "assessment_revision >= 0",
            name="ck_competitions_assessment_revision",
        ),
        Index("ix_competitions_event_starts_at", "event_starts_at"),
        Index("ix_competitions_event_starts_on", "event_starts_on"),
        Index("ix_competitions_event_ends_at", "event_ends_at"),
        Index("ix_competitions_event_ends_on", "event_ends_on"),
        Index("ix_competitions_registration_deadline_at", "registration_deadline_at"),
        Index("ix_competitions_registration_deadline_on", "registration_deadline_on"),
        Index(
            "ix_competitions_lower_title",
            func.lower(text("title")),
            postgresql_where=text("title IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    publication_state: Mapped[str] = mapped_column(
        String(16), nullable=False, default=_initial_publication_state,
        server_default="unpublished"
    )
    revision: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    assessment_revision: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    duplicate_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("competitions.id", ondelete="RESTRICT")
    )
    change_requests: Mapped[list[CompetitionChangeRequest]] = relationship(
        back_populates="competition", passive_deletes=True
    )
    title: Mapped[str | None] = mapped_column(Text)
    is_published: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    description: Mapped[str | None] = mapped_column(Text)
    eligibility_summary: Mapped[str | None] = mapped_column(Text)
    format: Mapped[str | None] = mapped_column(String(16))
    official_url: Mapped[str | None] = mapped_column(Text)
    registration_url: Mapped[str | None] = mapped_column(Text)

    registration_opens_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registration_opens_on: Mapped[date | None] = mapped_column(Date)
    registration_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registration_deadline_on: Mapped[date | None] = mapped_column(Date)
    event_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    event_starts_on: Mapped[date | None] = mapped_column(Date)
    event_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    event_ends_on: Mapped[date | None] = mapped_column(Date)
    event_timezone: Mapped[str | None] = mapped_column(String(64))

    discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    organizer_links: Mapped[list[CompetitionOrganizer]] = relationship(
        back_populates="competition", cascade="all, delete-orphan"
    )
    category_links: Mapped[list[CompetitionCategory]] = relationship(
        back_populates="competition", cascade="all, delete-orphan"
    )
    topic_links: Mapped[list[CompetitionTopic]] = relationship(
        back_populates="competition", cascade="all, delete-orphan"
    )
    prizes: Mapped[list[CompetitionPrize]] = relationship(
        back_populates="competition", cascade="all, delete-orphan"
    )
    sources: Mapped[list[CompetitionSource]] = relationship(
        back_populates="competition", cascade="all, delete-orphan"
    )
    organizer_submissions: Mapped[list[OrganizerSubmission]] = relationship(
        back_populates="approved_competition",
        foreign_keys="OrganizerSubmission.approved_competition_id",
    )
    saved_by_users: Mapped[list[SavedCompetition]] = relationship(
        back_populates="competition",
        cascade="all, delete-orphan",
        foreign_keys="SavedCompetition.competition_id",
    )


class SavedCompetition(Base):
    __tablename__ = "saved_competitions"
    __table_args__ = (
        Index("ix_saved_competitions_user_created_at", "user_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    competition_id: Mapped[int] = mapped_column(
        ForeignKey("competitions.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    user: Mapped[User] = relationship(
        back_populates="saved_competitions", foreign_keys=[user_id]
    )
    competition: Mapped[Competition] = relationship(
        back_populates="saved_by_users", foreign_keys=[competition_id]
    )


class Organizer(Base):
    __tablename__ = "organizers"
    __table_args__ = (
        Index("ix_organizers_lower_name", func.lower(text("name"))),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    website_url: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    competition_links: Mapped[list[CompetitionOrganizer]] = relationship(
        back_populates="organizer"
    )
    verified_profile: Mapped[OrganizerProfile | None] = relationship(
        back_populates="canonical_organizer", uselist=False
    )


class OrganizerProfile(Base):
    """Private organizer identity and verification state, separate from Organizer."""

    __tablename__ = "organizer_profiles"
    __table_args__ = (
        CheckConstraint(
            "verification_status IN ('unverified', 'pending', 'verified', 'rejected')",
            name="ck_organizer_profiles_verification_status",
        ),
        CheckConstraint(
            "(verification_status = 'verified' AND canonical_organizer_id IS NOT NULL "
            "AND verified_at IS NOT NULL) OR "
            "(verification_status <> 'verified' AND verified_at IS NULL)",
            name="ck_organizer_profiles_verified_link",
        ),
        Index("ix_organizer_profiles_verification_status", "verification_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    claimed_name: Mapped[str] = mapped_column(Text, nullable=False)
    contact_email: Mapped[str] = mapped_column(String(255), nullable=False)
    contact_phone: Mapped[str | None] = mapped_column(String(50))
    website_url: Mapped[str | None] = mapped_column(Text)
    verification_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unverified", server_default="unverified"
    )
    canonical_organizer_id: Mapped[int | None] = mapped_column(
        ForeignKey("organizers.id", ondelete="RESTRICT"), unique=True
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    canonical_organizer: Mapped[Organizer | None] = relationship(
        back_populates="verified_profile"
    )
    members: Mapped[list[OrganizerProfileMember]] = relationship(
        back_populates="organizer_profile", cascade="all, delete-orphan"
    )
    submissions: Mapped[list[OrganizerSubmission]] = relationship(
        back_populates="organizer_profile"
    )


class OrganizerProfileMember(Base):
    __tablename__ = "organizer_profile_members"
    __table_args__ = (
        CheckConstraint("role IN ('owner', 'manager')", name="ck_profile_members_role"),
        Index("ix_organizer_profile_members_user_id", "user_id"),
    )

    organizer_profile_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizer_profiles.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    organizer_profile: Mapped[OrganizerProfile] = relationship(
        back_populates="members"
    )
    user: Mapped[User] = relationship()


class OrganizerSubmission(Base):
    __tablename__ = "organizer_submissions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'under_review', 'approved', 'rejected', 'withdrawn')",
            name="ck_organizer_submissions_status",
        ),
        CheckConstraint(
            "format IN ('online', 'offline', 'hybrid')",
            name="ck_organizer_submissions_format",
        ),
        CheckConstraint(
            "NOT (registration_deadline_at IS NOT NULL "
            "AND registration_deadline_on IS NOT NULL)",
            name="ck_organizer_submissions_deadline_precision",
        ),
        CheckConstraint(
            "NOT (event_starts_at IS NOT NULL AND event_starts_on IS NOT NULL)",
            name="ck_organizer_submissions_start_precision",
        ),
        CheckConstraint(
            "NOT (event_ends_at IS NOT NULL AND event_ends_on IS NOT NULL)",
            name="ck_organizer_submissions_end_precision",
        ),
        CheckConstraint(
            "registration_deadline_at IS NOT NULL OR registration_deadline_on IS NOT NULL",
            name="ck_organizer_submissions_deadline_required",
        ),
        CheckConstraint(
            "event_starts_at IS NOT NULL OR event_starts_on IS NOT NULL",
            name="ck_organizer_submissions_start_required",
        ),
        CheckConstraint(
            "event_ends_at IS NOT NULL OR event_ends_on IS NOT NULL",
            name="ck_organizer_submissions_end_required",
        ),
        CheckConstraint(
            "event_starts_at IS NULL OR event_ends_at IS NULL "
            "OR event_ends_at >= event_starts_at",
            name="ck_organizer_submissions_timestamp_order",
        ),
        CheckConstraint(
            "event_starts_on IS NULL OR event_ends_on IS NULL "
            "OR event_ends_on >= event_starts_on",
            name="ck_organizer_submissions_date_order",
        ),
        CheckConstraint(
            "registration_price_status IN ('free', 'paid', 'unknown')",
            name="ck_organizer_submissions_price_status",
        ),
        CheckConstraint(
            "registration_fee_amount IS NULL OR registration_fee_amount >= 0",
            name="ck_organizer_submissions_fee_nonnegative",
        ),
        CheckConstraint(
            "(registration_price_status = 'paid' AND registration_fee_amount IS NOT NULL "
            "AND registration_fee_amount > 0 "
            "AND registration_fee_currency IS NOT NULL) OR "
            "(registration_price_status IN ('free', 'unknown') "
            "AND registration_fee_amount IS NULL AND registration_fee_currency IS NULL)",
            name="ck_organizer_submissions_fee_matches_status",
        ),
        Index("ix_organizer_submissions_submitter_created", "submitter_user_id", "created_at"),
        Index("ix_organizer_submissions_status_created", "status", "created_at"),
        Index("ix_organizer_submissions_profile_id", "organizer_profile_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    submitter_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    organizer_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organizer_profiles.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    organizer_name: Mapped[str] = mapped_column(Text, nullable=False)
    organizer_email: Mapped[str] = mapped_column(String(255), nullable=False)
    organizer_contact_name: Mapped[str | None] = mapped_column(Text)
    organizer_contact_email: Mapped[str | None] = mapped_column(String(255))
    organizer_contact_phone: Mapped[str | None] = mapped_column(String(50))
    official_url: Mapped[str] = mapped_column(Text, nullable=False)
    registration_url: Mapped[str] = mapped_column(Text, nullable=False)
    registration_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registration_deadline_on: Mapped[date | None] = mapped_column(Date)
    event_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    event_starts_on: Mapped[date | None] = mapped_column(Date)
    event_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    event_ends_on: Mapped[date | None] = mapped_column(Date)
    event_timezone: Mapped[str | None] = mapped_column(String(64))
    format: Mapped[str] = mapped_column(String(16), nullable=False)
    location_name: Mapped[str | None] = mapped_column(Text)
    location_city: Mapped[str | None] = mapped_column(Text)
    location_region: Mapped[str | None] = mapped_column(Text)
    location_country_code: Mapped[str | None] = mapped_column(String(2))
    registration_price_status: Mapped[str] = mapped_column(
        String(8), nullable=False
    )
    registration_fee_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    registration_fee_currency: Mapped[str | None] = mapped_column(String(3))
    approved_competition_id: Mapped[int | None] = mapped_column(
        ForeignKey("competitions.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    submitter: Mapped[User] = relationship()
    organizer_profile: Mapped[OrganizerProfile | None] = relationship(
        back_populates="submissions"
    )
    approved_competition: Mapped[Competition | None] = relationship(
        back_populates="organizer_submissions",
        foreign_keys=[approved_competition_id],
    )
    consent: Mapped[SubmissionConsent | None] = relationship(
        back_populates="submission", uselist=False
    )
    category_links: Mapped[list[OrganizerSubmissionCategory]] = relationship(
        back_populates="submission", cascade="all, delete-orphan"
    )
    review_events: Mapped[list[SubmissionReviewEvent]] = relationship(
        back_populates="submission", order_by="SubmissionReviewEvent.id"
    )
    sources: Mapped[list[CompetitionSource]] = relationship(
        back_populates="organizer_submission"
    )


class SubmissionConsent(Base):
    __tablename__ = "submission_consents"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    submission_id: Mapped[int] = mapped_column(
        ForeignKey("organizer_submissions.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    submitter_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    submitter_email_snapshot: Mapped[str] = mapped_column(String(255), nullable=False)
    declaration_version: Mapped[str] = mapped_column(String(32), nullable=False)
    declaration_text: Mapped[str] = mapped_column(Text, nullable=False)
    declaration_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    submission: Mapped[OrganizerSubmission] = relationship(back_populates="consent")
    submitter: Mapped[User] = relationship()


class OrganizerSubmissionCategory(Base):
    __tablename__ = "organizer_submission_categories"
    __table_args__ = (
        Index(
            "uq_organizer_submission_primary_category",
            "submission_id",
            unique=True,
            postgresql_where=text("is_primary"),
            sqlite_where=text("is_primary"),
        ),
        Index("ix_organizer_submission_categories_category_id", "category_id"),
    )

    submission_id: Mapped[int] = mapped_column(
        ForeignKey("organizer_submissions.id", ondelete="RESTRICT"), primary_key=True
    )
    category_id: Mapped[int] = mapped_column(
        ForeignKey("categories.id", ondelete="RESTRICT"), primary_key=True
    )
    is_primary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    submission: Mapped[OrganizerSubmission] = relationship(back_populates="category_links")
    category: Mapped[Category] = relationship()


class SubmissionReviewEvent(Base):
    __tablename__ = "submission_review_events"
    __table_args__ = (
        CheckConstraint(
            "previous_status IN ('pending', 'under_review', 'approved', 'rejected', 'withdrawn')",
            name="ck_submission_review_events_previous_status",
        ),
        CheckConstraint(
            "new_status IN ('pending', 'under_review', 'approved', 'rejected', 'withdrawn')",
            name="ck_submission_review_events_new_status",
        ),
        Index("ix_submission_review_events_submission_created", "submission_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    submission_id: Mapped[int] = mapped_column(
        ForeignKey("organizer_submissions.id", ondelete="RESTRICT"), nullable=False
    )
    reviewer_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    previous_status: Mapped[str] = mapped_column(String(16), nullable=False)
    new_status: Mapped[str] = mapped_column(String(16), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    submission: Mapped[OrganizerSubmission] = relationship(back_populates="review_events")
    reviewer: Mapped[User] = relationship()


class CompetitionOrganizer(Base):
    __tablename__ = "competition_organizers"

    competition_id: Mapped[int] = mapped_column(
        ForeignKey("competitions.id", ondelete="CASCADE"), primary_key=True
    )
    organizer_id: Mapped[int] = mapped_column(
        ForeignKey("organizers.id", ondelete="RESTRICT"), primary_key=True
    )
    role: Mapped[str | None] = mapped_column(String(64))

    competition: Mapped[Competition] = relationship(back_populates="organizer_links")
    organizer: Mapped[Organizer] = relationship(back_populates="competition_links")


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)

    competition_links: Mapped[list[CompetitionCategory]] = relationship(
        back_populates="category"
    )


class CompetitionCategory(Base):
    __tablename__ = "competition_categories"
    __table_args__ = (
        Index(
            "uq_competition_primary_category",
            "competition_id",
            unique=True,
            postgresql_where=text("is_primary"),
        ),
        Index("ix_competition_categories_category_id", "category_id"),
    )

    competition_id: Mapped[int] = mapped_column(
        ForeignKey("competitions.id", ondelete="CASCADE"), primary_key=True
    )
    category_id: Mapped[int] = mapped_column(
        ForeignKey("categories.id", ondelete="RESTRICT"), primary_key=True
    )
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    competition: Mapped[Competition] = relationship(back_populates="category_links")
    category: Mapped[Category] = relationship(back_populates="competition_links")


class Topic(Base):
    __tablename__ = "topics"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)

    competition_links: Mapped[list[CompetitionTopic]] = relationship(
        back_populates="topic"
    )


class CompetitionTopic(Base):
    __tablename__ = "competition_topics"
    __table_args__ = (Index("ix_competition_topics_topic_id", "topic_id"),)

    competition_id: Mapped[int] = mapped_column(
        ForeignKey("competitions.id", ondelete="CASCADE"), primary_key=True
    )
    topic_id: Mapped[int] = mapped_column(
        ForeignKey("topics.id", ondelete="RESTRICT"), primary_key=True
    )

    competition: Mapped[Competition] = relationship(back_populates="topic_links")
    topic: Mapped[Topic] = relationship(back_populates="competition_links")


class CompetitionPrize(Base):
    __tablename__ = "competition_prizes"
    __table_args__ = (
        CheckConstraint("amount IS NULL OR amount >= 0", name="ck_prizes_nonnegative_amount"),
        CheckConstraint(
            "amount IS NULL OR currency IS NOT NULL", name="ck_prizes_amount_requires_currency"
        ),
        Index("ix_competition_prizes_competition_id", "competition_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    competition_id: Mapped[int] = mapped_column(
        ForeignKey("competitions.id", ondelete="CASCADE"), nullable=False
    )
    award_name: Mapped[str | None] = mapped_column(Text)
    place: Mapped[str | None] = mapped_column(String(100))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    currency: Mapped[str | None] = mapped_column(String(3))
    details: Mapped[str | None] = mapped_column(Text)

    competition: Mapped[Competition] = relationship(back_populates="prizes")


class SourcePublisher(Base):
    __tablename__ = "source_publishers"
    __table_args__ = (Index("ix_source_publishers_lower_name", func.lower(text("name"))),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    homepage_url: Mapped[str | None] = mapped_column(Text)

    source_links: Mapped[list[CompetitionSource]] = relationship(back_populates="publisher")


class CompetitionSource(Base):
    __tablename__ = "competition_sources"
    __table_args__ = (
        CheckConstraint(
            "source_kind IN ('official', 'organizer', 'aggregator', 'social', 'manual', 'other')",
            name="ck_competition_sources_kind",
        ),
        CheckConstraint(
            "source_kind = 'manual' OR source_url IS NOT NULL",
            name="ck_competition_sources_url_required",
        ),
        CheckConstraint(
            "check_status IN ('unchecked', 'reachable', 'unavailable', 'changed', 'stale')",
            name="ck_competition_sources_check_status",
        ),
        UniqueConstraint("id", "competition_id", name="uq_competition_sources_id_competition"),
        Index(
            "uq_competition_source_normalized_url",
            "competition_id",
            "normalized_url",
            unique=True,
            postgresql_where=text("normalized_url IS NOT NULL"),
        ),
        Index("ix_competition_sources_competition_id", "competition_id"),
        Index("ix_competition_sources_organizer_submission_id", "organizer_submission_id"),
        Index("ix_competition_sources_last_checked_at", "last_checked_at"),
        Index("ix_competition_sources_registry_source_id", "registry_source_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    competition_id: Mapped[int] = mapped_column(
        ForeignKey("competitions.id", ondelete="CASCADE"), nullable=False
    )
    organizer_submission_id: Mapped[int | None] = mapped_column(
        ForeignKey("organizer_submissions.id", ondelete="RESTRICT")
    )
    publisher_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_publishers.id", ondelete="SET NULL")
    )
    registry_source_id: Mapped[str | None] = mapped_column(Text)
    source_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    source_url: Mapped[str | None] = mapped_column(Text)
    normalized_url: Mapped[str | None] = mapped_column(Text)
    discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # When an authorized discovery listing last observed this competition; not a reachability check.
    last_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    check_status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="unchecked"
    )
    content_hash: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    competition: Mapped[Competition] = relationship(back_populates="sources")
    organizer_submission: Mapped[OrganizerSubmission | None] = relationship(
        back_populates="sources"
    )
    publisher: Mapped[SourcePublisher | None] = relationship(back_populates="source_links")
    evidence: Mapped[list[FieldEvidence]] = relationship(
        back_populates="source", cascade="all, delete-orphan"
    )


class FieldEvidence(Base):
    __tablename__ = "field_evidence"
    __table_args__ = (
        ForeignKeyConstraint(
            ["source_id", "competition_id"],
            ["competition_sources.id", "competition_sources.competition_id"],
            ondelete="CASCADE",
            name="fk_field_evidence_source_competition",
        ),
        CheckConstraint(
            "field_name IN ('title', 'description', 'eligibility_summary', 'format', "
            "'registration_opens', 'registration_deadline', 'event_starts', 'event_ends', "
            "'event_timezone', 'official_url', 'registration_url', 'organizer', 'category', "
            "'topic', 'prize', 'registration_status')",
            name="ck_field_evidence_field_name",
        ),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="ck_field_evidence_confidence_range",
        ),
        CheckConstraint(
            "review_state IN ('candidate', 'selected', 'rejected', 'superseded')",
            name="ck_field_evidence_review_state",
        ),
        CheckConstraint(
            "field_name NOT IN ('title', 'description', 'eligibility_summary', 'format', "
            "'registration_opens', 'registration_deadline', 'event_starts', 'event_ends', "
            "'event_timezone', 'official_url', 'registration_url') OR field_key = ''",
            name="ck_field_evidence_scalar_empty_key",
        ),
        Index(
            "uq_selected_field_evidence",
            "competition_id",
            "field_name",
            "field_key",
            unique=True,
            postgresql_where=text("review_state = 'selected'"),
        ),
        Index(
            "ix_field_evidence_competition_field_observed",
            "competition_id",
            "field_name",
            "observed_at",
        ),
        Index("ix_field_evidence_source_observed", "source_id", "observed_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    competition_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    field_name: Mapped[str] = mapped_column(String(32), nullable=False)
    field_key: Mapped[str] = mapped_column(String(160), nullable=False, server_default="")
    observed_value: Mapped[dict] = mapped_column(JSONB, nullable=False)
    evidence_excerpt: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    review_state: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="candidate"
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    source: Mapped[CompetitionSource] = relationship(back_populates="evidence")


class EvidenceReviewEvent(Base):
    __tablename__ = "evidence_review_events"
    __table_args__ = (
        CheckConstraint(
            "(action = 'accepted' AND previous_state = 'candidate' AND new_state = 'selected') "
            "OR (action = 'rejected' AND previous_state = 'candidate' AND new_state = 'rejected') "
            "OR (action = 'superseded' AND previous_state = 'selected' "
            "AND new_state = 'superseded')",
            name="ck_evidence_review_events_transition",
        ),
        Index("ix_evidence_review_events_evidence_created", "evidence_id", "created_at"),
        Index("ix_evidence_review_events_reviewer_created", "reviewer_user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    evidence_id: Mapped[int] = mapped_column(
        ForeignKey("field_evidence.id", ondelete="RESTRICT"), nullable=False
    )
    reviewer_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    previous_state: Mapped[str] = mapped_column(String(16), nullable=False)
    new_state: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DiscoveryScheduleState(Base):
    """Latest scheduling cursor and active claim for one registry source.

    Statuses are idle, running, succeeded, existing, unauthorized, failed, and
    interrupted. Failure categories are authorization_denied, fetch_failed,
    extraction_failed, validation_failed, persistence_failed, execution_failed,
    and interrupted. This row is operational state, not an audit log.

    """

    __tablename__ = "discovery_schedule_state"
    __table_args__ = (
        CheckConstraint(
            "status IN ('idle', 'running', 'succeeded', 'existing', 'unauthorized', "
            "'failed', 'interrupted')",
            name="ck_discovery_schedule_state_status",
        ),
        CheckConstraint(
            "claim_generation >= 0",
            name="ck_discovery_schedule_state_claim_generation_nonnegative",
        ),
        CheckConstraint(
            "(status = 'running' AND current_run_id IS NOT NULL "
            "AND lease_expires_at IS NOT NULL AND last_attempt_at IS NOT NULL) OR "
            "(status <> 'running' AND current_run_id IS NULL AND lease_expires_at IS NULL)",
            name="ck_discovery_schedule_state_active_claim_fields",
        ),
        CheckConstraint(
            "failure_category IS NULL OR failure_category IN "
            "('authorization_denied', 'fetch_failed', 'extraction_failed', "
            "'validation_failed', 'persistence_failed', 'execution_failed', 'interrupted')",
            name="ck_discovery_schedule_state_failure_category",
        ),
        CheckConstraint(
            "(status = 'unauthorized' AND failure_category IS NOT NULL "
            "AND failure_category = 'authorization_denied') OR "
            "(status = 'interrupted' AND failure_category IS NOT NULL "
            "AND failure_category = 'interrupted') OR "
            "(status = 'failed' AND failure_category IS NOT NULL AND failure_category IN "
            "('fetch_failed', 'extraction_failed', 'validation_failed', "
            "'persistence_failed', 'execution_failed')) OR "
            "(status IN ('idle', 'running', 'succeeded', 'existing') "
            "AND failure_category IS NULL)",
            name="ck_discovery_schedule_state_failure_consistency",
        ),
        Index(
            "ix_discovery_schedule_state_running_lease",
            "lease_expires_at",
            postgresql_where=text("status = 'running'"),
        ),
    )

    source_id: Mapped[str] = mapped_column(Text, primary_key=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="idle", server_default=text("'idle'")
    )
    current_run_id: Mapped[uuid.UUID | None] = mapped_column()
    claim_generation: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_category: Mapped[str | None] = mapped_column(String(32))


class DuplicateAuthorizationEpoch(Base):
    __tablename__ = "duplicate_authorization_epochs"
    __table_args__ = (
        CheckConstraint(
            "authority_kind IN ('registry', 'approved_submission', 'canonical_change')",
            name="ck_dup_auth_epoch_kind",
        ),
        CheckConstraint("length(trim(authority_id)) > 0", name="ck_dup_auth_epoch_id"),
        CheckConstraint("length(trim(field_name)) > 0", name="ck_dup_auth_epoch_field"),
        CheckConstraint("revision >= 0", name="ck_dup_auth_epoch_revision"),
        CheckConstraint(
            "jsonb_typeof(policy_basis) = 'object'",
            name="ck_dup_auth_epoch_basis_object",
        ),
        CheckConstraint(
            "policy_digest ~ '^[0-9a-f]{64}$'",
            name="ck_dup_auth_epoch_digest",
        ),
        CheckConstraint(
            "(field_name <> '__registry__' "
            "OR (authority_kind = 'registry' AND authority_id = 'global')) "
            "AND (field_name <> '__source__' OR authority_kind <> 'canonical_change')",
            name="ck_dup_auth_epoch_sentinels",
        ),
    )

    authority_kind: Mapped[str] = mapped_column(String(24), primary_key=True)
    authority_id: Mapped[str] = mapped_column(Text, primary_key=True)
    field_name: Mapped[str] = mapped_column(Text, primary_key=True)
    revision: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    policy_basis: Mapped[dict] = mapped_column(JSONB, nullable=False)
    policy_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DuplicateAssessmentChange(Base):
    __tablename__ = "duplicate_assessment_changes"
    __table_args__ = (
        CheckConstraint(
            "(competition_id IS NOT NULL AND authority_kind IS NULL "
            "AND authority_id IS NULL AND field_name IS NULL) OR "
            "(competition_id IS NULL AND authority_kind IS NOT NULL "
            "AND authority_id IS NOT NULL AND field_name IS NOT NULL)",
            name="ck_dup_assessment_changes_subject",
        ),
        CheckConstraint("new_version > 0", name="ck_dup_assessment_changes_version"),
        CheckConstraint(
            "length(trim(reason_code)) BETWEEN 1 AND 64",
            name="ck_dup_assessment_changes_reason",
        ),
        CheckConstraint(
            "before_value IS NULL OR jsonb_typeof(before_value) = 'object'",
            name="ck_dup_assessment_changes_before_obj",
        ),
        CheckConstraint(
            "after_value IS NULL OR jsonb_typeof(after_value) = 'object'",
            name="ck_dup_assessment_changes_after_obj",
        ),
        CheckConstraint(
            "jsonb_typeof(provenance) = 'object'",
            name="ck_dup_assessment_changes_prov_obj",
        ),
        CheckConstraint(
            "octet_length(coalesce(before_value::text, '')) "
            "+ octet_length(coalesce(after_value::text, '')) "
            "+ octet_length(provenance::text) <= 1048576",
            name="ck_dup_assessment_changes_size",
        ),
        ForeignKeyConstraint(
            ["authority_kind", "authority_id", "field_name"],
            [
                "duplicate_authorization_epochs.authority_kind",
                "duplicate_authorization_epochs.authority_id",
                "duplicate_authorization_epochs.field_name",
            ],
            ondelete="RESTRICT",
            name="fk_dup_assessment_changes_epoch",
        ),
        Index(
            "uq_dup_assessment_change_comp_ver",
            "competition_id",
            "new_version",
            unique=True,
            postgresql_where=text("competition_id IS NOT NULL"),
        ),
        Index(
            "uq_dup_assessment_change_epoch_ver",
            "authority_kind",
            "authority_id",
            "field_name",
            "new_version",
            unique=True,
            postgresql_where=text("authority_kind IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    competition_id: Mapped[int | None] = mapped_column(
        ForeignKey("competitions.id", ondelete="RESTRICT")
    )
    authority_kind: Mapped[str | None] = mapped_column(String(24))
    authority_id: Mapped[str | None] = mapped_column(Text)
    field_name: Mapped[str | None] = mapped_column(Text)
    new_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    before_value: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    after_value: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    provenance: Mapped[dict] = mapped_column(JSONB, nullable=False)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DuplicateCandidate(Base):
    __tablename__ = "duplicate_candidates"
    __table_args__ = (
        CheckConstraint(
            "competition_a_id < competition_b_id", name="ck_duplicate_candidates_ordered_pair"
        ),
        CheckConstraint(
            "score >= 0 AND score <= 1", name="ck_duplicate_candidates_score_range"
        ),
        CheckConstraint(
            "review_state IN ('pending', 'confirmed_same', 'confirmed_distinct', 'deferred', "
            "'classified_same', 'classified_distinct', 'consolidated', 'reversed')",
            name="ck_duplicate_candidates_review_state",
        ),
        CheckConstraint("review_revision >= 0", name="ck_duplicate_candidates_review_revision"),
        ForeignKeyConstraint(
            ["current_classification_event_id", "competition_a_id", "competition_b_id"],
            [
                "duplicate_decision_events.id",
                "duplicate_decision_events.candidate_a_id",
                "duplicate_decision_events.candidate_b_id",
            ],
            ondelete="RESTRICT",
            name="fk_dup_cand_current_class_event",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["active_consolidation_event_id", "competition_a_id", "competition_b_id"],
            [
                "duplicate_decision_events.id",
                "duplicate_decision_events.candidate_a_id",
                "duplicate_decision_events.candidate_b_id",
            ],
            ondelete="RESTRICT",
            name="fk_dup_cand_active_consol_event",
            use_alter=True,
        ),
        Index("ix_duplicate_candidates_state_score", "review_state", "score"),
        Index(
            "ix_dup_cand_queue",
            "review_state",
            text("score DESC"),
            text("created_at ASC"),
            text("competition_a_id ASC"),
            text("competition_b_id ASC"),
        ),
        Index(
            "ix_dup_cand_active_consol",
            "active_consolidation_event_id",
            postgresql_where=text("active_consolidation_event_id IS NOT NULL"),
        ),
    )

    competition_a_id: Mapped[int] = mapped_column(
        ForeignKey("competitions.id", ondelete="RESTRICT"), primary_key=True
    )
    competition_b_id: Mapped[int] = mapped_column(
        ForeignKey("competitions.id", ondelete="RESTRICT"), primary_key=True
    )
    score: Mapped[Decimal] = mapped_column(Numeric(4, 3), nullable=False)
    matching_signals: Mapped[dict] = mapped_column(JSONB, nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(64), nullable=False)
    review_state: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default="pending"
    )
    review_revision: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    current_classification_event_id: Mapped[uuid.UUID | None] = mapped_column()
    active_consolidation_event_id: Mapped[uuid.UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_note: Mapped[str | None] = mapped_column(Text)


class DuplicateDecisionEvent(Base):
    __tablename__ = "duplicate_decision_events"
    __table_args__ = (
        CheckConstraint(
            "action IN ('confirmed_same', 'confirmed_distinct', 'consolidated', 'reversed', "
            "'classified_same', 'classified_distinct')",
            name="ck_duplicate_decision_action",
        ),
        CheckConstraint(
            "length(trim(reason)) BETWEEN 1 AND 2000",
            name="ck_duplicate_decision_reason",
        ),
        CheckConstraint(
            "expected_a_revision >= 0 AND expected_b_revision >= 0",
            name="ck_duplicate_decision_expected_revisions",
        ),
        CheckConstraint(
            "(event_schema_version IS NULL "
            "AND action IN ('confirmed_same', 'confirmed_distinct', 'consolidated', 'reversed') "
            "AND resulting_a_revision = expected_a_revision + 1 "
            "AND resulting_b_revision = expected_b_revision + 1 "
            "AND assessment_snapshot IS NULL AND impact_snapshot IS NULL "
            "AND redirect_transition IS NULL AND classification_event_id IS NULL "
            "AND pair_review_revision IS NULL AND evaluated_at IS NULL) "
            "OR (event_schema_version = 1 "
            "AND action IN ('classified_same', 'classified_distinct') "
            "AND resulting_a_revision = expected_a_revision "
            "AND resulting_b_revision = expected_b_revision "
            "AND assessment_snapshot IS NOT NULL AND impact_snapshot IS NULL "
            "AND redirect_transition IS NULL AND classification_event_id IS NULL "
            "AND consolidation_event_id IS NULL AND pair_review_revision >= 1 "
            "AND evaluated_at IS NOT NULL) "
            "OR (event_schema_version = 1 AND action = 'consolidated' "
            "AND resulting_a_revision = expected_a_revision + 1 "
            "AND resulting_b_revision = expected_b_revision + 1 "
            "AND assessment_snapshot IS NULL AND impact_snapshot IS NOT NULL "
            "AND redirect_transition IS NOT NULL AND classification_event_id IS NOT NULL "
            "AND consolidation_event_id IS NULL AND pair_review_revision >= 1 "
            "AND evaluated_at IS NOT NULL) "
            "OR (event_schema_version = 1 AND action = 'reversed' "
            "AND resulting_a_revision = expected_a_revision + 1 "
            "AND resulting_b_revision = expected_b_revision + 1 "
            "AND assessment_snapshot IS NULL AND impact_snapshot IS NOT NULL "
            "AND redirect_transition IS NOT NULL AND classification_event_id IS NULL "
            "AND consolidation_event_id IS NOT NULL AND pair_review_revision >= 1 "
            "AND evaluated_at IS NOT NULL)",
            name="ck_duplicate_decision_result_revisions",
        ),
        CheckConstraint(
            "candidate_a_id = competition_a_id AND candidate_b_id = competition_b_id",
            name="ck_duplicate_decision_candidate_competition_pair",
        ),
        CheckConstraint(
            "(action = 'reversed' AND consolidation_event_id IS NOT NULL) OR "
            "(action <> 'reversed' AND consolidation_event_id IS NULL)",
            name="ck_duplicate_decision_consolidation_reference",
        ),
        CheckConstraint(
            "assessment_snapshot IS NULL OR ("
            "jsonb_typeof(assessment_snapshot) = 'object' "
            "AND octet_length(assessment_snapshot::text) <= 1048576)",
            name="ck_duplicate_decision_assessment_snapshot",
        ),
        CheckConstraint(
            "impact_snapshot IS NULL OR ("
            "jsonb_typeof(impact_snapshot) = 'object' "
            "AND octet_length(impact_snapshot::text) <= 1048576)",
            name="ck_duplicate_decision_impact_snapshot",
        ),
        CheckConstraint(
            "redirect_transition IS NULL OR ("
            "jsonb_typeof(redirect_transition) = 'object' "
            "AND redirect_transition ?& array['source_id','survivor_id',"
            "'before_source_target','after_source_target',"
            "'before_survivor_target','after_survivor_target'] "
            "AND redirect_transition - array['source_id','survivor_id',"
            "'before_source_target','after_source_target',"
            "'before_survivor_target','after_survivor_target'] = '{}'::jsonb "
            "AND (redirect_transition->'source_id')::text ~ '^[1-9][0-9]*$' "
            "AND (redirect_transition->'survivor_id')::text ~ '^[1-9][0-9]*$' "
            "AND redirect_transition->'source_id' <> redirect_transition->'survivor_id' "
            "AND (redirect_transition->'source_id')::bigint "
            "IN (competition_a_id, competition_b_id) "
            "AND (redirect_transition->'survivor_id')::bigint "
            "IN (competition_a_id, competition_b_id) "
            "AND jsonb_typeof(redirect_transition->'before_survivor_target') = 'null' "
            "AND jsonb_typeof(redirect_transition->'after_survivor_target') = 'null' "
            "AND ((action = 'consolidated' "
            "AND jsonb_typeof(redirect_transition->'before_source_target') = 'null' "
            "AND (redirect_transition->'after_source_target') = "
            "(redirect_transition->'survivor_id')) "
            "OR (action = 'reversed' "
            "AND jsonb_typeof(redirect_transition->'after_source_target') = 'null' "
            "AND (redirect_transition->'before_source_target') = "
            "(redirect_transition->'survivor_id'))))",
            name="ck_duplicate_decision_redirect_transition",
        ),
        UniqueConstraint(
            "id", "candidate_a_id", "candidate_b_id", name="uq_duplicate_decision_id_pair"
        ),
        ForeignKeyConstraint(
            ["candidate_a_id", "candidate_b_id"],
            ["duplicate_candidates.competition_a_id", "duplicate_candidates.competition_b_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["classification_event_id", "candidate_a_id", "candidate_b_id"],
            [
                "duplicate_decision_events.id",
                "duplicate_decision_events.candidate_a_id",
                "duplicate_decision_events.candidate_b_id",
            ],
            ondelete="RESTRICT",
            name="fk_dup_event_classification_event",
        ),
        Index(
            "ix_duplicate_decision_pair_created",
            "candidate_a_id",
            "candidate_b_id",
            "created_at",
        ),
        Index(
            "uq_duplicate_decision_pair_review_rev",
            "candidate_a_id",
            "candidate_b_id",
            "pair_review_revision",
            unique=True,
            postgresql_where=text("pair_review_revision IS NOT NULL"),
        ),
        Index(
            "uq_duplicate_decision_reversed_consolidation",
            "consolidation_event_id",
            unique=True,
            postgresql_where=text("action = 'reversed'"),
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    candidate_a_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    candidate_b_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    competition_a_id: Mapped[int] = mapped_column(
        ForeignKey("competitions.id", ondelete="RESTRICT"), nullable=False
    )
    competition_b_id: Mapped[int] = mapped_column(
        ForeignKey("competitions.id", ondelete="RESTRICT"), nullable=False
    )
    administrator_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    action: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    expected_a_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expected_b_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    resulting_a_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    resulting_b_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    consolidation_event_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("duplicate_decision_events.id", ondelete="RESTRICT")
    )
    event_schema_version: Mapped[int | None] = mapped_column(Integer)
    pair_review_revision: Mapped[int | None] = mapped_column(BigInteger)
    classification_event_id: Mapped[uuid.UUID | None] = mapped_column()
    assessment_snapshot: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    impact_snapshot: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    redirect_transition: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    evaluated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CompetitionChangeRequest(Base):
    """Immutable proposed changes; requester identity is supplied by authenticated services."""

    __tablename__ = "competition_change_requests"
    __table_args__ = (
        UniqueConstraint("id", "competition_id", name="uq_change_request_competition"),
        CheckConstraint("schema_version = 1", name="ck_change_request_version"),
        CheckConstraint("base_revision >= 0", name="ck_change_request_revision"),
        CheckConstraint(
            "action IN ('correct', 'cancel', 'remove', 'restore', 'review')",
            name="ck_change_request_action",
        ),
        CheckConstraint(
            "status IN ('pending', 'under_review', 'withdrawn', 'rejected', 'applied')",
            name="ck_change_request_status",
        ),
        CheckConstraint(
            "requester_kind IN ('owner', 'admin')", name="ck_change_request_requester_kind"
        ),
        CheckConstraint(
            "(requester_kind = 'admin' AND originating_submission_id IS NULL "
            "AND consent_snapshot IS NULL) OR (requester_kind = 'owner' "
            "AND originating_submission_id IS NOT NULL AND "
            "(action IN ('cancel', 'remove') OR consent_snapshot IS NOT NULL))",
            name="ck_change_request_origin",
        ),
        CheckConstraint(
            "jsonb_typeof(changes) = 'object' AND octet_length(changes::text) <= 65536",
            name="ck_change_request_changes",
        ),
        CheckConstraint(
            "jsonb_typeof(base_values) = 'object' AND octet_length(base_values::text) <= 65536",
            name="ck_change_request_base_values",
        ),
        CheckConstraint(
            "consent_snapshot IS NULL OR jsonb_typeof(consent_snapshot) = 'object'",
            name="ck_change_request_consent",
        ),
        CheckConstraint(
            "length(trim(reason)) BETWEEN 1 AND 2000", name="ck_change_request_reason"
        ),
        Index("ix_change_requests_queue", "status", "created_at"),
        Index("ix_change_requests_competition", "competition_id", "created_at"),
        Index("ix_change_requests_requester", "requester_user_id", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    competition_id: Mapped[int] = mapped_column(
        ForeignKey("competitions.id", ondelete="RESTRICT"), nullable=False
    )
    requester_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    requester_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    originating_submission_id: Mapped[int | None] = mapped_column(
        ForeignKey("organizer_submissions.id", ondelete="RESTRICT")
    )
    schema_version: Mapped[int] = mapped_column(nullable=False, default=1, server_default="1")
    action: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    base_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Server-captured canonical snapshot enables truthful base/current/proposed comparisons.
    base_values: Mapped[dict] = mapped_column(JSONB, nullable=False)
    changes: Mapped[dict] = mapped_column(JSONB, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    consent_snapshot: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    competition: Mapped[Competition] = relationship(back_populates="change_requests")
    requester: Mapped[User] = relationship()
    originating_submission: Mapped[OrganizerSubmission | None] = relationship()
    events: Mapped[list[CompetitionChangeEvent]] = relationship(
        back_populates="request", passive_deletes=True
    )


class CompetitionChangeEvent(Base):
    """Append-only service audit. Retention/deletion requires a separate explicit policy."""

    __tablename__ = "competition_change_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["request_id", "competition_id"],
            ["competition_change_requests.id", "competition_change_requests.competition_id"],
            ondelete="RESTRICT", name="fk_change_event_request_competition",
        ),
        CheckConstraint(
            "(previous_status IS NULL AND new_status = 'pending') OR "
            "(previous_status IS NOT NULL AND previous_status = 'pending' "
            "AND new_status IN ('under_review', 'withdrawn')) OR "
            "(previous_status IS NOT NULL AND previous_status = 'under_review' AND new_status IN "
            "('withdrawn', 'rejected', 'applied'))",
            name="ck_change_event_transition",
        ),
        CheckConstraint(
            "actor_kind IN ('owner', 'admin') AND "
            "(new_status IN ('pending', 'withdrawn') OR actor_kind = 'admin')",
            name="ck_change_event_actor",
        ),
        CheckConstraint(
            "(new_status = 'applied' AND before_revision IS NOT NULL "
            "AND after_revision IS NOT NULL AND before_revision >= 0 "
            "AND after_revision = before_revision + 1 "
            "AND before_values IS NOT NULL AND after_values IS NOT NULL) OR "
            "(new_status <> 'applied' AND before_revision IS NULL AND after_revision IS NULL "
            "AND before_values IS NULL AND after_values IS NULL)",
            name="ck_change_event_revisions",
        ),
        CheckConstraint(
            "length(trim(reason)) BETWEEN 1 AND 2000", name="ck_change_event_reason"
        ),
        CheckConstraint(
            "before_values IS NULL OR (jsonb_typeof(before_values) = 'object' "
            "AND jsonb_typeof(after_values) = 'object')",
            name="ck_change_event_snapshots",
        ),
        Index("ix_change_events_request", "request_id", "created_at"),
        Index("uq_change_events_applied_request", "request_id", unique=True,
              postgresql_where=text("new_status = 'applied'")),
        Index("uq_change_events_applied_revision", "competition_id", "after_revision", unique=True,
              postgresql_where=text("new_status = 'applied'")),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    request_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    competition_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    actor_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    actor_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    previous_status: Mapped[str | None] = mapped_column(String(16))
    new_status: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    before_revision: Mapped[int | None] = mapped_column(BigInteger)
    after_revision: Mapped[int | None] = mapped_column(BigInteger)
    before_values: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    after_values: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    request: Mapped[CompetitionChangeRequest] = relationship(back_populates="events")
    actor: Mapped[User] = relationship()


class ParticipationRecord(Base):
    __tablename__ = "participation_records"
    __table_args__ = (
        CheckConstraint(
            "status IN ('considering','preparing','registered',"
            "'participating','completed','not_pursuing')",
            name="ck_participation_status",
        ),
        CheckConstraint("revision >= 0", name="ck_participation_revision"),
        CheckConstraint("note IS NULL OR length(note) <= 4000", name="ck_participation_note"),
        Index(
            "uq_participation_active",
            "user_id",
            "competition_id",
            unique=True,
            postgresql_where=text("archived_at IS NULL AND competition_id IS NOT NULL"),
        ),
        Index("ix_participation_owner_updated", "user_id", "updated_at", "id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    competition_id: Mapped[int | None] = mapped_column(
        ForeignKey("competitions.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    note: Mapped[str | None] = mapped_column(Text)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ParticipationEvent(Base):
    __tablename__ = "participation_events"
    __table_args__ = (Index("ix_participation_event_record", "record_id", "created_at", "id"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    record_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("participation_records.id", ondelete="CASCADE")
    )
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    changes: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
