"""Add durable duplicate decisions and reversible redirect metadata.

Downgrade refuses if decision history or redirects exist so audit data is never
silently discarded.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a619d34e7b20"
down_revision = "f5a83b0d721c"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("competitions", sa.Column("duplicate_of_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        "fk_competitions_duplicate_of",
        "competitions",
        "competitions",
        ["duplicate_of_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "ck_competitions_no_self_redirect",
        "competitions",
        "duplicate_of_id IS NULL OR duplicate_of_id <> id",
    )
    # The prior migration created these unnamed FKs; PostgreSQL assigns these
    # deterministic names. Replace CASCADE with RESTRICT so source candidates
    # and their decision history cannot disappear through competition deletion.
    op.drop_constraint(
        "duplicate_candidates_competition_a_id_fkey", "duplicate_candidates", type_="foreignkey"
    )
    op.drop_constraint(
        "duplicate_candidates_competition_b_id_fkey", "duplicate_candidates", type_="foreignkey"
    )
    op.create_foreign_key(
        "fk_duplicate_candidates_competition_a",
        "duplicate_candidates",
        "competitions",
        ["competition_a_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_duplicate_candidates_competition_b",
        "duplicate_candidates",
        "competitions",
        ["competition_b_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_table(
        "duplicate_decision_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("candidate_a_id", sa.BigInteger(), nullable=False),
        sa.Column("candidate_b_id", sa.BigInteger(), nullable=False),
        sa.Column("competition_a_id", sa.BigInteger(), nullable=False),
        sa.Column("competition_b_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "administrator_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("expected_a_revision", sa.BigInteger(), nullable=False),
        sa.Column("expected_b_revision", sa.BigInteger(), nullable=False),
        sa.Column("resulting_a_revision", sa.BigInteger(), nullable=False),
        sa.Column("resulting_b_revision", sa.BigInteger(), nullable=False),
        sa.Column(
            "consolidation_event_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("duplicate_decision_events.id", ondelete="RESTRICT"),
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "action IN ('confirmed_same','confirmed_distinct','consolidated','reversed')",
            name="ck_duplicate_decision_action",
        ),
        sa.CheckConstraint(
            "length(trim(reason)) BETWEEN 1 AND 2000", name="ck_duplicate_decision_reason"
        ),
        sa.CheckConstraint(
            "expected_a_revision >= 0 AND expected_b_revision >= 0",
            name="ck_duplicate_decision_expected_revisions",
        ),
        sa.CheckConstraint(
            "resulting_a_revision = expected_a_revision + 1 AND "
            "resulting_b_revision = expected_b_revision + 1",
            name="ck_duplicate_decision_result_revisions",
        ),
        sa.CheckConstraint(
            "candidate_a_id = competition_a_id AND candidate_b_id = competition_b_id",
            name="ck_duplicate_decision_candidate_competition_pair",
        ),
        sa.CheckConstraint(
            "(action = 'reversed' AND consolidation_event_id IS NOT NULL) OR "
            "(action <> 'reversed' AND consolidation_event_id IS NULL)",
            name="ck_duplicate_decision_consolidation_reference",
        ),
        sa.ForeignKeyConstraint(
            ["candidate_a_id", "candidate_b_id"],
            ["duplicate_candidates.competition_a_id", "duplicate_candidates.competition_b_id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["competition_a_id"], ["competitions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["competition_b_id"], ["competitions.id"], ondelete="RESTRICT"),
    )
    op.create_index(
        "ix_duplicate_decision_pair_created",
        "duplicate_decision_events",
        ["candidate_a_id", "candidate_b_id", "created_at"],
    )
    op.create_index(
        "uq_duplicate_decision_pair_consolidated",
        "duplicate_decision_events",
        ["candidate_a_id", "candidate_b_id"],
        unique=True,
        postgresql_where=sa.text("action IN ('confirmed_same', 'consolidated')"),
    )
    op.create_index(
        "uq_duplicate_decision_reversed_consolidation",
        "duplicate_decision_events",
        ["consolidation_event_id"],
        unique=True,
        postgresql_where=sa.text("action = 'reversed'"),
    )
    op.execute(
        "CREATE FUNCTION fynd_reject_duplicate_decision_mutation() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ BEGIN "
        "RAISE EXCEPTION 'duplicate decision history is append-only'; END; $$"
    )
    op.execute(
        "CREATE TRIGGER trg_duplicate_decision_events_append_only BEFORE UPDATE OR DELETE "
        "ON duplicate_decision_events FOR EACH ROW "
        "EXECUTE FUNCTION fynd_reject_duplicate_decision_mutation()"
    )


def downgrade():
    bind = op.get_bind()
    if bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM duplicate_decision_events) OR "
            "EXISTS (SELECT 1 FROM competitions WHERE duplicate_of_id IS NOT NULL)"
        )
    ).scalar():
        raise RuntimeError(
            "duplicate decision history or redirects exist; refusing destructive downgrade"
        )
    op.drop_index("ix_duplicate_decision_pair_created", table_name="duplicate_decision_events")
    op.drop_index("uq_duplicate_decision_pair_consolidated", table_name="duplicate_decision_events")
    op.drop_index(
        "uq_duplicate_decision_reversed_consolidation", table_name="duplicate_decision_events"
    )
    op.execute(
        "DROP TRIGGER trg_duplicate_decision_events_append_only ON duplicate_decision_events"
    )
    op.execute("DROP FUNCTION fynd_reject_duplicate_decision_mutation()")
    op.drop_table("duplicate_decision_events")
    op.drop_constraint(
        "fk_duplicate_candidates_competition_a", "duplicate_candidates", type_="foreignkey"
    )
    op.drop_constraint(
        "fk_duplicate_candidates_competition_b", "duplicate_candidates", type_="foreignkey"
    )
    op.create_foreign_key(
        "duplicate_candidates_competition_a_id_fkey",
        "duplicate_candidates",
        "competitions",
        ["competition_a_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "duplicate_candidates_competition_b_id_fkey",
        "duplicate_candidates",
        "competitions",
        ["competition_b_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_constraint("ck_competitions_no_self_redirect", "competitions", type_="check")
    op.drop_constraint("fk_competitions_duplicate_of", "competitions", type_="foreignkey")
    op.drop_column("competitions", "duplicate_of_id")
