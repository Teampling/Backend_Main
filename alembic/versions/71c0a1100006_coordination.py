"""Store work dependencies, coordination requests, and offline evidence."""

import sqlalchemy as sa
from alembic import op

revision = "71c0a1100006"
down_revision = "71c0a1100005"
branch_labels = None
depends_on = None


def fk(name, table, *, primary_key=False):
    return sa.Column(name, sa.Uuid(), sa.ForeignKey(f"{table}.id", ondelete="CASCADE"),
                     nullable=False, primary_key=primary_key)


def upgrade():
    op.create_table("coordination_dependencies",
                    fk("work_id", "works", primary_key=True), fk("upstream_id", "works", primary_key=True))
    op.create_index("ix_coordination_dependencies_upstream_id", "coordination_dependencies", ["upstream_id"])
    op.create_table(
        "coordination_requests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        fk("work_id", "works"), fk("sender_id", "members"), fk("recipient_id", "members"),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("progress", sa.String(), nullable=False),
        sa.Column("working_material", sa.String(), nullable=False),
        sa.Column("remaining", sa.String(), nullable=False),
        sa.Column("next_availability", sa.String(), nullable=False),
        sa.Column("work_updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sender_membership", sa.DateTime(timezone=True)),
        sa.Column("recipient_membership", sa.DateTime(timezone=True)),
        sa.Column("sender_assigned_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_coordination_requests_work_id", "coordination_requests", ["work_id"])
    op.create_index("uq_coordination_pending_request", "coordination_requests", ["work_id", "sender_id", "kind"],
                    unique=True, postgresql_where=sa.text("status = 'pending'"))
    op.create_table(
        "coordination_offline_evidence",
        sa.Column("id", sa.Uuid(), primary_key=True),
        fk("project_id", "projects"), fk("owner_id", "members"), fk("reviewer_id", "members"),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("summary", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("correction", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
    )
    op.create_index("ix_coordination_offline_evidence_project_id", "coordination_offline_evidence", ["project_id"])


def downgrade():
    op.drop_table("coordination_offline_evidence")
    op.drop_table("coordination_requests")
    op.drop_table("coordination_dependencies")
