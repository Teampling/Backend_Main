"""Notice pins and versioned acknowledgements. Existing notices stay optional."""
from alembic import op
import sqlalchemy as sa

revision = "71c0a1100003"
down_revision = "71c0a1100002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for key in ("pinned", "requires_ack"):
        op.add_column("notices", sa.Column(key, sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("notices", sa.Column("reminded_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "notice_receipts",
        sa.Column("notice_id", sa.Uuid(), sa.ForeignKey("notices.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("member_id", sa.Uuid(), sa.ForeignKey("members.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("notice_receipts")
    for key in ("reminded_at", "requires_ack", "pinned"):
        op.drop_column("notices", key)
