"""Real PostgreSQL tests for FYND Phase 2 Duplicate Detection v1."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from integration_database_guard import guard_isolated_postgres_integration_tests
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.auth.models import User
from app.competition_coordination import enroll_session
from app.competition_mutations import (
    CanonicalMutationError,
    add_organizer_link,
    canonical_write,
    write_canonical_fields,
)
from app.database import engine
from app.duplicate_detection.assessment import PolicyContext
from app.duplicate_detection.core import ALGORITHM_VERSION, Priority
from app.duplicate_detection.epochs import GLOBAL_REGISTRY_KEY, activate_epoch
from app.duplicate_detection.generation import CandidateProposal, upsert_pending_candidate
from app.models import (
    Competition,
    CompetitionChangeEvent,
    CompetitionChangeRequest,
    CompetitionSource,
    DuplicateAssessmentChange,
    DuplicateAuthorizationEpoch,
    DuplicateCandidate,
    FieldEvidence,
    Organizer,
    OrganizerSubmission,
    ParticipationRecord,
    SavedCompetition,
)
from app.review import duplicates
from app.review import service as review_service

pytestmark = pytest.mark.integration
guard_isolated_postgres_integration_tests()


def _make_admin(db: Session) -> User:
    admin = User(id=uuid4(), email=f"admin-{uuid4()}@example.test", is_admin=True, is_active=True)
    db.add(admin)
    db.flush()
    return admin


def _make_pair(db: Session) -> tuple[Competition, Competition, DuplicateCandidate]:
    a = Competition(title="AI Hackathon 2026", is_published=True, publication_state="published")
    b = Competition(title="AI Hackathon 2026", is_published=True, publication_state="published")
    db.add_all([a, b])
    db.flush()
    a_id, b_id = sorted((a.id, b.id))
    pair = DuplicateCandidate(
        competition_a_id=a_id,
        competition_b_id=b_id,
        score=Decimal("0.700"),
        matching_signals={
            "schema_version": 1,
            "algorithm_version": ALGORITHM_VERSION,
            "pair": [a_id, b_id],
            "priority": "high",
            "assessment_complete": True,
            "incomplete_reasons": [],
            "signals": [],
        },
        algorithm_version=ALGORITHM_VERSION,
        review_state="pending",
    )
    db.add(pair)
    db.flush()
    return db.get(Competition, a_id), db.get(Competition, b_id), pair


def _ok_policy(eval_time: datetime | None = None) -> PolicyContext:
    return PolicyContext(eval_time=eval_time or datetime.now(UTC), registry=None, unavailable=False)


def test_schema_blocks_new_legacy_null_event_and_enforces_xor():
    with Session(engine, expire_on_commit=False) as db:
        admin = _make_admin(db)
        a, b, _pair = _make_pair(db)
        db.commit()

        # Critical P2-0A fix: CHECK (event_schema_version IS NOT NULL AND = 1) NOT VALID
        with pytest.raises(IntegrityError):
            db.execute(
                text(
                    "INSERT INTO duplicate_decision_events "
                    "(id, candidate_a_id, candidate_b_id, competition_a_id, competition_b_id, "
                    "administrator_id, action, reason, expected_a_revision, expected_b_revision, "
                    "resulting_a_revision, resulting_b_revision, event_schema_version) "
                    "VALUES (:id, :a, :b, :a, :b, :adm, 'confirmed_same', 'legacy attempt', "
                    "0, 0, 1, 1, NULL)"
                ),
                {"id": uuid4(), "a": a.id, "b": b.id, "adm": admin.id},
            )
            db.flush()
        db.rollback()

        # DuplicateAssessmentChange XOR subject check rejects both-null.
        with pytest.raises(IntegrityError):
            db.add(
                DuplicateAssessmentChange(
                    new_version=1,
                    reason_code="bad_subject",
                    provenance={},
                )
            )
            db.flush()
        db.rollback()

        # Sentinel check rejects canonical_change with __source__.
        with pytest.raises(IntegrityError):
            db.add(
                DuplicateAuthorizationEpoch(
                    authority_kind="canonical_change",
                    authority_id="evt-1",
                    field_name="__source__",
                    revision=1,
                    policy_basis={},
                    policy_digest="0" * 64,
                )
            )
            db.flush()
        db.rollback()


def test_material_writer_assessment_revision_and_last_observed_at():
    with Session(engine, expire_on_commit=False) as db:
        admin = _make_admin(db)
        a = Competition(title="Initial Title", is_published=False, publication_state="unpublished")
        db.add(a)
        db.flush()
        source = CompetitionSource(
            competition_id=a.id,
            source_kind="manual",
            source_url="https://example.org/event",
        )
        db.add(source)
        db.flush()
        ev = FieldEvidence(
            competition_id=a.id,
            source_id=source.id,
            field_name="title",
            field_key="",
            observed_value={"title": "Candidate Title"},
            review_state="candidate",
        )
        db.add(ev)
        db.commit()
        a_id, source_id, ev_id = a.id, source.id, ev.id

    # A -> B -> A increments assessment_revision on every transition.
    with Session(engine) as db:
        enroll_session(db)
        with canonical_write(db, a_id, expected_revision=0) as comp:
            write_canonical_fields(comp, {"title": "Changed Title"}, session=db)
        db.commit()
    with Session(engine) as db:
        enroll_session(db)
        with canonical_write(db, a_id, expected_revision=1) as comp:
            write_canonical_fields(comp, {"title": "Initial Title"}, session=db)
        db.commit()
    with Session(engine) as db:
        refreshed = db.get(Competition, a_id)
        assert refreshed.revision == 2
        assert refreshed.assessment_revision == 2

    # Direct caller edit to assessment_revision is rejected.
    with Session(engine) as db:
        enroll_session(db)
        with pytest.raises(CanonicalMutationError):
            with canonical_write(db, a_id, expected_revision=2) as comp:
                comp.assessment_revision = 99
        db.rollback()

    # reject_evidence() bumps assessment_revision once for material fields.
    with Session(engine) as db:
        enroll_session(db)
        review_service.reject_evidence(db, ev_id, reviewer=admin)
        db.commit()
    with Session(engine) as db:
        assert db.get(Competition, a_id).assessment_revision == 3

    # last_observed_at-only update on CompetitionSource does NOT bump assessment_revision.
    with Session(engine) as db:
        src = db.get(CompetitionSource, source_id)
        src.last_observed_at = datetime.now(UTC)
        db.flush()
        db.commit()
    with Session(engine) as db:
        assert db.get(Competition, a_id).assessment_revision == 3


def test_classify_consolidate_multi_cycle_reverse_and_user_data_preserved():
    with Session(engine, expire_on_commit=False) as db:
        admin = _make_admin(db)
        student = User(id=uuid4(), email=f"student-{uuid4()}@example.test", is_active=True)
        db.add(student)
        a, b, _pair = _make_pair(db)
        d = Competition(title="Independent D", is_published=True, publication_state="published")
        db.add(d)
        db.flush()
        db.add_all(
            [
                SavedCompetition(user_id=student.id, competition_id=a.id),
                SavedCompetition(user_id=student.id, competition_id=b.id),
                ParticipationRecord(
                    user_id=student.id, competition_id=a.id, status="considering", revision=0
                ),
                ParticipationRecord(
                    user_id=student.id, competition_id=b.id, status="preparing", revision=0
                ),
            ]
        )
        db.commit()
        a_id, b_id, d_id, student_id = a.id, b.id, d.id, student.id

    policy = _ok_policy()
    with Session(engine) as db:
        detail = duplicates.candidate_detail(db, a_id=a_id, b_id=b_id, policy=policy)
        digest = detail["assessment"]["assessment_digest"]
        assert detail["candidate"]["lifecycle_status"] == "pending"

    # Classify same (NO redirect, NO competition revision increment).
    with Session(engine) as db:
        cls_event = duplicates.classify(
            db,
            a_id=a_id,
            b_id=b_id,
            admin=admin,
            action="classified_same",
            reason="Same event occurrence verified",
            expected_a=0,
            expected_b=0,
            expected_review_revision=0,
            expected_classification_event_id=None,
            assessment_digest=digest,
            policy=policy,
        )
        db.commit()
        cls_id = cls_event.id

    with Session(engine) as db:
        assert db.get(Competition, a_id).revision == 0
        assert db.get(Competition, b_id).revision == 0
        assert db.get(Competition, a_id).duplicate_of_id is None
        assert db.get(Competition, b_id).duplicate_of_id is None
        detail = duplicates.candidate_detail(db, a_id=a_id, b_id=b_id, policy=policy)
        assert detail["candidate"]["lifecycle_status"] == "classified_same"
        token_a = detail["consolidation_impacts"][str(a_id)]["token"]
        assert token_a.startswith("dup-impact-v1:")

    # Consolidate B -> A.
    with Session(engine) as db:
        consol_1 = duplicates.consolidate(
            db,
            a_id=a_id,
            b_id=b_id,
            admin=admin,
            survivor_id=a_id,
            reason="Keep A as canonical survivor",
            expected_a=0,
            expected_b=0,
            expected_review_revision=1,
            classification_event_id=cls_id,
            impact_token=token_a,
            policy=policy,
        )
        db.commit()
        consol_1_id = consol_1.id

    # Independent redirect D -> A must NOT block reversing B -> A.
    with Session(engine) as db:
        enroll_session(db)
        with canonical_write(db, d_id, expected_revision=0) as comp_d:
            write_canonical_fields(comp_d, {"duplicate_of_id": a_id}, session=db)
        db.commit()

    with Session(engine) as db:
        detail = duplicates.candidate_detail(db, a_id=a_id, b_id=b_id, policy=policy)
        entry = next(h for h in detail["history"] if h["id"] == str(consol_1_id))
        assert entry["can_reverse"] is True
        rev_token = entry["reversal_impact_token"]
        rev_rev = detail["candidate"]["review_revision"]
        rev_a = db.get(Competition, a_id).revision
        rev_b = db.get(Competition, b_id).revision

    with Session(engine) as db:
        duplicates.reverse(
            db,
            event_id=consol_1_id,
            admin=admin,
            reason="Undo first consolidation",
            expected_a=rev_a,
            expected_b=rev_b,
            expected_review_revision=rev_rev,
            impact_token=rev_token,
        )
        db.commit()

    with Session(engine) as db:
        assert db.get(Competition, b_id).duplicate_of_id is None
        assert db.get(Competition, d_id).duplicate_of_id == a_id  # D -> A untouched.
        assert db.get(DuplicateCandidate, (a_id, b_id)).review_state == "reversed"
        assert db.get(DuplicateCandidate, (a_id, b_id)).current_classification_event_id is None
        assert db.get(DuplicateCandidate, (a_id, b_id)).active_consolidation_event_id is None
        assert len(
            db.scalars(select(SavedCompetition).where(SavedCompetition.user_id == student_id)).all()
        ) == 2
        assert len(
            db.scalars(
                select(ParticipationRecord).where(ParticipationRecord.user_id == student_id)
            ).all()
        ) == 2


def test_sentinel_epoch_revoke_and_restore_invalidates_classification():
    with Session(engine, expire_on_commit=False) as db:
        admin = _make_admin(db)
        a, b, _pair = _make_pair(db)
        db.commit()
        a_id, b_id = a.id, b.id

    with Session(engine) as db:
        enroll_session(db)
        activate_epoch(
            db,
            authority_kind=GLOBAL_REGISTRY_KEY[0],
            authority_id=GLOBAL_REGISTRY_KEY[1],
            field_name=GLOBAL_REGISTRY_KEY[2],
            policy_basis={"manifest": "v1"},
            valid_until=datetime.now(UTC) + timedelta(days=30),
            reason_code="policy_activated",
            actor_user_id=admin.id,
        )
        activate_epoch(
            db,
            authority_kind="registry",
            authority_id="test-src",
            field_name="__source__",
            policy_basis={"allowed": True},
            valid_until=datetime.now(UTC) + timedelta(days=30),
            reason_code="source_activated",
            actor_user_id=admin.id,
        )
        db.commit()

    policy = _ok_policy()
    with Session(engine) as db:
        detail = duplicates.candidate_detail(db, a_id=a_id, b_id=b_id, policy=policy)
        digest = detail["assessment"]["assessment_digest"]

    with Session(engine) as db:
        cls_event = duplicates.classify(
            db,
            a_id=a_id,
            b_id=b_id,
            admin=admin,
            action="classified_same",
            reason="Verified same",
            expected_a=0,
            expected_b=0,
            expected_review_revision=0,
            expected_classification_event_id=None,
            assessment_digest=digest,
            policy=policy,
        )
        db.commit()
        cls_id = cls_event.id

    # Revoke then restore identical policy_basis on __registry__ sentinel.
    with Session(engine) as db:
        enroll_session(db)
        activate_epoch(
            db,
            authority_kind=GLOBAL_REGISTRY_KEY[0],
            authority_id=GLOBAL_REGISTRY_KEY[1],
            field_name=GLOBAL_REGISTRY_KEY[2],
            policy_basis={"manifest": "revoked"},
            valid_until=None,
            reason_code="policy_revoked",
            actor_user_id=admin.id,
        )
        activate_epoch(
            db,
            authority_kind=GLOBAL_REGISTRY_KEY[0],
            authority_id=GLOBAL_REGISTRY_KEY[1],
            field_name=GLOBAL_REGISTRY_KEY[2],
            policy_basis={"manifest": "v1"},
            valid_until=datetime.now(UTC) + timedelta(days=30),
            reason_code="policy_restored",
            actor_user_id=admin.id,
        )
        db.commit()

    with Session(engine) as db:
        detail = duplicates.candidate_detail(db, a_id=a_id, b_id=b_id, policy=policy)
        assert detail["candidate"]["current_classification_event_id"] == str(cls_id)
        assert detail["candidate"]["classification_valid"] is False
        assert "authorization_changed" in detail["candidate"]["stale_reasons"]
        assert detail["candidate"]["lifecycle_status"] == "stale_classification"
        assert detail["consolidation_impacts"] == {}


def test_multi_organizer_unattributed_stays_unknown_and_generation_respects_reviewed():
    with Session(engine, expire_on_commit=False) as db:
        a, b, _pair = _make_pair(db)
        org1 = Organizer(name="Org One")
        org2 = Organizer(name="Org Two")
        db.add_all([org1, org2])
        db.commit()
        a_id, b_id, org1_id, org2_id = a.id, b.id, org1.id, org2.id

    with Session(engine) as db:
        enroll_session(db)
        with canonical_write(db, a_id, expected_revision=0) as comp:
            add_organizer_link(db, comp, org1_id)
            add_organizer_link(db, comp, org2_id)
        db.commit()

    with Session(engine) as db:
        detail = duplicates.candidate_detail(db, a_id=a_id, b_id=b_id, policy=_ok_policy())
        orgs = detail["competitions"][0]["organizers"]
        assert len(orgs) == 2
        assert all(not o["authorized"] and o["attribution"] == "unknown" for o in orgs)

        # Guarded generation is disabled by default.
        env = {
            "schema_version": 1,
            "algorithm_version": ALGORITHM_VERSION,
            "pair": [a_id, b_id],
            "priority": "high",
            "assessment_complete": True,
            "incomplete_reasons": [],
            "signals": [],
        }
        proposal = CandidateProposal(a_id, b_id, Priority.HIGH, env)
        assert upsert_pending_candidate(db, proposal) == "disabled"
        db.rollback()

    with Session(engine) as db:
        enroll_session(db)
        with db.begin_nested():
            assert upsert_pending_candidate(db, proposal, enabled=True) == "unchanged"
        db.rollback()

    # Append-only trigger on duplicate_assessment_changes rejects UPDATE/DELETE.
    with Session(engine) as db:
        change = db.scalar(select(DuplicateAssessmentChange).limit(1))
        assert change is not None
        with pytest.raises(DBAPIError):
            db.execute(
                text(
                    "UPDATE duplicate_assessment_changes SET reason_code = 'mutated' "
                    "WHERE id = :id"
                ),
                {"id": change.id},
            )
            db.flush()
        db.rollback()


def _make_submission(
    db: Session,
    user: User,
    *,
    competition_id: int | None,
    organizer_name: str,
    status: str = "approved",
) -> OrganizerSubmission:
    sub = OrganizerSubmission(
        submitter_user_id=user.id,
        status=status,
        approved_competition_id=competition_id,
        title="Submission Event",
        description="Submitted with permission",
        organizer_name=organizer_name,
        organizer_email=user.email,
        official_url="https://example.test/event",
        registration_url="https://example.test/register",
        registration_deadline_on=date(2027, 1, 10),
        event_starts_on=date(2027, 2, 1),
        event_ends_on=date(2027, 2, 2),
        format="online",
        registration_price_status="free",
    )
    db.add(sub)
    db.flush()
    return sub


def test_queue_title_redaction_matches_detail_authorization():
    with Session(engine, expire_on_commit=False) as db:
        admin = _make_admin(db)
        a = Competition(
            title="Authorized Sub Title", is_published=True, publication_state="published"
        )
        b = Competition(
            title="Secret Manual Title", is_published=True, publication_state="published"
        )
        c = Competition(
            title="Unattributed Title", is_published=True, publication_state="published"
        )
        d = Competition(
            title="Changed Event Title", is_published=True, publication_state="published"
        )
        db.add_all([a, b, c, d])
        db.flush()
        pair1_ids = tuple(sorted((a.id, b.id)))
        pair2_ids = tuple(sorted((c.id, d.id)))
        for p_a, p_b, score in ((*pair1_ids, Decimal("0.900")), (*pair2_ids, Decimal("0.800"))):
            db.add(
                DuplicateCandidate(
                    competition_a_id=p_a,
                    competition_b_id=p_b,
                    score=score,
                    matching_signals={
                        "schema_version": 1,
                        "algorithm_version": ALGORITHM_VERSION,
                        "pair": [p_a, p_b],
                        "priority": "critical",
                        "assessment_complete": True,
                        "incomplete_reasons": [],
                        "signals": [],
                    },
                    algorithm_version=ALGORITHM_VERSION,
                    review_state="pending",
                )
            )
        sub = _make_submission(
            db, admin, competition_id=a.id, organizer_name="Authorized Organizer"
        )
        src_a = CompetitionSource(
            competition_id=a.id,
            source_kind="organizer",
            organizer_submission_id=sub.id,
            source_url="https://example.test/authorized",
        )
        src_b = CompetitionSource(
            competition_id=b.id,
            source_kind="manual",
            source_url="https://example.test/manual",
        )
        db.add_all([src_a, src_b])
        db.flush()
        db.add_all(
            [
                FieldEvidence(
                    competition_id=a.id,
                    source_id=src_a.id,
                    field_name="title",
                    field_key="",
                    observed_value={"title": a.title},
                    review_state="selected",
                ),
                FieldEvidence(
                    competition_id=b.id,
                    source_id=src_b.id,
                    field_name="title",
                    field_key="",
                    observed_value={"title": b.title},
                    review_state="selected",
                ),
            ]
        )
        req = CompetitionChangeRequest(
            competition_id=d.id,
            requester_user_id=admin.id,
            requester_kind="admin",
            action="correct",
            status="applied",
            reason="Verified title change",
            base_revision=0,
            base_values={"title": "Old Title"},
            changes={"title": d.title},
        )
        db.add(req)
        db.flush()
        db.add(
            CompetitionChangeEvent(
                request_id=req.id,
                competition_id=d.id,
                actor_user_id=admin.id,
                actor_kind="admin",
                previous_status="under_review",
                new_status="applied",
                reason="Approved",
                before_revision=0,
                after_revision=1,
                before_values={"title": "Old Title"},
                after_values={"title": d.title},
            )
        )
        db.commit()
        a_id, b_id, c_id, d_id = a.id, b.id, c.id, d.id

    policy = _ok_policy()
    with Session(engine) as db:
        queue = duplicates.pending_candidates(db, limit=50, offset=0, policy=policy)["items"]
        by_pair = {(row["competition_a_id"], row["competition_b_id"]): row for row in queue}

        row1 = by_pair[pair1_ids]
        detail1 = duplicates.candidate_detail(
            db, a_id=pair1_ids[0], b_id=pair1_ids[1], policy=policy
        )
        t_a_key, t_b_key = ("a", "b") if pair1_ids == (a_id, b_id) else ("b", "a")
        assert row1[f"title_{t_a_key}"] == "Authorized Sub Title"
        assert row1[f"title_{t_a_key}_redacted"] is False
        assert row1[f"title_{t_a_key}_reason"] is None
        assert row1[f"title_{t_b_key}"] is None
        assert row1[f"title_{t_b_key}_redacted"] is True
        assert row1[f"title_{t_b_key}_reason"] == "current_authorization_denied"
        assert "Secret Manual Title" not in repr(row1)
        detail1_map = {comp["id"]: comp["fields"]["title"] for comp in detail1["competitions"]}
        assert detail1_map[a_id] == "Authorized Sub Title"
        assert detail1_map[b_id] == {"redacted": True, "reason": "current_authorization_denied"}

        row2 = by_pair[pair2_ids]
        t_c_key, t_d_key = ("a", "b") if pair2_ids == (c_id, d_id) else ("b", "a")
        assert row2[f"title_{t_c_key}"] is None
        assert row2[f"title_{t_c_key}_redacted"] is True
        assert row2[f"title_{t_c_key}_reason"] == "provenance_unresolved"
        assert "Unattributed Title" not in repr(row2)
        assert row2[f"title_{t_d_key}"] == "Changed Event Title"
        assert row2[f"title_{t_d_key}_redacted"] is False


def test_organizer_attribution_requires_normalized_name_match():
    with Session(engine, expire_on_commit=False) as db:
        admin = _make_admin(db)
        c_match, c_mismatch, _ = _make_pair(db)
        c_multi, c_unapproved, _ = _make_pair(db)
        org_match = Organizer(name="Ａｃｍｅ  Labs")
        org_mismatch = Organizer(name="Renamed Org")
        org_multi = Organizer(name="Shared Org")
        org_pending = Organizer(name="Pending Org")
        db.add_all([org_match, org_mismatch, org_multi, org_pending])
        db.flush()
        _make_submission(db, admin, competition_id=c_match.id, organizer_name="acme labs")
        _make_submission(
            db, admin, competition_id=c_mismatch.id, organizer_name="Original Submitter Org"
        )
        _make_submission(db, admin, competition_id=c_multi.id, organizer_name="Shared Org")
        _make_submission(db, admin, competition_id=c_multi.id, organizer_name="Shared Org")
        _make_submission(
            db,
            admin,
            competition_id=c_unapproved.id,
            organizer_name="Pending Org",
            status="pending",
        )
        db.commit()
        ids = (
            c_match.id,
            c_mismatch.id,
            c_multi.id,
            c_unapproved.id,
            org_match.id,
            org_mismatch.id,
            org_multi.id,
            org_pending.id,
        )

    c_match_id, c_mismatch_id, c_multi_id, c_pending_id, o1, o2, o3, o4 = ids
    for cid, oid in (
        (c_match_id, o1),
        (c_mismatch_id, o2),
        (c_multi_id, o3),
        (c_pending_id, o4),
    ):
        with Session(engine) as db:
            enroll_session(db)
            with canonical_write(db, cid, expected_revision=0) as comp:
                add_organizer_link(db, comp, oid)
            db.commit()

    policy = _ok_policy()
    with Session(engine) as db:
        d1 = duplicates.candidate_detail(db, a_id=c_match_id, b_id=c_mismatch_id, policy=policy)
        orgs1 = {comp["id"]: comp["organizers"] for comp in d1["competitions"]}
        assert orgs1[c_match_id] == [
            {
                "organizer_id": o1,
                "name": "Ａｃｍｅ  Labs",
                "attribution": "approved_submission",
                "authorized": True,
            }
        ]
        assert orgs1[c_mismatch_id][0]["authorized"] is False
        assert orgs1[c_mismatch_id][0]["attribution"] == "unknown"
        assert orgs1[c_mismatch_id][0]["name"] is None

        d2 = duplicates.candidate_detail(db, a_id=c_multi_id, b_id=c_pending_id, policy=policy)
        orgs2 = {comp["id"]: comp["organizers"] for comp in d2["competitions"]}
        assert orgs2[c_multi_id][0]["authorized"] is False
        assert orgs2[c_multi_id][0]["attribution"] == "unknown"
        assert orgs2[c_pending_id][0]["authorized"] is False
        assert orgs2[c_pending_id][0]["attribution"] == "unknown"


def test_downgrade_refuses_destructive_rollback_when_v1_data_exists():
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    with Session(engine) as db:
        path = (
            Path(__file__).resolve().parents[1]
            / "migrations/versions/e7a41d8c2b93_duplicate_detection_v1.py"
        )
        spec = importlib.util.spec_from_file_location("dup_v1_migration", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.op = Operations(MigrationContext.configure(db.connection()))
        with pytest.raises(DBAPIError, match="Refusing destructive downgrade"):
            module.downgrade()
        db.rollback()
