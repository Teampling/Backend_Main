from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, Column, Enum, false
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Relationship

from app.shared.models.base import BaseModel
from app.shared.enums import MemberRole, ProviderType

from app.modules.project.models import ProjectMember

if TYPE_CHECKING:
    from app.modules.project.models import Project, ProjectMember
    from app.modules.resource.models import Resource
    from app.modules.favorite.models import Favorite
    from app.modules.work.models import Work

#dto랑 Model의 차이점: dto는 table=True가 없음. Model은 있음.
class Member(BaseModel, table=True):
    __tablename__ = "members"

    led_projects: list["Project"] = Relationship(back_populates="leader")
    participated_projects: list["Project"] = Relationship(
        back_populates="members", link_model=ProjectMember
    )
    resources: list["Resource"] = Relationship(back_populates="member")
    favorites: list["Favorite"] = Relationship(back_populates="member")
    created_works: list["Work"] = Relationship(back_populates="author")

    id: UUID = Field(
        default_factory=uuid4,
        primary_key=True,
        nullable=False,
        description="회원 고유키"
    )

    session_version: int = Field(default=0, nullable=False, sa_column_kwargs={"server_default": "0"})

    # Notification list visibility only; independent of delivery and read status.
    hidden_categories: list[str] = Field(
        default_factory=list, sa_column=Column(JSONB, nullable=False, server_default="[]"),
    )
    unread_only: bool = Field(default=False, nullable=False, sa_column_kwargs={"server_default": false()})
    settings_version: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))

    role: MemberRole = Field(
        default=MemberRole.USER,
        sa_column=Column(
            Enum(
                MemberRole,
                name="memberrole",
                values_callable=lambda x: [e.value for e in x],
            ),
            nullable=False,
        )
    )

    provider: ProviderType = Field(
        default=ProviderType.LOCAL,
        sa_column=Column(
            Enum(
                ProviderType,
                name="providertype",
                values_callable=lambda x: [e.value for e in x],
            ),
            nullable=False,
        ),
        description="OAuth2 제공자"
    )

    provider_id: str | None = Field(
        default=None,
        nullable=True,
        description="OAuth2 고유키"
    )

    email: str = Field(
        unique=True,
        nullable=False,
        description="회원 이메일"
    )

    hashed_password: str | None = Field(
        default=None,
        nullable=True,
        description="회원 비밀번호"
    )

    username: str | None = Field(
        default=None,
        nullable=True,
        description="회원 사용자 이름"
    )

    organization: str | None = Field(
        default=None,
        nullable=True,
        description="회원 소속"
    )

    profile_url: str | None = Field(
        default=None,
        nullable=True,
        description="프로필 이미지 url"
    )

    detail: str | None = Field(
        default=None,
        nullable=True,
        description="회원 상태 메시지"
    )