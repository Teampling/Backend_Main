from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, Index
from sqlalchemy_utc import UtcDateTime
from sqlmodel import Field, SQLModel

STATUS_CHECK = "status IN ('open', 'responded', 'resolved')"
RESPONSE_CHECK = """(
    response_event_id IS NULL AND changed_location IS NULL AND response_page IS NULL AND status = 'open'
) OR (response_event_id IS NOT NULL AND changed_location IS NOT NULL AND response_page IS NOT NULL)"""


class RevisionIssue(SQLModel, table=True):
    __tablename__ = "revision_issues"
    __table_args__ = (
        Index("ix_revision_issues_work_created", "work_id", "created_at", "id"),
        CheckConstraint("page BETWEEN 1 AND 100000 AND (response_page IS NULL OR response_page BETWEEN 1 AND 100000)",
                        name="ck_revision_issues_pages"),
        CheckConstraint(STATUS_CHECK, name="ck_revision_issues_status"),
        CheckConstraint(RESPONSE_CHECK, name="ck_revision_issues_response"),
    )

    id: UUID = Field(primary_key=True, default_factory=uuid4)
    work_id: UUID = Field(foreign_key="works.id", ondelete="CASCADE")
    source_event_id: UUID = Field(foreign_key="work_events.id", ondelete="CASCADE")
    reviewer_id: UUID
    owner_id: UUID
    page: int
    region: str = Field(max_length=160)
    requested_change: str = Field(max_length=2000)
    status: str = "open"
    revision: int = 1
    response_event_id: UUID | None = Field(default=None, foreign_key="work_events.id", ondelete="CASCADE")
    response_page: int | None = None
    changed_location: str | None = Field(default=None, max_length=400)
    created_at: datetime = Field(sa_type=UtcDateTime, default_factory=lambda: datetime.now(timezone.utc))
