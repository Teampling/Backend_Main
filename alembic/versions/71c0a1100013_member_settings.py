"""Keep member notification preferences and invalidate sessions on withdrawal."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "71c0a1100013"
down_revision = "71c0a1100012"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("members", sa.Column("hidden_categories", JSONB(), nullable=False, server_default="[]"))
    op.add_column("members", sa.Column("unread_only", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("members", sa.Column("settings_version", sa.BigInteger(), nullable=False, server_default="0"))
    op.add_column("members", sa.Column("session_version", sa.Integer(), nullable=False, server_default="0"))
    # A later administrative restore must not revive tokens of already deleted members.
    op.execute("UPDATE members SET session_version = 1 WHERE is_deleted")


def downgrade():
    for name in ("session_version", "settings_version", "unread_only", "hidden_categories"):
        op.drop_column("members", name)
