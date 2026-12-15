from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlmodel import select

from app.modules.notification.models import OutboxEvent, Notification, NotificationRecipient, storage_type
from app.modules.notification.schemas import InvitationNotification
from app.modules.project.models import Project, ProjectInvitation, ProjectMember, invitation_status
from app.shared.enums import InvitationStatus, NotificationEventType, NotificationTargetType


def invitation_for_notification(
    invite: ProjectInvitation, *, now: datetime, notified_at: datetime,
    legacy: bool, project_deleted: bool, is_member: bool,
) -> InvitationNotification:
    unavailable = InvitationNotification("unavailable")
    if invite.is_deleted or (legacy and (invite.sent_at or invite.created_at) > notified_at):
        return unavailable

    status = invitation_status(invite, now)
    if status != InvitationStatus.PENDING:
        return InvitationNotification(status)
    if project_deleted or is_member:
        return unavailable
    # Legacy notifications lack a send snapshot; a later update may have rotated the token.
    if legacy and invite.sent_at is not None and invite.updated_at != invite.created_at:
        return unavailable
    return InvitationNotification(status, invite.token)


class NotificationRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(
            self,
            *,
            event_type: NotificationEventType,
            title: str,
            detail: str | None,
            target_type: NotificationTargetType,
            target_id: UUID | None,
            project_id: UUID | None,
            recipient_ids: list[UUID],
            created_at: datetime | None = None,
    ) -> Notification:
        stored_type = storage_type(event_type)
        notification = Notification(
            event_type=stored_type,
            action_type=event_type.value if stored_type != event_type.value else None,
            title=title,
            detail=detail,
            target_type=int(target_type.value),
            target_id=target_id,
            project_id=project_id,
            created_at=created_at,
        )
        self.session.add(notification)
        await self.session.flush()
        await self.session.refresh(notification)

        for member_id in dict.fromkeys(recipient_ids):
            self.session.add(NotificationRecipient(notification_id=notification.id, member_id=member_id))

        return notification

    async def list_by_member(
            self,
            member_id: UUID,
            *,
            offset: int = 0,
            limit: int = 100,
            unread_only: bool = False,
    ) -> list[NotificationRecipient]:
        stmt = (
            select(NotificationRecipient)
            .where(
                NotificationRecipient.member_id == member_id,
                NotificationRecipient.is_deleted == False,
            )
            .options(selectinload(NotificationRecipient.notification))
            .order_by(NotificationRecipient.created_at.desc(), NotificationRecipient.notification_id.desc())
            .offset(offset)
            .limit(limit)
        )

        if unread_only:
            stmt = stmt.where(NotificationRecipient.read_at.is_(None))

        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def invitation_states(
        self, member_id: UUID, items: list[NotificationRecipient],
    ) -> dict[UUID, InvitationNotification]:
        unavailable = InvitationNotification("unavailable")
        states = {
            row.notification_id: unavailable for row in items
            if row.member_id == member_id and row.notification.event_type == NotificationEventType.PROJECT_INVITED
        }
        if not states:
            return states

        legacy = and_(
            Notification.target_type == NotificationTargetType.PROJECT,
            or_(Notification.target_id == Project.id, Notification.target_id.is_(None)),
        )
        joined = select(ProjectMember).where(
            ProjectMember.project_id == Project.id, ProjectMember.member_id == member_id,
        ).exists()
        stmt = (
            select(Notification.id, Notification.created_at, legacy.label("legacy"),
                   ProjectInvitation, Project.is_deleted, (Project.leader_id == member_id) | joined)
            .join(Project, Project.id == Notification.project_id)
            .join(ProjectInvitation, and_(
                ProjectInvitation.project_id == Project.id,
                ProjectInvitation.member_id == member_id,
                or_(
                    and_(Notification.target_type == NotificationTargetType.INVITATION,
                         Notification.target_id == ProjectInvitation.id,
                         Notification.created_at == ProjectInvitation.sent_at),
                    and_(legacy, ProjectInvitation.created_at <= Notification.created_at),
                ),
            ))
            .where(Notification.id.in_(states))
        )

        now = datetime.now(timezone.utc)
        matched = set()
        for key, created_at, is_legacy, invite, project_deleted, is_member in await self.session.execute(stmt):
            # A legacy row predating a newer invitation can still resolve to its original invite.
            # If multiple invitations already existed, delivery time alone cannot distinguish them.
            if key in matched:
                states[key] = unavailable
                continue
            matched.add(key)
            states[key] = invitation_for_notification(
                invite, now=now, notified_at=created_at, legacy=is_legacy,
                project_deleted=project_deleted, is_member=is_member,
            )
        return states

    async def count_by_member(
            self,
            member_id: UUID,
            *,
            unread_only: bool = False,
    ) -> int:
        stmt = (
            select(func.count())
            .select_from(NotificationRecipient)
            .where(
                NotificationRecipient.member_id == member_id,
                NotificationRecipient.is_deleted == False,
            )
        )

        if unread_only:
            stmt = stmt.where(NotificationRecipient.read_at.is_(None))

        result = await self.session.execute(stmt)
        return result.scalar_one()

    async def get_recipient(
            self,
            member_id: UUID,
            notification_id: UUID,
    ) -> NotificationRecipient | None:
        stmt = select(NotificationRecipient).where(
            NotificationRecipient.member_id == member_id,
            NotificationRecipient.notification_id == notification_id,
            NotificationRecipient.is_deleted == False,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def mark_all_read(self, member_id: UUID) -> int:
        stmt = (
            update(NotificationRecipient)
            .where(
                NotificationRecipient.member_id == member_id,
                NotificationRecipient.read_at.is_(None),
                NotificationRecipient.is_deleted == False,
            )
            .values(read_at=datetime.now(timezone.utc))
        )
        result = await self.session.execute(stmt)
        return result.rowcount

class OutboxEventRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    def enqueue(
            self,
            *,
            event_type: NotificationEventType,
            title: str,
            detail: str | None,
            target_type: int,
            target_id: UUID | None,
            project_id: UUID | None,
            recipient_ids: list[UUID],
            invitation_sent_at: datetime | None = None,
    ) -> OutboxEvent:
        key = uuid4()
        stored_type = storage_type(event_type)
        event = OutboxEvent(
            id=key,
            event_type=stored_type,
            payload={
                "delivery_id": str(key),
                "event_type": stored_type,
                "title": title,
                "detail": detail,
                "target_type": int(target_type),
                "target_id": str(target_id) if target_id else None,
                "project_id": str(project_id) if project_id else None,
                "recipient_ids": [str(member_id) for member_id in dict.fromkeys(recipient_ids)],
            },
        )
        if stored_type != event_type.value:
            event.payload["action_type"] = event_type.value
        if invitation_sent_at is not None:
            event.payload["invitation_sent_at"] = invitation_sent_at.isoformat()
        self.session.add(event)
        return event

    async def get_undispatched(self, limit: int = 100) -> list[OutboxEvent]:
        stmt = (
            select(OutboxEvent)
            .where(OutboxEvent.dispatched_at.is_(None))
            .order_by(OutboxEvent.attempts, OutboxEvent.created_at, OutboxEvent.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def mark_dispatched(self, event: OutboxEvent) -> None:
        event.dispatched_at = datetime.now(timezone.utc)
        self.session.add(event)

    async def mark_failed(self, event: OutboxEvent) -> None:
        event.attempts += 1
        self.session.add(event)