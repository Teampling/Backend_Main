"""Store actionable work review issues and linked correction evidence."""

import sqlalchemy as sa
from alembic import op

revision = "71c0a1100007"
down_revision = "71c0a1100006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "revision_issues",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("work_id", sa.Uuid(), sa.ForeignKey("works.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_event_id", sa.Uuid(), sa.ForeignKey("work_events.id", ondelete="CASCADE"), nullable=False),
        sa.Column("reviewer_id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("page", sa.Integer(), nullable=False),
        sa.Column("region", sa.String(160), nullable=False),
        sa.Column("requested_change", sa.String(2000), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("response_event_id", sa.Uuid(), sa.ForeignKey("work_events.id", ondelete="CASCADE")),
        sa.Column("response_page", sa.Integer()),
        sa.Column("changed_location", sa.String(400)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("page BETWEEN 1 AND 100000 AND (response_page IS NULL OR response_page BETWEEN 1 AND 100000)",
                           name="ck_revision_issues_pages"),
        sa.CheckConstraint("status IN ('open', 'responded', 'resolved')", name="ck_revision_issues_status"),
        sa.CheckConstraint(
            "(response_event_id IS NULL AND changed_location IS NULL AND response_page IS NULL AND status = 'open') OR "
            "(response_event_id IS NOT NULL AND changed_location IS NOT NULL AND response_page IS NOT NULL)",
            name="ck_revision_issues_response"
        ),
    )
    op.create_index("ix_revision_issues_work_created", "revision_issues", ["work_id", "created_at", "id"])


def downgrade() -> None:
    op.drop_table("revision_issues")
