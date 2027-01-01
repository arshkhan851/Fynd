"""Test-only API entry point. Never import from application or deployment code.

The disposable harness supplies explicit migration identity and a random mailbox key.
Only email transport is replaced; authentication, cookies and all lifecycle routes are real.
"""

import os
import secrets
from datetime import UTC, date, datetime, timedelta

import dotenv
from fastapi import Header, HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.migration_safety import validate_configuration, verify_identity


def create_app():
    if os.environ.get("FYND_MIGRATION_TARGET") != "test":
        raise RuntimeError("Disposable test mode required")
    key = os.environ.get("FYND_E2E_KEY", "")
    if len(key) < 32:
        raise RuntimeError("Explicit temporary mailbox key required")
    target = validate_configuration(os.environ)
    engine = create_engine(target.url, poolclass=NullPool, hide_parameters=True)
    with engine.connect() as connection:
        verify_identity(connection, target)
    # Prevent application dotenv loading. The guarded target is the only URL used.
    dotenv.load_dotenv = lambda *args, **kwargs: False
    os.environ["DATABASE_URL"] = target.url.render_as_string(hide_password=False)
    from app.auth.email import BaseEmailProvider
    from app.auth.models import AuthRateLimitCounter, User
    from app.auth.router import get_email_provider_factory
    from app.competition_mutations import canonical_write, write_canonical_fields
    from app.duplicate_detection.core import ALGORITHM_VERSION
    from app.main import app
    from app.models import (
        Category,
        Competition,
        CompetitionCategory,
        CompetitionOrganizer,
        CompetitionSource,
        DuplicateCandidate,
        FieldEvidence,
        Organizer,
        OrganizerSubmission,
        ParticipationRecord,
    )

    with Session(engine) as db, db.begin():
        owner = User(email="owner@example.test", is_active=True)
        admin = User(email="admin@example.test", is_active=True, is_admin=True)
        outsider = User(email="outsider@example.test", is_active=True)
        pipeline_owner = User(email="pipeline-owner@example.test", is_active=True)
        pipeline_outsider = User(email="pipeline-outsider@example.test", is_active=True)
        dup_admin = User(email="dup-admin@example.test", is_active=True, is_admin=True)
        dup_user = User(email="dup-user@example.test", is_active=True, is_admin=False)
        db.add_all(
            [owner, admin, outsider, pipeline_owner, pipeline_outsider, dup_admin, dup_user]
        )
        db.flush()
        category = Category(name="E2E Engineering", slug="e2e-engineering")
        competition = Competition(
            title="E2E Original challenge",
            description="A deterministic test listing",
            is_published=True,
            publication_state="published",
            revision=0,
            official_url="https://example.test/event",
            registration_url="https://example.test/register",
            format="online",
            registration_deadline_on=date(2027, 1, 1),
        )
        db.add_all([category, competition])
        db.flush()
        db.add(
            CompetitionCategory(
                competition_id=competition.id,
                category_id=category.id,
                is_primary=True,
            )
        )
        db.add(
            OrganizerSubmission(
                submitter_user_id=owner.id,
                status="approved",
                approved_competition_id=competition.id,
                title=competition.title,
                description="Fixture originally supplied with permission",
                organizer_name="E2E Organizer",
                organizer_email=owner.email,
                official_url=competition.official_url,
                registration_url=competition.registration_url,
                registration_deadline_on=date(2027, 1, 1),
                event_starts_on=date(2027, 2, 1),
                event_ends_on=date(2027, 2, 2),
                format="online",
                registration_price_status="free",
            )
        )
        cid = competition.id

    mailbox = {}

    class Inbox(BaseEmailProvider):
        def send_magic_link(self, email, raw_token):
            mailbox[email] = raw_token

    app.dependency_overrides[get_email_provider_factory] = lambda: Inbox

    def authorize(supplied):
        if not secrets.compare_digest(supplied or "", key):
            raise HTTPException(403, "Test harness only")

    @app.get("/__e2e/mail")
    def mail(email: str, x_e2e_key: str = Header(default="")):
        authorize(x_e2e_key)
        token = mailbox.pop(email, None)
        if not token:
            raise HTTPException(404, "No test message")
        return {"token": token}

    @app.get("/__e2e/fixture")
    def fixture(x_e2e_key: str = Header(default="")):
        authorize(x_e2e_key)
        return {"competition_id": cid}

    @app.post("/__e2e/pipeline-fixture")
    def pipeline_fixture(x_e2e_key: str = Header(default="")):
        authorize(x_e2e_key)
        statuses = (
            "considering",
            "preparing",
            "registered",
            "participating",
            "completed",
            "not_pursuing",
        )
        now = datetime.now(UTC)
        with Session(engine) as db, db.begin():
            owner_id = db.scalar(select(User.id).where(User.email == "pipeline-owner@example.test"))
            public_competitions = [
                Competition(
                    title=f"Pipeline Browser Competition {index:02}",
                    is_published=True,
                    publication_state="published",
                    registration_deadline_on=date(2027, 3, 4),
                    event_starts_on=date(2027, 3, 10),
                    event_ends_on=date(2027, 3, 12),
                )
                for index in range(1, 23)
            ]
            db.add_all(public_competitions)
            db.flush()
            organizer = Organizer(name="Pipeline Browser Organizer")
            db.add(organizer)
            db.flush()
            db.add_all(
                [
                    CompetitionOrganizer(competition_id=item.id, organizer_id=organizer.id)
                    for item in public_competitions
                ]
            )
            db.add_all(
                [
                    ParticipationRecord(
                        user_id=owner_id,
                        competition_id=item.id,
                        status=statuses[(index - 1) % len(statuses)],
                        revision=0,
                        created_at=now + timedelta(seconds=index),
                        updated_at=now + timedelta(seconds=index),
                    )
                    for index, item in enumerate(public_competitions, start=1)
                ]
            )

            unpublished = Competition(
                title="Pipeline Browser Unpublished",
                is_published=False,
                publication_state="unpublished",
            )
            duplicate = Competition(
                title="Pipeline Browser Redirected",
                is_published=True,
                publication_state="published",
                duplicate_of_id=public_competitions[0].id,
            )
            orphan = Competition(
                title="Pipeline Browser Deleted", is_published=True, publication_state="published"
            )
            db.add_all([unpublished, duplicate, orphan])
            db.flush()
            db.add_all(
                [
                    ParticipationRecord(
                        user_id=owner_id,
                        competition_id=competition.id,
                        status="considering",
                        revision=0,
                        created_at=now + timedelta(seconds=30 + index),
                        updated_at=now + timedelta(seconds=30 + index),
                    )
                    for index, competition in enumerate([unpublished, duplicate, orphan])
                ]
            )
            db.flush()
            db.delete(orphan)
        return {"public_entries": len(public_competitions), "unavailable_entries": 3}

    @app.post("/__e2e/duplicate-fixture")
    def duplicate_fixture(x_e2e_key: str = Header(default="")):
        authorize(x_e2e_key)
        from decimal import Decimal

        with Session(engine) as db, db.begin():
            submitter_id = db.scalar(select(User.id).where(User.email == "dup-admin@example.test"))
            comp_a = Competition(
                title="Dup Browser Alpha Hackathon",
                is_published=True,
                publication_state="published",
                revision=0,
            )
            comp_b = Competition(
                title="Dup Browser Secret Manual",
                is_published=True,
                publication_state="published",
                revision=0,
            )
            comp_c = Competition(
                title="Dup Stale Record C",
                is_published=True,
                publication_state="published",
                revision=0,
            )
            comp_d = Competition(
                title="Dup Stale Record D",
                is_published=True,
                publication_state="published",
                revision=0,
            )
            db.add_all([comp_a, comp_b, comp_c, comp_d])
            db.flush()

            org_a = Organizer(name="alpha labs")
            db.add(org_a)
            db.flush()
            db.add(CompetitionOrganizer(competition_id=comp_a.id, organizer_id=org_a.id))

            def add_authorized(comp: Competition, org_name: str, excerpt: str) -> None:
                sub = OrganizerSubmission(
                    submitter_user_id=submitter_id,
                    status="approved",
                    approved_competition_id=comp.id,
                    title=comp.title,
                    description="Authorized duplicate browser fixture",
                    organizer_name=org_name,
                    organizer_email="dup-admin@example.test",
                    official_url=f"https://example.test/dup/{comp.id}",
                    registration_url=f"https://example.test/dup/{comp.id}/register",
                    registration_deadline_on=date(2027, 1, 10),
                    event_starts_on=date(2027, 2, 1),
                    event_ends_on=date(2027, 2, 2),
                    format="online",
                    registration_price_status="free",
                )
                db.add(sub)
                db.flush()
                src = CompetitionSource(
                    competition_id=comp.id,
                    source_kind="organizer",
                    organizer_submission_id=sub.id,
                    source_url=f"https://example.test/dup/{comp.id}",
                )
                db.add(src)
                db.flush()
                db.add(
                    FieldEvidence(
                        competition_id=comp.id,
                        source_id=src.id,
                        field_name="title",
                        field_key="",
                        observed_value={"title": comp.title},
                        evidence_excerpt=excerpt,
                        review_state="selected",
                    )
                )

            add_authorized(comp_a, "Alpha  Labs", "Authorized excerpt alpha")
            src_b = CompetitionSource(
                competition_id=comp_b.id,
                source_kind="manual",
                source_url="https://example.test/manual-secret",
            )
            db.add(src_b)
            db.flush()
            db.add(
                FieldEvidence(
                    competition_id=comp_b.id,
                    source_id=src_b.id,
                    field_name="title",
                    field_key="",
                    observed_value={"title": comp_b.title},
                    evidence_excerpt="SHOULD_NOT_APPEAR_IN_BROWSER",
                    review_state="selected",
                )
            )
            add_authorized(comp_c, "Stale Org C", "Authorized excerpt C")
            add_authorized(comp_d, "Stale Org D", "Authorized excerpt D")

            p1_a, p1_b = sorted((comp_a.id, comp_b.id))
            p2_a, p2_b = sorted((comp_c.id, comp_d.id))
            for a_id, b_id, score in ((p1_a, p1_b, "0.950"), (p2_a, p2_b, "0.850")):
                db.add(
                    DuplicateCandidate(
                        competition_a_id=a_id,
                        competition_b_id=b_id,
                        score=Decimal(score),
                        matching_signals={
                            "schema_version": 1,
                            "algorithm_version": ALGORITHM_VERSION,
                            "pair": [a_id, b_id],
                            "priority": "critical",
                            "assessment_complete": True,
                            "incomplete_reasons": [],
                            "signals": [],
                        },
                        algorithm_version=ALGORITHM_VERSION,
                        review_state="pending",
                    )
                )
            db.flush()
            return {
                "pair_primary": {"a_id": p1_a, "b_id": p1_b, "survivor_id": comp_a.id},
                "pair_stale": {"a_id": p2_a, "b_id": p2_b, "advance_id": comp_c.id},
            }

    @app.post("/__e2e/duplicate-advance-revision")
    def duplicate_advance_revision(competition_id: int, x_e2e_key: str = Header(default="")):
        authorize(x_e2e_key)
        from app.competition_coordination import enroll_session

        with Session(engine) as db:
            enroll_session(db)
            revision = db.scalar(
                select(Competition.revision).where(Competition.id == competition_id)
            )
            with canonical_write(db, competition_id, expected_revision=revision) as competition:
                write_canonical_fields(
                    competition, {"description": "Independent concurrent update"}, session=db
                )
            db.commit()
        return {"advanced": True}

    @app.post("/__e2e/duplicate-reset-rate-limits")
    def duplicate_reset_rate_limits(x_e2e_key: str = Header(default="")):
        authorize(x_e2e_key)
        from sqlalchemy import delete

        with Session(engine) as db, db.begin():
            db.execute(delete(AuthRateLimitCounter))
        return {"reset": True}

    @app.post("/__e2e/advance-revision")
    def advance(x_e2e_key: str = Header(default="")):
        authorize(x_e2e_key)
        from app.competition_coordination import enroll_session

        # Represent another legitimate canonical writer, never rebase the request.
        with Session(engine) as db:
            enroll_session(db)
            revision = db.scalar(select(Competition.revision).where(Competition.id == cid))
            with canonical_write(db, cid, expected_revision=revision) as competition:
                write_canonical_fields(
                    competition, {"description": "Updated independently"}, session=db
                )
            db.commit()
        return {"advanced": True}

    return app
