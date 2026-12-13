from typing import Annotated
from uuid import UUID

from fastapi import Depends
from sqlalchemy import select

from app.core.database import DbSessionDep
from app.core.exceptions import AppError
from app.modules.member.dependencies import CurrentMemberDep
from app.modules.project.models import Project, ProjectMember
from app.modules.work.repository import WorkRepository
from app.modules.work.service import WorkService


def get_work_service(session: DbSessionDep) -> WorkService:
    repository = WorkRepository(session)
    return WorkService(session, repository)


WorkServiceDep = Annotated[WorkService, Depends(get_work_service)]


async def active_project(project_id: UUID, current_member: CurrentMemberDep, session: DbSessionDep) -> Project:
    # Shared locks keep removal/leadership changes from racing a work mutation.
    project = await session.scalar(select(Project).where(
        Project.id == project_id, Project.is_deleted.is_(False)
    ).with_for_update(read=True))
    if not project:
        raise AppError.not_found("프로젝트")
    if project.leader_id != current_member.id:
        member = await session.scalar(select(ProjectMember.member_id).where(
            ProjectMember.project_id == project_id, ProjectMember.member_id == current_member.id
        ).with_for_update(read=True))
        if not member:
            raise AppError.forbidden("해당 프로젝트의 참여자가 아닙니다.")
    return project


ProjectParticipantDep = Annotated[Project, Depends(active_project)]