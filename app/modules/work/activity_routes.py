from uuid import UUID

from fastapi import APIRouter, Request, Response

from app.modules.member.dependencies import CurrentMemberDep
from app.modules.work.attachments import MULTIPART, private_response, read_upload
from app.modules.work.dependencies import ProjectParticipantDep, WorkServiceDep
from app.modules.work.schemas import ActivityIn, ActivityOut, ChecklistIn, ChecklistOut, EventOut, WorkOut
from app.shared.schemas import ApiResponse

router = APIRouter()


@router.get("/{work_id}/activity", response_model=ApiResponse[ActivityOut])
async def get_activity(project: ProjectParticipantDep, service: WorkServiceDep, work_id: UUID):
    return ApiResponse.success(await service.activity(project.id, work_id))


@router.post("/{work_id}/activity", response_model=ApiResponse[EventOut])
async def post_activity(project: ProjectParticipantDep, service: WorkServiceDep,
                        current_member: CurrentMemberDep, work_id: UUID, data: ActivityIn):
    return ApiResponse.success(await service.post_activity(project.id, work_id, current_member.id, data))


@router.put("/{work_id}/checklist", response_model=ApiResponse[list[ChecklistOut]])
async def replace_checklist(project: ProjectParticipantDep, service: WorkServiceDep,
                            current_member: CurrentMemberDep, work_id: UUID, data: ChecklistIn):
    return ApiResponse.success(await service.checklist(project.id, work_id, current_member.id, data))


@router.post("/{work_id}/handover", response_model=ApiResponse[WorkOut])
async def handover(project: ProjectParticipantDep, service: WorkServiceDep,
                   current_member: CurrentMemberDep, work_id: UUID):
    work = await service.handover(project.id, work_id, current_member.id, project.leader_id)
    return ApiResponse.success(WorkOut.model_validate(work))


@router.post("/{work_id}/attachments", response_model=ApiResponse[EventOut], openapi_extra=MULTIPART)
async def upload_attachment(project: ProjectParticipantDep, service: WorkServiceDep,
                            current_member: CurrentMemberDep, work_id: UUID, request: Request):
    filename, mime, data = await read_upload(request)
    result = await service.attach(project.id, work_id, current_member.id, filename, mime, data)
    return ApiResponse.success(result)


@router.get("/{work_id}/attachments/{attachment_id}", response_class=Response)
async def download_attachment(project: ProjectParticipantDep, service: WorkServiceDep,
                              work_id: UUID, attachment_id: UUID):
    return private_response(*await service.download(project.id, work_id, attachment_id))


@router.get(
    "/{work_id}/attachments/{attachment_id}/thumbnail",
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}}}},
)
async def download_attachment_thumbnail(project: ProjectParticipantDep, service: WorkServiceDep,
                                        work_id: UUID, attachment_id: UUID):
    return private_response(*await service.thumbnail(project.id, work_id, attachment_id))
