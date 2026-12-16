"""Transactional in-app actions; the caller owns the transaction."""
from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import select, union
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from app.modules.member.models import Member
from app.modules.project.models import Project, ProjectMember
from app.modules.notification.repository import OutboxEventRepository
from app.shared.enums import NotificationEventType, NotificationTargetType


def target_for(kind: str) -> NotificationTargetType:
    if kind.startswith(('work_', 'review_', 'revision_', 'dependency_')):
        return NotificationTargetType.WORK
    if kind.startswith('notice_'):
        return NotificationTargetType.NOTICE
    if kind.startswith(('submission_', 'project_')):
        return NotificationTargetType.PROJECT
    return NotificationTargetType.OTHER


async def active_recipients(session: AsyncSession, project_id: UUID, candidates: Iterable[UUID] | None):
    leader = select(Project.leader_id).where(Project.id == project_id, Project.is_deleted.is_(False))
    members = select(ProjectMember.member_id).join(Project, Project.id == ProjectMember.project_id).where(
        ProjectMember.project_id == project_id, Project.is_deleted.is_(False))
    stmt = select(Member.id).where(Member.id.in_(union(leader, members)), Member.is_deleted.is_(False))
    if candidates is not None:
        stmt = stmt.where(Member.id.in_(set(candidates)))
    return set(await session.scalars(stmt))


async def lock_delivery_recipients(session: AsyncSession, project_id: UUID, candidates: set[UUID]) -> set[UUID]:
    # Match the application mutation order (project, membership, account).
    # An uncommitted DELETE of the membership cannot win after this check.
    leader = await session.scalar(select(col(Project.leader_id)).where(
        col(Project.id) == project_id, col(Project.is_deleted).is_(False),
    ).with_for_update(read=True))
    if leader is None:
        return set()
    members = await session.scalars(select(col(ProjectMember.member_id)).where(
        col(ProjectMember.project_id) == project_id, col(ProjectMember.member_id).in_(candidates),
    ).order_by(col(ProjectMember.member_id)).with_for_update(read=True))
    return await lock_active_delivery_accounts(session, (set(members) | {leader}) & candidates)


async def lock_active_delivery_accounts(session: AsyncSession, ids: set[UUID]) -> set[UUID]:
    if not ids:
        return set()
    return set(await session.scalars(select(col(Member.id)).where(
        col(Member.id).in_(ids), col(Member.is_deleted).is_(False),
    ).order_by(col(Member.id)).with_for_update(read=True)))


async def emit(session: AsyncSession, kind: str, *, project_id: UUID, actor_id: UUID | None,
               recipients: Iterable[UUID] | None, title: str, detail: str | None = None,
               target_id: UUID | None = None):
    """None addresses the team, an empty collection never does."""
    candidates = None if recipients is None else set(recipients) - {actor_id, None}
    if candidates == set():
        return None
    members = await active_recipients(session, project_id, candidates)
    members.discard(actor_id)
    if not members:
        return None
    return OutboxEventRepository(session).enqueue(
        event_type=NotificationEventType(kind), title=title, detail=detail,
        target_type=target_for(kind), target_id=target_id, project_id=project_id,
        recipient_ids=sorted(members),
    )
