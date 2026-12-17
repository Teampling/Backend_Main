"""Store one private, rendered image per project without changing banner themes."""

import sqlalchemy as sa
from alembic import op

revision = "71c0a1100012"
down_revision = "71c0a1100011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "project_covers",
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("project_covers")
