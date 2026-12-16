from uuid import UUID, uuid4

from pydantic import AwareDatetime
from sqlalchemy import SmallInteger, Column, Enum
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy_utc import UtcDateTime
from sqlmodel import Field, Relationship

from app.shared.enums import NotificationEventType, NotificationTargetType
from app.shared.models.base import BaseModel


# Shared with the previous release. New action names go in action_type.
LEGACY_TYPES = frozenset({
    "notice_created", "notice_updated", "work_assigned", "work_status_changed", "project_invited",
    "project_member_joined", "project_invitation_declined", "project_member_removed", "project_leadership_transferred",
})


def storage_type(event_type: NotificationEventType) -> str:
    return event_type.value if event_type.value in LEGACY_TYPES else "work_status_changed"


def event_column():
    return Column(Enum(*sorted(LEGACY_TYPES), name="notificationeventtype"), nullable=False)


class Notification(BaseModel, table=True):
    __tablename__ = "notifications"

    id: UUID = Field(
        default_factory=uuid4,
        primary_key=True,
        nullable=False,
        description="알림 고유키"
    )

    title: str = Field(
        nullable=False,
        description="알림 제목"
    )

    detail: str = Field(
        nullable=True,
        description="알림 내용"
    )

    event_type: str = Field(sa_column=event_column())
    action_type: str | None = None

    target_type: int = Field(
        sa_type=SmallInteger,
        nullable=False,
        default=0,
        description="알림 대상 유형(0: 프로젝트, 1: 작업, 2: 공지, 3: 초대, 4: 기타)"
    )

    target_id: UUID | None = Field(
        default=None,
        nullable=True,
        description="알림 대상 고유키"
    )

    project_id: UUID | None = Field(
        default=None,
        nullable=True,
        description="알림이 속한 프로젝트 고유키"
    )

    @property
    def public_event_type(self) -> NotificationEventType:
        return NotificationEventType(self.action_type or self.event_type)

    def public_target(self) -> tuple[int, UUID | None]:
        if self.public_event_type == NotificationEventType.PROJECT_INVITED:
            return NotificationTargetType.PROJECT.value, self.project_id
        return self.target_type, self.target_id

class NotificationRecipient(BaseModel, table=True):
    __tablename__ = "notification_recipients"

    notification: "Notification" = Relationship()

    notification_id: UUID = Field(
        foreign_key="notifications.id",
        description="알림 고유키",
        primary_key=True,
    )

    member_id: UUID = Field(
        foreign_key="members.id",
        description="회원 고유키",
        primary_key=True,
    )

    read_at: AwareDatetime | None = Field(
        default=None,
        sa_type=UtcDateTime,
    )

class OutboxEvent(BaseModel, table=True):
    __tablename__ = "outbox_events"

    id: UUID = Field(
        default_factory=uuid4,
        primary_key=True,
        nullable=False,
        description="알림 발행 대기함 고유키"
    )

    event_type: str = Field(sa_column=event_column())

    payload: dict = Field(
        sa_column=Column(JSONB, nullable=False),
        description="발행할 내용 (받는 대상 / 제목 / 본문 등)"
    )

    dispatched_at: AwareDatetime | None = Field(
        default=None,
        sa_type=UtcDateTime,
    )

    attempts: int = Field(
        default=0,
        description="실패 재시도 횟수 카운트"
    )
