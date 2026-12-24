"""Private student participation records and history."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b730e45f8c31"
down_revision = "a619d34e7b20"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "participation_records",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "competition_id", sa.BigInteger(), sa.ForeignKey("competitions.id", ondelete="SET NULL")
        ),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("note", sa.Text()),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "status IN ('considering','preparing','registered',"
            "'participating','completed','not_pursuing')",
            name="ck_participation_status",
        ),
        sa.CheckConstraint("revision >= 0", name="ck_participation_revision"),
        sa.CheckConstraint("note IS NULL OR length(note) <= 4000", name="ck_participation_note"),
    )
    op.create_index(
        "uq_participation_active",
        "participation_records",
        ["user_id", "competition_id"],
        unique=True,
        postgresql_where=sa.text("archived_at IS NULL AND competition_id IS NOT NULL"),
    )
    op.create_index(
        "ix_participation_owner_updated", "participation_records", ["user_id", "updated_at", "id"]
    )
    op.create_table(
        "participation_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "record_id",
            sa.Uuid(),
            sa.ForeignKey("participation_records.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("changes", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index(
        "ix_participation_event_record", "participation_events", ["record_id", "created_at", "id"]
    )


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM participation_records)
            OR EXISTS (SELECT 1 FROM participation_events) THEN
            RAISE EXCEPTION 'Refusing to discard private participation history';
        END IF;
    END $$""")
    op.drop_table("participation_events")
    op.drop_table("participation_records")
