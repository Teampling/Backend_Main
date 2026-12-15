"""Separate required changes from nonblocking feedback."""

import sqlalchemy as sa
from alembic import op

revision = "71c0a1100010"
down_revision = "71c0a1100009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("revision_issues", sa.Column("required", sa.Boolean(), nullable=False, server_default=sa.true()))
    # Older clients could approve or complete work with outstanding changes.
    # Do not manufacture reviewer actions or let an old approval become valid on resolution.
    op.execute("""
        UPDATE works SET review_status = 'changes',
            state = CASE WHEN state = 'done' THEN 'doing' ELSE state END
        WHERE EXISTS (SELECT 1 FROM revision_issues
                      WHERE work_id = works.id AND required AND status <> 'resolved')
    """)


def downgrade() -> None:
    op.drop_column("revision_issues", "required")
