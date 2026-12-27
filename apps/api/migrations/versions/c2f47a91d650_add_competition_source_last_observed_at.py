"""Add discovery observation timestamp to competition sources.

Revision ID: c2f47a91d650
Revises: b730e45f8c31
"""

import sqlalchemy as sa
from alembic import op

revision = "c2f47a91d650"
down_revision = "b730e45f8c31"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "competition_sources",
        sa.Column("last_observed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("competition_sources", "last_observed_at")
