from uuid import UUID
from typing import Annotated

from fastapi import APIRouter, Path, Query, Response

from app.modules.member.dependencies import CurrentMemberDep
from app.modules.project.dependencies import ProjectServiceDep, ProjectLeaderDep, ProjectParticipantDep
from app.core.exceptions import AppError
from app.modules.project.schemas import (
    InvitationPreviewIn,
    ProjectOut,
    ProjectMemberOut,
    ProjectInviteIn,
    ProjectInvitationOut,
    ProjectTransferLeaderIn,
)
from app.shared.schemas import ApiResponse

router = APIRouter()


@router.get(
    path="/{project_id}/members",
    response_model=ApiResponse[list[ProjectMemberOut]],
    summary="프로젝트 멤버 목록 조회",
    description="해당 프로젝트에 참여 중인 모든 멤버 목록을 조회해요.",
)
async def list_project_members(
        service: ProjectServiceDep,
        project: ProjectParticipantDep,
):
    members = await service.list_members(project.id)
    return ApiResponse.success(
        code="PROJECT_MEMBERS_FETCHED",
        message="프로젝트 멤버 목록 조회 성공",
        data=[ProjectMemberOut(**m) for m in members]
    )

@router.post(
    path="/{project_id}/invite",
    response_model=ApiResponse[ProjectInvitationOut],
    summary="프로젝트 멤버 초대",
    description="이메일을 통해 프로젝트 멤버를 초대해요.",
)
async def invite_project_member(
        service: ProjectServiceDep,
        project: ProjectLeaderDep,
        data: ProjectInviteIn,
):
    invitation = await service.invite_member(project.id, data.member_id)
    return ApiResponse.success(
        code="PROJECT_MEMBER_INVITED",
        message="초대장을 발송했어요.",
        data=ProjectInvitationOut.model_validate(invitation)
    )

@router.post(
    path="/invite/accept",
    response_model=ApiResponse[ProjectInvitationOut],
    summary="프로젝트 초대 수락",
    description="전송된 토큰을 사용하여 프로젝트 초대를 수락해요.",
)
async def accept_project_invitation(
        service: ProjectServiceDep,
        current_member: CurrentMemberDep,
        response: Response,
        payload: InvitationPreviewIn | None = None,
        token: Annotated[str | None, Query(description="이전 클라이언트용 토큰")] = None,
):
    response.headers["Cache-Control"] = "private, no-store"
    value = payload.token if payload else token
    if not value:
        raise AppError.bad_request("초대 토큰이 필요해요.")
    invitation = await service.answer_invitation(value, current_member.id, accept=True)
    return ApiResponse.success(
        code="PROJECT_INVITATION_ACCEPTED",
        message="프로젝트 초대를 수락했어요.",
        data=ProjectInvitationOut.model_validate(invitation)
    )

@router.post(
    path="/invite/decline",
    response_model=ApiResponse[ProjectInvitationOut],
    summary="프로젝트 초대 거절",
    description="전송된 토큰을 사용하여 프로젝트 초대를 거절해요.",
)
async def decline_project_invitation(
        service: ProjectServiceDep,
        current_member: CurrentMemberDep,
        response: Response,
        payload: InvitationPreviewIn | None = None,
        token: Annotated[str | None, Query(description="이전 클라이언트용 토큰")] = None,
):
    response.headers["Cache-Control"] = "private, no-store"
    value = payload.token if payload else token
    if not value:
        raise AppError.bad_request("초대 토큰이 필요해요.")
    invitation = await service.answer_invitation(value, current_member.id, accept=False)
    return ApiResponse.success(
        code="PROJECT_INVITATION_DECLINED",
        message="프로젝트 초대를 거절했어요.",
        data=ProjectInvitationOut.model_validate(invitation)
    )

@router.delete(
    path="/{project_id}/members/{member_id}",
    response_model=ApiResponse[None],
    summary="프로젝트 멤버 퇴출",
    description="프로젝트에서 특정 멤버를 퇴출해요. 리더만 가능해요.",
)
async def remove_project_member(
        service: ProjectServiceDep,
        project: ProjectLeaderDep,
        member_id: Annotated[UUID, Path(..., description="퇴출할 멤버의 ID")],
):
    await service.remove_member(project.id, member_id)
    return ApiResponse.success(
        code="PROJECT_MEMBER_REMOVED",
        message="멤버를 퇴출시켰어요.",
        data=None
    )

@router.delete(
    path="/{project_id}/leave",
    response_model=ApiResponse[None],
    summary="프로젝트 자진 탈퇴",
    description="참여 중인 프로젝트에서 자진 탈퇴해요.",
)
async def leave_project(
        service: ProjectServiceDep,
        current_member: CurrentMemberDep,
        project_id: Annotated[UUID, Path(..., description="탈퇴할 프로젝트의 ID")],
):
    await service.leave_project(project_id, current_member.id)
    return ApiResponse.success(
        code="PROJECT_LEFT",
        message="프로젝트에서 탈퇴했어요.",
        data=None
    )

@router.patch(
    path="/{project_id}/leader",
    response_model=ApiResponse[ProjectOut],
    summary="프로젝트 리더 위임",
    description="현재 프로젝트 리더가 다른 프로젝트 멤버에게 리더 권한을 위임해요.",
)
async def transfer_project_leadership(
    service: ProjectServiceDep,
    current_member: CurrentMemberDep,
    project: ProjectLeaderDep,
    data: ProjectTransferLeaderIn,
):
    actor_id = current_member.id
    updated = await service.transfer_leader(
        project_id=project.id,
        actor_member_id=current_member.id,
        new_leader_member_id=data.member_id,
    )

    [result] = await service.present([updated], actor_id)

    return ApiResponse.success(
        code="PROJECT_LEADERSHIP_TRANSFERRED",
        message="프로젝트 리더를 위임했어요.",
        data=result,
    )
