from datetime import datetime
from sqlalchemy import DateTime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlmodel import Field, Relationship, SQLModel

from app.shared.models.base import BaseModel

if TYPE_CHECKING:
    from app.modules.project.models import Project

class Notice(BaseModel, table=True):
    __tablename__ = "notices"

    project: "Project" = Relationship(back_populates="notices")

    id: UUID = Field(
        default_factory=uuid4,
        primary_key=True,
        nullable=False,
        description="공지 고유키"
    )

    project_id: UUID = Field(
        foreign_key="projects.id",
        description="프로젝트 고유키"
    )

    title: str = Field(
        nullable=False,
        description="공지 제목"
    )

    detail: str = Field(
        nullable=False,
        description="공지 내용"
    )
    pinned: bool = Field(default=False, nullable=False, sa_column_kwargs={"server_default": "false"})
    requires_ack: bool = Field(default=False, nullable=False, sa_column_kwargs={"server_default": "false"})
    content_revision: int = Field(default=1, nullable=False, sa_column_kwargs={"server_default": "1"})
    reminded_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))


class NoticeReceipt(SQLModel, table=True):
    __tablename__ = "notice_receipts"

    notice_id: UUID = Field(foreign_key="notices.id", ondelete="CASCADE", primary_key=True)
    member_id: UUID = Field(foreign_key="members.id", ondelete="CASCADE", primary_key=True)
    acknowledged_at: datetime = Field(sa_type=DateTime(timezone=True))
