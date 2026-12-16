"""Allow discovery review decisions in the existing lifecycle audit.

Downgrade refuses while review records exist; it never deletes audit history.
"""
from alembic import op

revision = "f5a83b0d721c"
down_revision = "e4f72a9c610b"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint("ck_change_request_action", "competition_change_requests")
    op.create_check_constraint(
        "ck_change_request_action", "competition_change_requests",
        "action IN ('correct', 'cancel', 'remove', 'restore', 'review')",
    )


def downgrade():
    op.drop_constraint("ck_change_request_action", "competition_change_requests")
    op.create_check_constraint(
        "ck_change_request_action", "competition_change_requests",
        "action IN ('correct', 'cancel', 'remove', 'restore')",
    )
