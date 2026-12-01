"""add per-source discovery scheduling state

Revision ID: d3a91b6f47c2
Revises: b6e2a4c91d73
Create Date: 2026-12-01

Downgrade drops this state table and discards its scheduling cursors. Re-upgrading
creates an empty table, so sources will have no prior frequency timestamps.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d3a91b6f47c2"
down_revision: str | None = "b6e2a4c91d73"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "discovery_schedule_state",
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'idle'"),
            nullable=False,
        ),
        sa.Column("current_run_id", sa.Uuid(), nullable=True),
        sa.Column(
            "claim_generation",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failure_category", sa.String(length=32), nullable=True),
        sa.CheckConstraint(
            "status IN ('idle', 'running', 'succeeded', 'existing', 'unauthorized', "
            "'failed', 'interrupted')",
            name="ck_discovery_schedule_state_status",
        ),
        sa.CheckConstraint(
            "claim_generation >= 0",
            name="ck_discovery_schedule_state_claim_generation_nonnegative",
        ),
        sa.CheckConstraint(
            "(status = 'running' AND current_run_id IS NOT NULL "
            "AND lease_expires_at IS NOT NULL AND last_attempt_at IS NOT NULL) OR "
            "(status <> 'running' AND current_run_id IS NULL AND lease_expires_at IS NULL)",
            name="ck_discovery_schedule_state_active_claim_fields",
        ),
        sa.CheckConstraint(
            "failure_category IS NULL OR failure_category IN "
            "('authorization_denied', 'fetch_failed', 'extraction_failed', "
            "'validation_failed', 'persistence_failed', 'execution_failed', 'interrupted')",
            name="ck_discovery_schedule_state_failure_category",
        ),
        sa.CheckConstraint(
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
        sa.PrimaryKeyConstraint("source_id"),
    )
    op.create_index(
        "ix_discovery_schedule_state_running_lease",
        "discovery_schedule_state",
        ["lease_expires_at"],
        unique=False,
        postgresql_where=sa.text("status = 'running'"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_discovery_schedule_state_running_lease",
        table_name="discovery_schedule_state",
    )
    op.drop_table("discovery_schedule_state")
