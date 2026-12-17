from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlmodel import SQLModel, Field

from app.modules.member.schemas import MemberOut


Banner = Literal["loop", "wave", "bloom", "orbit", "fold", "grid"]


class ProjectCreateIn(SQLModel):
    name: str = Field(description="프로젝트 이름")
    start_date: datetime = Field(description="프로젝트 시작 일자")
    end_date: datetime = Field(description="프로젝트 종료 일자")
    banner: Banner | None = None
    detail: str | None = Field(default=None, description="프로젝트 상세설명")

    model_config = {
        "json_schema_extra": {
            "example": {
                "name": "팀플링",
                "start_date": "2026-02-02",
                "end_date": "2026-05-02",
                "detail": "팀플링 프로젝트예요.",
            }
        }
    }

class ProjectUpdateIn(SQLModel):
    name: str = Field(description="프로젝트 이름")
    start_date: datetime | None = Field(default=None, description="프로젝트 시작 일자")
    end_date: datetime | None = Field(default=None, description="프로젝트 종료 일자")
    banner: Banner | None = None
    detail: str | None = Field(default=None, description="프로젝트 상세설명")

    model_config = {
        "json_schema_extra": {
            "example": {
                "name": "팀플링",
                "start_date": "2026-02-02",
                "end_date": "2026-05-02",
                "detail": "팀플링 프로젝트예요.",
            }
        }
    }


class ProjectCoverOut(SQLModel):
    cover_id: UUID | None


class ProjectOut(SQLModel):
    cover_id: UUID | None = None
    favorite: bool = False
    next_due: datetime | None = None
    id: UUID = Field(description="프로젝트 ID")
    leader_id: UUID = Field(description="팀장 ID")
    name: str = Field(description="프로젝트 이름")
    start_date: datetime = Field(description="프로젝트 시작 일자")
    end_date: datetime = Field(description="프로젝트 종료 일자")
    banner: Banner | None = None
    detail: str | None = Field(default=None, description="프로젝트 상세설명")
    is_leader: bool = Field(default=False, description="본인이 팀장인지 여부")
    is_member: bool = Field(default=False, description="본인이 프로젝트 멤버(참여자)인지 여부")

    model_config = {
        "json_schema_extra": {
            "example": {
                "id": "3e1672cf-8d99-4b1c-9b5e-9c3ece11b089",
                "leader_id": "5g1992cf-0h79-1b5d-8m4k-1v6zin11p019",
                "name": "팀플링",
                "start_date": "2026-02-02",
                "end_date": "2026-05-02",
                "detail": "팀플링 프로젝트예요.",
                "is_leader": True,
                "is_member": True
            }
        }
    }

class ProjectInviteIn(SQLModel):
    member_id: UUID = Field(description="초대할 회원의 고유 ID")

    model_config = {
        "json_schema_extra": {
            "example": {
                "member_id": "3e1672cf-8d99-4b1c-9b5e-9c3ece11b089"
            }
        }
    }

class ProjectMemberOut(SQLModel):
    member: MemberOut = Field(description="멤버 정보")
    is_leader: bool = Field(description="리더 여부")
    joined_at: datetime = Field(description="프로젝트 합류 일자")

class ProjectInvitationOut(SQLModel):
    id: UUID
    project_id: UUID
    member_id: UUID
    status: str
    expires_at: datetime

class ProjectTransferLeaderIn(SQLModel):
    member_id: UUID = Field(description="새로운 리더가 될 멤버 ID")


class InvitationPreviewIn(SQLModel):
    token: str


class InvitationPreview(SQLModel):
    project_id: UUID
    project_name: str
    inviter_name: str | None
    is_member: bool
    expires_at: datetime


class InvitationRecord(ProjectInvitationOut):
    email: str
    username: str | None
    sent_at: datetime
    resend_at: datetime
