"""Shared project artwork and invitation provenance. Existing rows stay intact."""

from alembic import op
import sqlalchemy as sa

revision = "71c0a1100002"
down_revision = "71c0a1100001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("banner", sa.String(12), nullable=True))
    op.add_column("project_invitations", sa.Column("inviter_id", sa.Uuid(), sa.ForeignKey("members.id"), nullable=True))
    op.add_column("project_invitations", sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_invite_project_member", "project_invitations", ["project_id", "member_id"])
    op.create_index("ix_favorite_member_project", "favorites", ["member_id", "project_id"])


def downgrade() -> None:
    op.drop_index("ix_favorite_member_project", table_name="favorites")
    op.drop_index("ix_invite_project_member", table_name="project_invitations")
    op.drop_column("project_invitations", "sent_at")
    op.drop_column("project_invitations", "inviter_id")
    op.drop_column("projects", "banner")
