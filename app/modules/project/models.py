from datetime import datetime, timezone
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import Enum, Column, DateTime, Index, func
from sqlmodel import Field, Relationship, SQLModel

from app.shared.models.base import BaseModel
from app.shared.enums import InvitationStatus

if TYPE_CHECKING:
    from app.modules.member.models import Member
    from app.modules.resource.models import Resource
    from app.modules.notice.models import Notice
    from app.modules.work.models import Work
    from app.modules.favorite.models import Favorite


class ProjectCover(SQLModel, table=True):
    __tablename__ = "project_covers"

    project_id: UUID = Field(foreign_key="projects.id", ondelete="CASCADE", primary_key=True)
    id: UUID = Field(default_factory=uuid4)
    data: bytes


class ProjectMember(SQLModel, table=True):
    __tablename__ = "project_members"

    project_id: UUID = Field(foreign_key="projects.id", primary_key=True)
    member_id: UUID = Field(foreign_key="members.id", primary_key=True)

    joined_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )

class ProjectInvitation(BaseModel, table=True):
    __tablename__ = "project_invitations"
    __table_args__ = (Index("ix_invite_project_member", "project_id", "member_id"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    project_id: UUID = Field(foreign_key="projects.id")
    member_id: UUID = Field(foreign_key="members.id")
    inviter_id: UUID | None = Field(default=None, foreign_key="members.id")
    sent_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    token: str = Field(unique=True, index=True)
    expires_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    
    status: InvitationStatus = Field(
        default=InvitationStatus.PENDING,
        sa_column=Column(
            Enum(
                InvitationStatus,
                name="invitationstatus",
                values_callable=lambda x: [e.value for e in x],
            ),
            nullable=False,
        )
    )


def invitation_status(invitation: ProjectInvitation, now: datetime) -> InvitationStatus:
    if invitation.status == InvitationStatus.PENDING and invitation.expires_at <= now:
        return InvitationStatus.EXPIRED
    return invitation.status


class Project(BaseModel, table=True):
    __tablename__ = "projects"

    leader: "Member" = Relationship(
        back_populates="led_projects",
        sa_relationship_kwargs={"primaryjoin": "Project.leader_id == Member.id"}
    )
    members: list["Member"] = Relationship(back_populates="participated_projects", link_model=ProjectMember)
    
    resources: list["Resource"] = Relationship(
        back_populates="project",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )
    notices: list["Notice"] = Relationship(
        back_populates="project",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )
    works: list["Work"] = Relationship(
        back_populates="project",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )
    favorites: list["Favorite"] = Relationship(
        back_populates="project",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )

    id: UUID = Field(
        default_factory=uuid4,
        primary_key=True,
        nullable=False,
        description="프로젝트 고유키"
    )

    leader_id: UUID = Field(
        foreign_key="members.id",
        description="리더 사용자 고유키"
    )
    # Leaders normally have no ProjectMember row; carry the same membership epoch here.
    leader_membership_epoch: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()),
    )

    name: str = Field(
        nullable=False,
        description="프로젝트 이름"
    )

    start_date: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        description="프로젝트 시작 일자"
    )

    end_date: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        description="프로젝트 종료 일자"
    )

    banner: str | None = Field(default=None, max_length=12)

    detail: str | None = Field(
        default=None,
        nullable=True,
        description="프로젝트 상세설명"
    )