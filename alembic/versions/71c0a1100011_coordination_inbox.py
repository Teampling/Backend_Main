"""Track leader membership continuity and index the recipient's open inbox.

Existing projects get a cutover epoch, not a reconstructed join date. Requests
with a NULL epoch on either side have unproven continuity and are hidden by the
new application. Request rows, statuses, and notes are not rewritten or deleted.
"""

import sqlalchemy as sa
from alembic import op

revision = "71c0a1100011"
down_revision = "71c0a1100010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("leader_membership_epoch", sa.DateTime(timezone=True),
                                        nullable=False, server_default=sa.func.now()))
    op.create_index(
        "ix_coordination_open_recipient", "coordination_requests",
        ["recipient_id", sa.text("created_at DESC"), "id"],
        postgresql_where=sa.text("status = 'pending' OR (kind = 'help' AND status = 'accepted')"),
    )


def downgrade() -> None:
    op.drop_index("ix_coordination_open_recipient", table_name="coordination_requests")
    op.drop_column("projects", "leader_membership_epoch")
