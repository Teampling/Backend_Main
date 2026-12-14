"""Add stable work numbers and private attachment thumbnails."""

import sqlalchemy as sa
from alembic import op

revision = "71c0a1100008"
down_revision = "71c0a1100007"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("works", sa.Column("work_number", sa.BigInteger(), sa.Identity(always=True), nullable=False))
    op.create_unique_constraint("uq_works_work_number", "works", ["work_number"])
    op.add_column("work_attachments", sa.Column("thumbnail", sa.LargeBinary(), nullable=True))


def downgrade():
    op.drop_column("work_attachments", "thumbnail")
    op.drop_constraint("uq_works_work_number", "works", type_="unique")
    op.drop_column("works", "work_number")
