from datetime import datetime, timezone
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, Column, Enum, Identity, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy_utc import UtcDateTime
from sqlmodel import Field, Relationship, SQLModel

from app.shared.enums import WorkState
from app.shared.models.base import BaseModel

if TYPE_CHECKING:
    from app.modules.project.models import Project
    from app.modules.member.models import Member


class WorkAssignee(BaseModel, table=True):
    __tablename__ = "work_assignees"

    work_id: UUID = Field(foreign_key="works.id", primary_key=True)
    member_id: UUID = Field(foreign_key="members.id", primary_key=True, index=True)


class Work(BaseModel, table=True):
    __tablename__ = "works"
    __table_args__ = (UniqueConstraint("work_number", name="uq_works_work_number"),)

    work_number: int = Field(sa_column=Column(BigInteger, Identity(always=True), nullable=False))

    project: "Project" = Relationship(back_populates="works")
    author: "Member" = Relationship(back_populates="created_works")
    assignees: list["Member"] = Relationship(
        link_model=WorkAssignee,
        sa_relationship_kwargs={
            "lazy": "selectin",
            "primaryjoin": "and_(Work.id == WorkAssignee.work_id, WorkAssignee.is_deleted == False)",
        },
    )

    @property
    def assignee_ids(self) -> list[UUID]:
        return [assignee.id for assignee in self.assignees]

    id: UUID = Field(
        default_factory=uuid4,
        primary_key=True,
        nullable=False,
        description="작업 고유키"
    )

    project_id: UUID = Field(
        foreign_key="projects.id", index=True,
        description="프로젝트 고유키"
    )

    author_id: UUID = Field(
        foreign_key="members.id", index=True,
        description="작성자 고유키"
    )

    title: str = Field(
        nullable=False,
        description="작업 제목"
    )

    detail: str = Field(
        nullable=False,
        description="작업 내용"
    )

    start_date: datetime = Field(
        nullable=False,
        sa_type=UtcDateTime,
        description="작업 시작 일자"
    )

    end_date: datetime = Field(
        nullable=False,
        sa_type=UtcDateTime,
        description="작업 종료 일자"
    )

    state: WorkState = Field(
        default=WorkState.PLANNED,
        sa_column=Column(
            Enum(
                WorkState,
                name="workstate",
                values_callable=lambda x: [e.value for e in x],
            ),
            nullable=False,
        ),
        description="작업 상태(planned: 진행예정, doing: 진행중, done: 완료)"
    )

    all_day: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    source_message_id: UUID | None = Field(default=None, unique=True)
    review_status: str = Field(default="none", sa_column_kwargs={"server_default": "none"})
    reviewer_id: UUID | None = Field(default=None, index=True)
    comment_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    attachment_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    preview_id: UUID | None = None
    checklist_done: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    checklist_total: int = Field(default=0, sa_column_kwargs={"server_default": "0"})


class WorkEvent(SQLModel, table=True):
    __tablename__ = "work_events"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    work_id: UUID = Field(foreign_key="works.id", ondelete="CASCADE", index=True)
    kind: str
    actor_id: UUID
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), sa_type=UtcDateTime)
    body: str
    url: str | None = None
    version: int | None = None
    reviewer_id: UUID | None = None
    attachment_id: UUID | None = None
    filename: str | None = None
    content_type: str | None = None


class WorkChecklist(SQLModel, table=True):
    __tablename__ = "work_checklists"

    work_id: UUID = Field(foreign_key="works.id", ondelete="CASCADE", primary_key=True)
    items: list[dict] = Field(sa_column=Column(JSONB, nullable=False))


class WorkAttachment(SQLModel, table=True):
    __tablename__ = "work_attachments"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    work_id: UUID = Field(foreign_key="works.id", ondelete="CASCADE", index=True)
    data: bytes
    thumbnail: bytes | None = None
