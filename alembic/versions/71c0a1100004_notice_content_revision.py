"""Add a stable content revision for notice acknowledgements."""

from alembic import op
import sqlalchemy as sa

revision = "71c0a1100004"
down_revision = "71c0a1100003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notices", sa.Column("content_revision", sa.Integer(), nullable=False, server_default="1"))


def downgrade() -> None:
    op.drop_column("notices", "content_revision")
