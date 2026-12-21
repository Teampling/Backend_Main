"""Activity reads on the caller's session, after the work access check."""

from uuid import UUID

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from app.modules.revisions.models import pending_required
from app.modules.work.models import Work, WorkChecklist, WorkEvent
from app.modules.work.schemas import ActivityOut, EventOut


def latest_event(work_id: UUID, kind: str) -> Select[tuple[WorkEvent]]:
    return (
        select(WorkEvent)
        .where(col(WorkEvent.work_id) == work_id, col(WorkEvent.kind) == kind)
        .order_by(col(WorkEvent.created_at).desc(), col(WorkEvent.id).desc())
        .limit(1)
    )


async def load_activity(
    session: AsyncSession, work_id: UUID, latest_request: Select[tuple[WorkEvent]],
) -> ActivityOut:
    request = await session.scalar(
        latest_request.join(Work, col(Work.id) == col(WorkEvent.work_id))
        .where(col(Work.review_status) == "requested", col(Work.is_deleted) == False)
    )
    events = await session.scalars(
        select(WorkEvent).where(col(WorkEvent.work_id) == work_id)
        .order_by(col(WorkEvent.created_at), col(WorkEvent.id))
    )
    checklist = await session.get(WorkChecklist, work_id)
    return ActivityOut(
        events=[EventOut.model_validate(event) for event in events],
        checklist=checklist.items if checklist else [],
        review_request_id=request.id if request else None,
    )


async def has_pending_required(session: AsyncSession, work_id: UUID, *, open_only: bool) -> bool:
    return bool(await session.scalar(select(pending_required(work_id, open_only=open_only))))


async def result_version(session: AsyncSession, work_id: UUID) -> int | None:
    return await session.scalar(select(func.max(col(WorkEvent.version))).where(
        col(WorkEvent.work_id) == work_id, col(WorkEvent.kind) == "result",
    ))
