from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from app.core.database import DbSessionDep
from app.core.exceptions import AppError
from app.modules.coordination.inbox import member_inbox
from app.modules.coordination.models import OfflineEvidence
from app.modules.coordination.schemas import OfflineDecision, OfflineIn, OfflineUpdate, RequestDecision, RequestIn
from app.modules.coordination.service import CoordinationService, conflict, lock_active_account
from app.modules.member.dependencies import CurrentMemberDep
from app.modules.project.models import Project, ProjectMember
from app.modules.work.dependencies import ProjectParticipantDep
from app.shared.schemas import ApiResponse

router = APIRouter(tags=["Coordination"])
project_router = APIRouter(prefix="/project/{project_id}/coordination")


@router.get("/coordination/inbox")
async def inbox(current_member: CurrentMemberDep, session: DbSessionDep):
    return ApiResponse.success(await member_inbox(session, current_member.id))


async def read_service(project: ProjectParticipantDep, current_member: CurrentMemberDep, session: DbSessionDep):
    return CoordinationService(session, project, current_member.id)


async def write_service(project_id: UUID, current_member: CurrentMemberDep, session: DbSessionDep):
    # Use a single project write lock from the start, without upgrading a shared lock.
    project = await session.scalar(select(Project).where(
        Project.id == project_id, Project.is_deleted.is_(False),
    ).with_for_update())
    if not project:
        raise AppError.not_found("프로젝트")
    if project.leader_id != current_member.id:
        member = await session.scalar(select(ProjectMember.member_id).where(
            ProjectMember.project_id == project_id, ProjectMember.member_id == current_member.id,
        ).with_for_update(read=True))
        if not member:
            raise AppError.forbidden("해당 프로젝트의 참여자가 아닙니다.")
    if not await lock_active_account(session, current_member.id):
        raise AppError.unauthorized("삭제된 사용자입니다.")
    return CoordinationService(session, project, current_member.id)


ReadService = Annotated[CoordinationService, Depends(read_service)]
WriteService = Annotated[CoordinationService, Depends(write_service)]


@project_router.get("")
async def snapshot(service: ReadService):
    return ApiResponse.success(await service.snapshot())


@project_router.put("/dependencies/{work_id}/{upstream_id}")
async def add_dependency(work_id: UUID, upstream_id: UUID, service: WriteService):
    await service.dependency(work_id, upstream_id, remove=False)
    return ApiResponse.success(None)


@project_router.delete("/dependencies/{work_id}/{upstream_id}")
async def remove_dependency(work_id: UUID, upstream_id: UUID, service: WriteService):
    await service.dependency(work_id, upstream_id, remove=True)
    return ApiResponse.success(None)


@project_router.post("/requests", status_code=201)
async def send_request(data: RequestIn, service: WriteService):
    return ApiResponse.success(await service.create_request(data))


@project_router.patch("/requests/{request_id}")
async def decide_request(request_id: UUID, data: RequestDecision, service: WriteService):
    return ApiResponse.success(await service.decide_request(request_id, data.action))


@project_router.post("/offline", status_code=201)
async def create_offline(data: OfflineIn, service: WriteService):
    await service.require_peer(data.reviewer_id)
    item = OfflineEvidence(project_id=service.project.id, owner_id=service.actor, **data.model_dump())
    service.session.add(item)
    item_id = item.id
    await service.notify_offline(item)
    await service.session.commit()
    return ApiResponse.success(item_id)


@project_router.put("/offline/{item_id}")
async def revise_offline(item_id: UUID, data: OfflineUpdate, service: WriteService):
    item = await service.offline(item_id, reviewer=False, version=data.version)
    await service.require_peer(data.reviewer_id)
    item.title, item.summary, item.reviewer_id = data.title, data.summary, data.reviewer_id
    item.version += 1
    item.status, item.correction = "pending", ""
    await service.notify_offline(item)
    await service.session.commit()
    return ApiResponse.success(None)


@project_router.delete("/offline/{item_id}")
async def delete_offline(item_id: UUID, version: Annotated[int, Query(ge=1)], service: WriteService):
    item = await service.offline(item_id, reviewer=False, version=version)
    await service.session.delete(item)
    await service.session.commit()
    return ApiResponse.success(None)


@project_router.patch("/offline/{item_id}/review")
async def review_offline(item_id: UUID, data: OfflineDecision, service: WriteService):
    item = await service.offline(item_id, reviewer=True, version=data.version)
    await service.require_peer(item.owner_id)
    if item.status != "pending":
        raise conflict("이미 확인한 기여 기록이에요.")
    item.version += 1
    item.status = "confirmed" if data.action == "confirm" else "correction"
    item.correction = data.correction if data.action == "correct" else ""
    await service.notify_offline(item)
    await service.session.commit()
    return ApiResponse.success(None)

router.include_router(project_router)
