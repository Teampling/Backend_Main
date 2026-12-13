"""Add work collaboration without rewriting legacy dates or touching shared enums."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "71c0a1100001"
down_revision = "5489d898de06"
branch_labels = None
depends_on = None

COUNTS = ("comment_count", "attachment_count", "checklist_done", "checklist_total")


def upgrade() -> None:
    op.add_column("works", sa.Column("all_day", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("works", sa.Column("review_status", sa.String(), server_default="none", nullable=False))
    for name in COUNTS:
        op.add_column("works", sa.Column(name, sa.Integer(), server_default="0", nullable=False))
    for name in ("reviewer_id", "source_message_id", "preview_id"):
        op.add_column("works", sa.Column(name, sa.Uuid(), nullable=True))
    op.create_unique_constraint("uq_works_source_message_id", "works", ["source_message_id"])
    op.create_index("ix_work_assignees_member_id", "work_assignees", ["member_id"])
    op.create_index("ix_works_reviewer_id", "works", ["reviewer_id"])
    op.create_index("ix_works_author_id", "works", ["author_id"])
    op.create_index("ix_works_project_id", "works", ["project_id"])

    op.create_table(
        "work_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("work_id", sa.Uuid(), sa.ForeignKey("works.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("body", sa.String(), nullable=False),
        sa.Column("url", sa.String()),
        sa.Column("version", sa.Integer()),
        sa.Column("reviewer_id", sa.Uuid()),
        sa.Column("attachment_id", sa.Uuid()),
        sa.Column("filename", sa.String()),
        sa.Column("content_type", sa.String()),
    )
    op.create_index("ix_work_events_work_id", "work_events", ["work_id"])
    op.create_table(
        "work_checklists",
        sa.Column("work_id", sa.Uuid(), sa.ForeignKey("works.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("items", JSONB(), nullable=False),
    )
    op.create_table(
        "work_attachments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("work_id", sa.Uuid(), sa.ForeignKey("works.id", ondelete="CASCADE"), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
    )
    op.create_index("ix_work_attachments_work_id", "work_attachments", ["work_id"])


def downgrade() -> None:
    op.drop_table("work_attachments")
    op.drop_table("work_checklists")
    op.drop_table("work_events")
    op.drop_index("ix_works_project_id", table_name="works")
    op.drop_index("ix_works_reviewer_id", table_name="works")
    op.drop_index("ix_works_author_id", table_name="works")
    op.drop_index("ix_work_assignees_member_id", table_name="work_assignees")
    op.drop_constraint("uq_works_source_message_id", "works", type_="unique")
    for name in (*COUNTS, "reviewer_id", "source_message_id", "preview_id", "review_status", "all_day"):
        op.drop_column("works", name)