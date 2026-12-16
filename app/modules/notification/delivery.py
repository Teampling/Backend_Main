"""Postgres is the inbox. Redis invalidations never determine whether mail exists."""
import asyncio
import logging
from datetime import datetime
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.enums import NotificationEventType as Kind, NotificationTargetType as Target
from .activity import lock_active_delivery_accounts, lock_delivery_recipients
from .models import Notification, NotificationRecipient, storage_type
from .realtime import notification_manager

logger = logging.getLogger(__name__)
Delivery = tuple[list[UUID], dict]
OUTSIDE_PROJECT = {Kind.PROJECT_INVITED, Kind.PROJECT_MEMBER_REMOVED, Kind.INVITATION_CANCELLED}


async def persist(session: AsyncSession, key: UUID, payload: dict, created_at: datetime | None = None) -> Delivery | None:
    """Insert a logical event and all recipients exactly once in the caller's transaction."""
    kind = Kind(payload.get('action_type') or payload['event_type'])
    stored_type = storage_type(kind)
    target = Target(payload['target_type'])
    project = UUID(payload['project_id']) if payload.get('project_id') else None
    target_id = UUID(payload['target_id']) if payload.get('target_id') else None
    ids = {UUID(value) for value in payload['recipient_ids']}
    if project and kind not in OUTSIDE_PROJECT:
        ids = await lock_delivery_recipients(session, project, ids)
    else:
        ids = await lock_active_delivery_accounts(session, ids)
    if not ids:
        return None
    if kind == Kind.PROJECT_INVITED and target == Target.INVITATION and payload.get('invitation_sent_at'):
        created_at = datetime.fromisoformat(payload['invitation_sent_at'])
    stmt = insert(Notification).values(
        id=key, event_type=stored_type, action_type=kind.value if stored_type != kind.value else None,
        target_type=target.value, target_id=target_id,
        project_id=project, title=payload['title'], detail=payload.get('detail'),
        **({'created_at': created_at} if created_at else {}),
    ).on_conflict_do_nothing(index_elements=['id']).returning(Notification)
    notice = await session.scalar(stmt)
    if not notice:
        return None
    await session.execute(insert(NotificationRecipient), [
        {'notification_id': key, 'member_id': member} for member in ids
    ])
    public_type, public_id = notice.public_target()
    return sorted(ids), {
        'notification_id': str(key), 'event_type': kind.value, 'title': notice.title, 'detail': notice.detail,
        'target_type': public_type, 'target_id': str(public_id) if public_id else None,
        'project_id': str(project) if project else None, 'created_at': notice.created_at.isoformat(),
    }


async def broadcast(delivery: Delivery | None) -> None:
    if not delivery:
        return
    members, message = delivery

    async def notify(member: UUID):
        try:
            await asyncio.wait_for(notification_manager.publish(member, message), timeout=2)
        except Exception:
            logger.warning('Inbox saved; live invalidation unavailable: %s', message['notification_id'])

    for start in range(0, len(members), 32):
        await asyncio.gather(*(notify(member) for member in members[start:start + 32]))
