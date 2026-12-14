"""Add the project submission checklist."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "71c0a1100005"
down_revision = "71c0a1100004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "submission_plans",
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("plan", postgresql.JSONB(), nullable=False),
        sa.Column("confirmations", postgresql.JSONB(), nullable=False),
        sa.Column("report", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("submission_plans")
