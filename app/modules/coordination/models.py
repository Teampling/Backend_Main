from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Index, text
from sqlmodel import Field, SQLModel

# Keep this literal in the inbox query so generic prepared plans can use the partial index.
OPEN_INBOX_PREDICATE = "status = 'pending' OR (kind = 'help' AND status = 'accepted')"


def utc_now():
    return datetime.now(timezone.utc)


class WorkDependency(SQLModel, table=True):
    __tablename__ = "coordination_dependencies"
    work_id: UUID = Field(primary_key=True, foreign_key="works.id", ondelete="CASCADE")
    upstream_id: UUID = Field(primary_key=True, foreign_key="works.id", ondelete="CASCADE", index=True)


class CoordinationRequest(SQLModel, table=True):
    __tablename__ = "coordination_requests"
    __table_args__ = (
        Index("uq_coordination_pending_request", "work_id", "sender_id", "kind",
              unique=True, postgresql_where=text("status = 'pending'")),
        Index("ix_coordination_open_recipient", "recipient_id", text("created_at DESC"), "id",
              postgresql_where=text(OPEN_INBOX_PREDICATE)),
    )
    id: UUID = Field(primary_key=True, default_factory=uuid4)
    work_id: UUID = Field(foreign_key="works.id", ondelete="CASCADE", index=True)
    sender_id: UUID = Field(foreign_key="members.id", ondelete="CASCADE")
    recipient_id: UUID = Field(foreign_key="members.id", ondelete="CASCADE")
    kind: str
    status: str = "pending"
    progress: str = ""
    working_material: str = ""
    remaining: str
    next_availability: str = ""
    work_updated_at: datetime = Field(sa_type=DateTime(timezone=True))
    sender_membership: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    recipient_membership: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    sender_assigned_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    created_at: datetime = Field(default_factory=utc_now, sa_type=DateTime(timezone=True))


class OfflineEvidence(SQLModel, table=True):
    __tablename__ = "coordination_offline_evidence"
    id: UUID = Field(primary_key=True, default_factory=uuid4)
    project_id: UUID = Field(foreign_key="projects.id", ondelete="CASCADE", index=True)
    owner_id: UUID = Field(foreign_key="members.id", ondelete="CASCADE")
    reviewer_id: UUID = Field(foreign_key="members.id", ondelete="CASCADE")
    title: str
    summary: str
    status: str = "pending"
    correction: str = ""
    version: int = 1
