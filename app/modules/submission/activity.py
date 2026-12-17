from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from app.modules.notification.activity import emit
from app.modules.project.models import Project
from app.modules.work.models import Work

from .models import SubmissionPlan


async def notify_evidence_invalidated(session: AsyncSession, work: Work, actor: UUID) -> None:
    # The caller already holds the work lock. Checklist saves lock linked work before
    # writing, so a plain plan read avoids taking a project lock in reverse order.
    plan = await session.get(SubmissionPlan, work.project_id)
    if plan is None or not any(item["work_id"] == str(work.id) for item in plan.plan["conditions"]):
        return
    lead = await session.scalar(select(Project.leader_id).where(Project.id == work.project_id))
    recipients = [lead] if lead is not None else []
    recipients.extend(UUID(plan.plan[key]) for key in ("submitter_id", "backup_id") if plan.plan.get(key))
    await emit(session, "submission_invalidated", project_id=work.project_id, actor_id=actor,
               recipients=recipients, title=work.title, detail="제출 조건에 연결된 작업 결과를 다시 확인해 주세요.",
               target_id=work.project_id)