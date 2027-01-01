"""Add duplicate detection v1 schema, epochs, change log, and versioned decision events.

Revision ID: e7a41d8c2b93
Revises: c2f47a91d650
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e7a41d8c2b93"
down_revision = "c2f47a91d650"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "competitions",
        sa.Column("assessment_revision", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.create_check_constraint(
        "ck_competitions_assessment_revision",
        "competitions",
        "assessment_revision >= 0",
    )

    op.create_table(
        "duplicate_authorization_epochs",
        sa.Column("authority_kind", sa.String(24), nullable=False),
        sa.Column("authority_id", sa.Text(), nullable=False),
        sa.Column("field_name", sa.Text(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("policy_basis", postgresql.JSONB(), nullable=False),
        sa.Column("policy_digest", sa.String(64), nullable=False),
        sa.Column("valid_until", sa.DateTime(timezone=True)),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("authority_kind", "authority_id", "field_name"),
        sa.CheckConstraint(
            "authority_kind IN ('registry', 'approved_submission', 'canonical_change')",
            name="ck_dup_auth_epoch_kind",
        ),
        sa.CheckConstraint("length(trim(authority_id)) > 0", name="ck_dup_auth_epoch_id"),
        sa.CheckConstraint("length(trim(field_name)) > 0", name="ck_dup_auth_epoch_field"),
        sa.CheckConstraint("revision >= 0", name="ck_dup_auth_epoch_revision"),
        sa.CheckConstraint(
            "jsonb_typeof(policy_basis) = 'object'",
            name="ck_dup_auth_epoch_basis_object",
        ),
        sa.CheckConstraint(
            "policy_digest ~ '^[0-9a-f]{64}$'",
            name="ck_dup_auth_epoch_digest",
        ),
        sa.CheckConstraint(
            "(field_name <> '__registry__' "
            "OR (authority_kind = 'registry' AND authority_id = 'global')) "
            "AND (field_name <> '__source__' OR authority_kind <> 'canonical_change')",
            name="ck_dup_auth_epoch_sentinels",
        ),
    )

    op.create_table(
        "duplicate_assessment_changes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "competition_id",
            sa.BigInteger(),
            sa.ForeignKey("competitions.id", ondelete="RESTRICT"),
        ),
        sa.Column("authority_kind", sa.String(24)),
        sa.Column("authority_id", sa.Text()),
        sa.Column("field_name", sa.Text()),
        sa.Column("new_version", sa.BigInteger(), nullable=False),
        sa.Column("reason_code", sa.String(64), nullable=False),
        sa.Column("before_value", postgresql.JSONB(none_as_null=True)),
        sa.Column("after_value", postgresql.JSONB(none_as_null=True)),
        sa.Column("provenance", postgresql.JSONB(), nullable=False),
        sa.Column(
            "actor_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "(competition_id IS NOT NULL AND authority_kind IS NULL "
            "AND authority_id IS NULL AND field_name IS NULL) OR "
            "(competition_id IS NULL AND authority_kind IS NOT NULL "
            "AND authority_id IS NOT NULL AND field_name IS NOT NULL)",
            name="ck_dup_assessment_changes_subject",
        ),
        sa.CheckConstraint("new_version > 0", name="ck_dup_assessment_changes_version"),
        sa.CheckConstraint(
            "length(trim(reason_code)) BETWEEN 1 AND 64",
            name="ck_dup_assessment_changes_reason",
        ),
        sa.CheckConstraint(
            "before_value IS NULL OR jsonb_typeof(before_value) = 'object'",
            name="ck_dup_assessment_changes_before_obj",
        ),
        sa.CheckConstraint(
            "after_value IS NULL OR jsonb_typeof(after_value) = 'object'",
            name="ck_dup_assessment_changes_after_obj",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(provenance) = 'object'",
            name="ck_dup_assessment_changes_prov_obj",
        ),
        sa.CheckConstraint(
            "octet_length(coalesce(before_value::text, '')) "
            "+ octet_length(coalesce(after_value::text, '')) "
            "+ octet_length(provenance::text) <= 1048576",
            name="ck_dup_assessment_changes_size",
        ),
        sa.ForeignKeyConstraint(
            ["authority_kind", "authority_id", "field_name"],
            [
                "duplicate_authorization_epochs.authority_kind",
                "duplicate_authorization_epochs.authority_id",
                "duplicate_authorization_epochs.field_name",
            ],
            ondelete="RESTRICT",
            name="fk_dup_assessment_changes_epoch",
        ),
    )
    op.create_index(
        "uq_dup_assessment_change_comp_ver",
        "duplicate_assessment_changes",
        ["competition_id", "new_version"],
        unique=True,
        postgresql_where=sa.text("competition_id IS NOT NULL"),
    )
    op.create_index(
        "uq_dup_assessment_change_epoch_ver",
        "duplicate_assessment_changes",
        ["authority_kind", "authority_id", "field_name", "new_version"],
        unique=True,
        postgresql_where=sa.text("authority_kind IS NOT NULL"),
    )
    op.execute(
        "CREATE FUNCTION fynd_reject_dup_assessment_change_mutation() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ BEGIN "
        "RAISE EXCEPTION 'duplicate assessment change history is append-only'; END; $$"
    )
    op.execute(
        "CREATE TRIGGER trg_dup_assessment_changes_append_only "
        "BEFORE UPDATE OR DELETE ON duplicate_assessment_changes "
        "FOR EACH ROW EXECUTE FUNCTION fynd_reject_dup_assessment_change_mutation()"
    )

    # Step 1 (circular FK safety): add nullable pointer columns to duplicate_candidates.
    op.add_column(
        "duplicate_candidates",
        sa.Column("review_revision", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column(
        "duplicate_candidates",
        sa.Column("current_classification_event_id", sa.Uuid()),
    )
    op.add_column(
        "duplicate_candidates",
        sa.Column("active_consolidation_event_id", sa.Uuid()),
    )
    op.drop_constraint(
        "ck_duplicate_candidates_review_state",
        "duplicate_candidates",
        type_="check",
    )
    op.create_check_constraint(
        "ck_duplicate_candidates_review_state",
        "duplicate_candidates",
        "review_state IN ('pending', 'confirmed_same', 'confirmed_distinct', 'deferred', "
        "'classified_same', 'classified_distinct', 'consolidated', 'reversed')",
    )
    op.create_check_constraint(
        "ck_duplicate_candidates_review_revision",
        "duplicate_candidates",
        "review_revision >= 0",
    )

    # Step 2: extend duplicate_decision_events and add unique (id, candidate_a_id, candidate_b_id).
    op.add_column("duplicate_decision_events", sa.Column("event_schema_version", sa.Integer()))
    op.add_column("duplicate_decision_events", sa.Column("pair_review_revision", sa.BigInteger()))
    op.add_column("duplicate_decision_events", sa.Column("classification_event_id", sa.Uuid()))
    op.add_column(
        "duplicate_decision_events",
        sa.Column("assessment_snapshot", postgresql.JSONB(none_as_null=True)),
    )
    op.add_column(
        "duplicate_decision_events",
        sa.Column("impact_snapshot", postgresql.JSONB(none_as_null=True)),
    )
    op.add_column(
        "duplicate_decision_events",
        sa.Column("redirect_transition", postgresql.JSONB(none_as_null=True)),
    )
    op.add_column(
        "duplicate_decision_events",
        sa.Column("evaluated_at", sa.DateTime(timezone=True)),
    )
    op.create_unique_constraint(
        "uq_duplicate_decision_id_pair",
        "duplicate_decision_events",
        ["id", "candidate_a_id", "candidate_b_id"],
    )
    op.create_foreign_key(
        "fk_dup_event_classification_event",
        "duplicate_decision_events",
        "duplicate_decision_events",
        ["classification_event_id", "candidate_a_id", "candidate_b_id"],
        ["id", "candidate_a_id", "candidate_b_id"],
        ondelete="RESTRICT",
    )
    op.drop_constraint("ck_duplicate_decision_action", "duplicate_decision_events", type_="check")
    op.create_check_constraint(
        "ck_duplicate_decision_action",
        "duplicate_decision_events",
        "action IN ('confirmed_same', 'confirmed_distinct', 'consolidated', 'reversed', "
        "'classified_same', 'classified_distinct')",
    )
    op.drop_constraint(
        "ck_duplicate_decision_result_revisions",
        "duplicate_decision_events",
        type_="check",
    )
    op.create_check_constraint(
        "ck_duplicate_decision_result_revisions",
        "duplicate_decision_events",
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
    )
    op.create_check_constraint(
        "ck_duplicate_decision_assessment_snapshot",
        "duplicate_decision_events",
        "assessment_snapshot IS NULL OR ("
        "jsonb_typeof(assessment_snapshot) = 'object' "
        "AND octet_length(assessment_snapshot::text) <= 1048576)",
    )
    op.create_check_constraint(
        "ck_duplicate_decision_impact_snapshot",
        "duplicate_decision_events",
        "impact_snapshot IS NULL OR ("
        "jsonb_typeof(impact_snapshot) = 'object' "
        "AND octet_length(impact_snapshot::text) <= 1048576)",
    )
    op.create_check_constraint(
        "ck_duplicate_decision_redirect_transition",
        "duplicate_decision_events",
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
        "AND (redirect_transition->'source_id')::bigint IN (competition_a_id, competition_b_id) "
        "AND (redirect_transition->'survivor_id')::bigint IN (competition_a_id, competition_b_id) "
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
    )
    op.drop_index("uq_duplicate_decision_pair_consolidated", table_name="duplicate_decision_events")
    op.create_index(
        "uq_duplicate_decision_pair_review_rev",
        "duplicate_decision_events",
        ["candidate_a_id", "candidate_b_id", "pair_review_revision"],
        unique=True,
        postgresql_where=sa.text("pair_review_revision IS NOT NULL"),
    )

    # Step 3: add circular composite pointer FKs (MATCH SIMPLE allows NULL pointer).
    op.create_foreign_key(
        "fk_dup_cand_current_class_event",
        "duplicate_candidates",
        "duplicate_decision_events",
        ["current_classification_event_id", "competition_a_id", "competition_b_id"],
        ["id", "candidate_a_id", "candidate_b_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_dup_cand_active_consol_event",
        "duplicate_candidates",
        "duplicate_decision_events",
        ["active_consolidation_event_id", "competition_a_id", "competition_b_id"],
        ["id", "candidate_a_id", "candidate_b_id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_dup_cand_queue",
        "duplicate_candidates",
        [
            "review_state",
            sa.text("score DESC"),
            sa.text("created_at ASC"),
            sa.text("competition_a_id ASC"),
            sa.text("competition_b_id ASC"),
        ],
    )
    op.create_index(
        "ix_dup_cand_active_consol",
        "duplicate_candidates",
        ["active_consolidation_event_id"],
        postgresql_where=sa.text("active_consolidation_event_id IS NOT NULL"),
    )

    # Step 4: initialize active_consolidation_event_id ONLY when unambiguous.
    op.execute(
        """
        WITH unreversed AS (
            SELECT e.id, e.candidate_a_id, e.candidate_b_id
            FROM duplicate_decision_events e
            WHERE e.action IN ('confirmed_same', 'consolidated')
              AND NOT EXISTS (
                  SELECT 1 FROM duplicate_decision_events r
                  WHERE r.action = 'reversed' AND r.consolidation_event_id = e.id
              )
        ),
        unique_unreversed AS (
            SELECT candidate_a_id, candidate_b_id, (array_agg(id))[1] AS event_id
            FROM unreversed
            GROUP BY candidate_a_id, candidate_b_id
            HAVING count(*) = 1
        )
        UPDATE duplicate_candidates dc
        SET active_consolidation_event_id = uu.event_id
        FROM unique_unreversed uu
        JOIN competitions a ON a.id = uu.candidate_a_id
        JOIN competitions b ON b.id = uu.candidate_b_id
        WHERE dc.competition_a_id = uu.candidate_a_id
          AND dc.competition_b_id = uu.candidate_b_id
          AND (
              (a.duplicate_of_id = b.id AND b.duplicate_of_id IS NULL)
              OR (b.duplicate_of_id = a.id AND a.duplicate_of_id IS NULL)
          )
        """
    )

    # Step 5: block new legacy-NULL inserts natively (explicit IS NOT NULL required in PG CHECK).
    op.execute(
        "ALTER TABLE duplicate_decision_events "
        "ADD CONSTRAINT ck_duplicate_decision_new_schema_v1 "
        "CHECK (event_schema_version IS NOT NULL AND event_schema_version = 1) NOT VALID"
    )


def downgrade() -> None:
    op.execute(
        """DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM duplicate_decision_events WHERE event_schema_version = 1
            ) OR EXISTS (
                SELECT 1 FROM duplicate_authorization_epochs
            ) OR EXISTS (
                SELECT 1 FROM duplicate_assessment_changes
            ) OR EXISTS (
                SELECT 1 FROM competitions WHERE assessment_revision > 0
            ) OR EXISTS (
                SELECT 1 FROM duplicate_candidates
                WHERE review_revision > 0
                   OR review_state IN (
                       'classified_same', 'classified_distinct', 'consolidated', 'reversed'
                   )
            ) OR EXISTS (
                SELECT 1 FROM duplicate_decision_events
                WHERE action IN ('confirmed_same', 'consolidated')
                GROUP BY candidate_a_id, candidate_b_id
                HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION 'Refusing destructive downgrade of duplicate detection v1 history';
            END IF;
        END $$"""
    )

    # Drop circular composite pointer FKs FIRST before dropping unique key or columns.
    op.drop_constraint(
        "ck_duplicate_decision_new_schema_v1",
        "duplicate_decision_events",
        type_="check",
    )
    op.drop_index("ix_dup_cand_active_consol", table_name="duplicate_candidates")
    op.drop_index("ix_dup_cand_queue", table_name="duplicate_candidates")
    op.drop_constraint(
        "fk_dup_cand_active_consol_event",
        "duplicate_candidates",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_dup_cand_current_class_event",
        "duplicate_candidates",
        type_="foreignkey",
    )

    op.drop_index("uq_duplicate_decision_pair_review_rev", table_name="duplicate_decision_events")
    op.create_index(
        "uq_duplicate_decision_pair_consolidated",
        "duplicate_decision_events",
        ["candidate_a_id", "candidate_b_id"],
        unique=True,
        postgresql_where=sa.text("action IN ('confirmed_same', 'consolidated')"),
    )
    op.drop_constraint(
        "ck_duplicate_decision_redirect_transition",
        "duplicate_decision_events",
        type_="check",
    )
    op.drop_constraint(
        "ck_duplicate_decision_impact_snapshot",
        "duplicate_decision_events",
        type_="check",
    )
    op.drop_constraint(
        "ck_duplicate_decision_assessment_snapshot",
        "duplicate_decision_events",
        type_="check",
    )
    op.drop_constraint(
        "ck_duplicate_decision_result_revisions",
        "duplicate_decision_events",
        type_="check",
    )
    op.create_check_constraint(
        "ck_duplicate_decision_result_revisions",
        "duplicate_decision_events",
        "resulting_a_revision = expected_a_revision + 1 AND "
        "resulting_b_revision = expected_b_revision + 1",
    )
    op.drop_constraint("ck_duplicate_decision_action", "duplicate_decision_events", type_="check")
    op.create_check_constraint(
        "ck_duplicate_decision_action",
        "duplicate_decision_events",
        "action IN ('confirmed_same', 'confirmed_distinct', 'consolidated', 'reversed')",
    )
    op.drop_constraint(
        "fk_dup_event_classification_event",
        "duplicate_decision_events",
        type_="foreignkey",
    )
    op.drop_constraint(
        "uq_duplicate_decision_id_pair",
        "duplicate_decision_events",
        type_="unique",
    )
    op.drop_column("duplicate_decision_events", "evaluated_at")
    op.drop_column("duplicate_decision_events", "redirect_transition")
    op.drop_column("duplicate_decision_events", "impact_snapshot")
    op.drop_column("duplicate_decision_events", "assessment_snapshot")
    op.drop_column("duplicate_decision_events", "classification_event_id")
    op.drop_column("duplicate_decision_events", "pair_review_revision")
    op.drop_column("duplicate_decision_events", "event_schema_version")

    op.drop_constraint(
        "ck_duplicate_candidates_review_revision",
        "duplicate_candidates",
        type_="check",
    )
    op.drop_constraint(
        "ck_duplicate_candidates_review_state",
        "duplicate_candidates",
        type_="check",
    )
    op.create_check_constraint(
        "ck_duplicate_candidates_review_state",
        "duplicate_candidates",
        "review_state IN ('pending', 'confirmed_same', 'confirmed_distinct', 'deferred')",
    )
    op.drop_column("duplicate_candidates", "active_consolidation_event_id")
    op.drop_column("duplicate_candidates", "current_classification_event_id")
    op.drop_column("duplicate_candidates", "review_revision")

    op.execute(
        "DROP TRIGGER trg_dup_assessment_changes_append_only ON duplicate_assessment_changes"
    )
    op.execute("DROP FUNCTION fynd_reject_dup_assessment_change_mutation()")
    op.drop_index("uq_dup_assessment_change_epoch_ver", table_name="duplicate_assessment_changes")
    op.drop_index("uq_dup_assessment_change_comp_ver", table_name="duplicate_assessment_changes")
    op.drop_table("duplicate_assessment_changes")
    op.drop_table("duplicate_authorization_epochs")
    op.drop_constraint("ck_competitions_assessment_revision", "competitions", type_="check")
    op.drop_column("competitions", "assessment_revision")
