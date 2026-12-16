"""Add a backwards-readable action label and index pending delivery."""

import sqlalchemy as sa
from alembic import op

revision = "71c0a1100009"
down_revision = "71c0a1100008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Keep the shared notificationeventtype unchanged so an application image
    # rollback can always read inbox/outbox rows. Downgrading the schema itself
    # is neither necessary nor recommended during an image rollback.
    op.add_column("notifications", sa.Column("action_type", sa.String(), nullable=True))
    op.create_index("ix_outbox_waiting", "outbox_events", ["attempts", "created_at", "id"],
                    postgresql_where=sa.text("dispatched_at IS NULL"))


def downgrade() -> None:
    op.drop_index("ix_outbox_waiting", table_name="outbox_events")
    op.drop_column("notifications", "action_type")
