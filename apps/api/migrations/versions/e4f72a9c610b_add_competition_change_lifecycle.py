"""Add publication lifecycle and immutable change-record storage.

Backfill only from is_published; no cancellation/removal is inferred.
Downgrade discards request/audit data and revision history. Cancelled and removed
records are unpublished before old code is restored, avoiding accidental promotion.
"""

import sqlalchemy as sa
from alembic import op

revision = "e4f72a9c610b"
down_revision = "d3a91b6f47c2"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("competitions", sa.Column("publication_state", sa.String(16), nullable=True))
    op.add_column(
        "competitions",
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
    )
    op.execute(
        "UPDATE competitions SET publication_state = CASE WHEN is_published "
        "THEN 'published' ELSE 'unpublished' END"
    )
    op.alter_column(
        "competitions", "publication_state", nullable=False, server_default="unpublished"
    )
    op.create_check_constraint("ck_competitions_revision", "competitions", "revision >= 0")
    op.create_check_constraint(
        "ck_competitions_publication_state",
        "competitions",
        "publication_state IN ('unpublished', 'published', 'cancelled', 'removed')",
    )
    op.create_check_constraint(
        "ck_competitions_publication_compatibility",
        "competitions",
        "is_published = (publication_state IN ('published', 'cancelled'))",
    )
    op.execute(
        "CREATE TABLE competition_change_requests ( id UUID NOT NULL, competition_id "
        "BIGINT NOT NULL, requester_user_id UUID NOT NULL, requester_kind VARCHAR(8) NOT "
        "NULL, originating_submission_id BIGINT, schema_version INTEGER DEFAULT '1' NOT "
        "NULL, action VARCHAR(8) NOT NULL, status VARCHAR(16) DEFAULT 'pending' NOT NULL, "
        "base_revision BIGINT NOT NULL, base_values JSONB NOT NULL, changes JSONB NOT "
        "NULL, reason TEXT NOT NULL, consent_snapshot JSONB, created_at TIMESTAMP WITH "
        "TIME ZONE DEFAULT now() NOT NULL, PRIMARY KEY (id), CONSTRAINT "
        "uq_change_request_competition UNIQUE (id, competition_id), CONSTRAINT "
        "ck_change_request_version CHECK (schema_version = 1), CONSTRAINT "
        "ck_change_request_revision CHECK (base_revision >= 0), CONSTRAINT "
        "ck_change_request_action CHECK (action IN ('correct', 'cancel', 'remove', "
        "'restore')), CONSTRAINT ck_change_request_status CHECK (status IN ('pending', "
        "'under_review', 'withdrawn', 'rejected', 'applied')), CONSTRAINT "
        "ck_change_request_requester_kind CHECK (requester_kind IN ('owner', 'admin')), "
        "CONSTRAINT ck_change_request_origin CHECK ((requester_kind = 'admin' AND "
        "originating_submission_id IS NULL AND consent_snapshot IS NULL) OR "
        "(requester_kind = 'owner' AND originating_submission_id IS NOT NULL AND (action "
        "IN ('cancel', 'remove') OR consent_snapshot IS NOT NULL))), CONSTRAINT "
        "ck_change_request_changes CHECK (jsonb_typeof(changes) = 'object' AND "
        "octet_length(changes::text) <= 65536), CONSTRAINT ck_change_request_base_values "
        "CHECK (jsonb_typeof(base_values) = 'object' AND octet_length(base_values::text) "
        "<= 65536), CONSTRAINT ck_change_request_consent CHECK (consent_snapshot IS NULL "
        "OR jsonb_typeof(consent_snapshot) = 'object'), CONSTRAINT "
        "ck_change_request_reason CHECK (length(trim(reason)) BETWEEN 1 AND 2000), "
        "FOREIGN KEY(competition_id) REFERENCES competitions (id) ON DELETE RESTRICT, "
        "FOREIGN KEY(requester_user_id) REFERENCES users (id) ON DELETE RESTRICT, FOREIGN "
        "KEY(originating_submission_id) REFERENCES organizer_submissions (id) ON DELETE "
        "RESTRICT )"
    )
    op.execute(
        "CREATE INDEX ix_change_requests_competition ON competition_change_requests "
        "(competition_id, created_at)"
    )
    op.execute(
        "CREATE INDEX ix_change_requests_queue ON competition_change_requests (status, created_at)"
    )
    op.execute(
        "CREATE INDEX ix_change_requests_requester ON competition_change_requests "
        "(requester_user_id, created_at)"
    )
    op.execute(
        "CREATE TABLE competition_change_events ( id UUID NOT NULL, request_id UUID NOT "
        "NULL, competition_id BIGINT NOT NULL, actor_user_id UUID NOT NULL, actor_kind "
        "VARCHAR(8) NOT NULL, previous_status VARCHAR(16), new_status VARCHAR(16) NOT "
        "NULL, reason TEXT NOT NULL, before_revision BIGINT, after_revision BIGINT, "
        "before_values JSONB, after_values JSONB, created_at TIMESTAMP WITH TIME ZONE "
        "DEFAULT now() NOT NULL, PRIMARY KEY (id), CONSTRAINT "
        "fk_change_event_request_competition FOREIGN KEY(request_id, competition_id) "
        "REFERENCES competition_change_requests (id, competition_id) ON DELETE RESTRICT, "
        "CONSTRAINT ck_change_event_transition CHECK ((previous_status IS NULL AND "
        "new_status = 'pending') OR (previous_status IS NOT NULL AND previous_status = "
        "'pending' AND new_status IN ('under_review', 'withdrawn')) OR (previous_status "
        "IS NOT NULL AND previous_status = 'under_review' AND new_status IN ('withdrawn', "
        "'rejected', 'applied'))), CONSTRAINT ck_change_event_actor CHECK (actor_kind IN "
        "('owner', 'admin') AND (new_status IN ('pending', 'withdrawn') OR actor_kind = "
        "'admin')), CONSTRAINT ck_change_event_revisions CHECK ((new_status = 'applied' "
        "AND before_revision IS NOT NULL AND after_revision IS NOT NULL AND "
        "before_revision >= 0 AND after_revision = before_revision + 1 AND before_values "
        "IS NOT NULL AND after_values IS NOT NULL) OR (new_status <> 'applied' AND "
        "before_revision IS NULL AND after_revision IS NULL AND before_values IS NULL AND "
        "after_values IS NULL)), CONSTRAINT ck_change_event_reason CHECK "
        "(length(trim(reason)) BETWEEN 1 AND 2000), CONSTRAINT ck_change_event_snapshots "
        "CHECK (before_values IS NULL OR (jsonb_typeof(before_values) = 'object' AND "
        "jsonb_typeof(after_values) = 'object')), FOREIGN KEY(actor_user_id) REFERENCES "
        "users (id) ON DELETE RESTRICT )"
    )
    op.execute(
        "CREATE INDEX ix_change_events_request ON competition_change_events (request_id, "
        "created_at)"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_change_events_applied_request ON "
        "competition_change_events (request_id) WHERE new_status = 'applied'"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_change_events_applied_revision ON "
        "competition_change_events (competition_id, after_revision) WHERE new_status = "
        "'applied'"
    )


def downgrade():
    op.execute(
        "UPDATE competitions SET is_published = false, publication_state = 'unpublished' "
        "WHERE publication_state IN ('cancelled', 'removed')"
    )
    op.drop_table("competition_change_events")
    op.drop_table("competition_change_requests")
    for name in (
        "ck_competitions_publication_compatibility",
        "ck_competitions_publication_state",
        "ck_competitions_revision",
    ):
        op.drop_constraint(name, "competitions", type_="check")
    op.drop_column("competitions", "revision")
    op.drop_column("competitions", "publication_state")
