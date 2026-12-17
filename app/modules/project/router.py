from uuid import UUID
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Path, Query, Request, Response, status
from starlette.concurrency import run_in_threadpool

from app.modules.favorite.dependencies import FavoriteServiceDep
from app.modules.favorite.schemas import FavoriteIn, FavoriteOut
from app.modules.member.dependencies import CurrentMemberDep, OptionalMemberDep
from app.modules.project.dependencies import ProjectServiceDep, ProjectLeaderDep, ProjectParticipantDep
from app.core.exceptions import AppError
from app.modules.project.schemas import (
    InvitationPreview, InvitationPreviewIn, InvitationRecord, ProjectOut, ProjectCreateIn, ProjectUpdateIn,
    ProjectCoverOut, ProjectMemberOut, ProjectInviteIn, ProjectInvitationOut, ProjectTransferLeaderIn
)
from app.modules.work.attachments import MULTIPART, private_response, read_upload, render_image
from app.shared.schemas import ApiResponse, PageOut

router = APIRouter(prefix="/project", tags=["Project"])

@router.get(
    path="",
    response_model=ApiResponse[PageOut[ProjectOut]],
    summary="프로젝트 목록 조회",
    description="키워드, 날짜 범위, 페이지, 사이즈 조건으로 프로젝트 목록을 조회해요.",
)
async def list_projects(
        service: ProjectServiceDep,
        current_member: OptionalMemberDep,
        keyword: Annotated[str | None, Query(description="검색 키워드 (이름, 상세설명)", examples=["팀플"])] = None,
        start_after: Annotated[datetime | None, Query(description="조회 시작일 (이 날짜 이후 시작된 프로젝트)")] = None,
        end_before: Annotated[datetime | None, Query(description="조회 종료일 (이 날짜 이전 종료된 프로젝트)")] = None,
        page: Annotated[int, Query(ge=1, description="페이지 번호")] = 1,
        size: Annotated[int, Query(ge=1, le=100, description="페이지 크기")] = 50,
        include_deleted: Annotated[bool, Query(description="soft delete된 데이터 포함 여부")] = False,
):
    result = await service.list(
        keyword=keyword,
        start_after=start_after,
        end_before=end_before,
        page=page,
        size=size,
        include_deleted=include_deleted,
    )

    items = await service.present(result["items"], current_member.id if current_member else None)

    return ApiResponse.success(
        code="PROJECT_LIST_FETCHED",
        message="프로젝트 목록 조회 성공",
        data=PageOut[ProjectOut](
            items=items,
            page=result["page"],
            size=result["size"],
            total=result["total"],
        )
    )

@router.get(
    path="/me",
    response_model=ApiResponse[PageOut[ProjectOut]],
    summary="내 프로젝트 목록 조회",
    description="로그인한 사용자가 참여 중이거나 리더인 프로젝트 목록을 조회해요.",
)
async def list_my_projects(
        current_member: CurrentMemberDep,
        service: ProjectServiceDep,
        page: Annotated[int, Query(ge=1, description="페이지 번호")] = 1,
        size: Annotated[int, Query(ge=1, le=100, description="페이지 크기")] = 50,
):
    result = await service.list(
        member_id=current_member.id,
        page=page,
        size=size,
    )

    items = await service.present(result["items"], current_member.id)

    return ApiResponse.success(
        code="MY_PROJECT_LIST_FETCHED",
        message="내 프로젝트 목록 조회 성공",
        data=PageOut[ProjectOut](
            items=items,
            page=result["page"],
            size=result["size"],
            total=result["total"],
        )
    )

@router.get(
    path="/{project_id}",
    response_model=ApiResponse[ProjectOut],
    summary="프로젝트 단건 조회",
    description="project ID에 해당하는 프로젝트의 상세 정보를 조회해요.",
)
async def get_project(
        service: ProjectServiceDep,
        current_member: OptionalMemberDep,
        project_id: Annotated[UUID, Path(..., description="조회할 project의 id")],
        include_deleted: Annotated[bool, Query(description="soft delete된 데이터 포함 여부")] = False,
):
    project = await service.get(project_id, include_deleted=include_deleted)
    [data] = await service.present([project], current_member.id if current_member else None)

    return ApiResponse.success(
        code="PROJECT_FETCHED",
        message="Project 조회 성공",
        data=data
    )

@router.post(
    path="",
    response_model=ApiResponse[ProjectOut],
    status_code=status.HTTP_201_CREATED,
    summary="프로젝트 생성",
    description="프로젝트 생성 기능이에요.",
)
async def create_project(
        current_member: CurrentMemberDep,
        data: ProjectCreateIn,
        service: ProjectServiceDep,
):
    created = await service.create(
        actor_member_id=current_member.id,
        data=data
    )
    return ApiResponse.success(
        code="PROJECT_CREATED",
        message="프로젝트 생성 성공",
        data=ProjectOut.model_validate(created, update={"is_member": True, "is_leader": True})
    )

@router.patch(
    path="/{project_id}",
    response_model=ApiResponse[ProjectOut],
    summary="프로젝트 정보 수정",
    description="프로젝트 정보 수정 기능이에요."
)
async def update_project(
        service: ProjectServiceDep,
        project: ProjectLeaderDep,
        data: ProjectUpdateIn,
):
    updated = await service.update(
        project_id=project.id,
        data=data
    )
    return ApiResponse.success(
        code="PROJECT_UPDATED",
        message="project 수정 성공",
        data=(await service.present([updated], updated.leader_id))[0],
    )

@router.delete(
    path="/{project_id}",
    response_model=ApiResponse[None],
    summary="프로젝트 삭제",
    description="기존 프로젝트를 삭제해요. hard가 true면 완전 삭제, false면 soft delete 처리해요.",
)
async def delete_project(
        service: ProjectServiceDep,
        project: ProjectLeaderDep,
        hard: Annotated[bool, Query(description="true면 hard delete, false면 soft delete, example=False")] = False,
):
    await service.delete(
        project_id=project.id,
        hard=hard
    )
    return ApiResponse.success(
        code="PROJECT_DELETED",
        message="프로젝트 삭제 성공",
        data=None
    )

@router.post(
    path="/{project_id}/restore",
    response_model=ApiResponse[ProjectOut],
    summary="프로젝트 복구",
    description="삭제된 프로젝트를 복구해요.",
)
async def restore_project(
        service: ProjectServiceDep,
        project: ProjectLeaderDep,
):
    restored = await service.restore(project.id)
    return ApiResponse.success(
        code="PROJECT_RESTORED",
        message="프로젝트 복구 성공",
        data=(await service.present([restored], restored.leader_id))[0]
    )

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


@router.put(
    "/{project_id}/cover", response_model=ApiResponse[ProjectCoverOut], openapi_extra=MULTIPART,
    summary="프로젝트 커버 등록·교체", description="리더만 PNG, JPEG, WebP 이미지(최대 10MiB)를 올릴 수 있어요.",
)
async def upload_project_cover(
    project_id: UUID, request: Request, current_member: CurrentMemberDep, service: ProjectServiceDep,
):
    # Don't hold the project lock while waiting for the client or decoding the image.
    await service.require_cover_leader(project_id, current_member.id, lock=False)
    _, mime, data = await read_upload(request, images_only=True)
    rendered = await run_in_threadpool(
        render_image, mime, data, edges=(1600, 1280, 960, 640), max_bytes=1024 * 1024,
    )
    if rendered is None:
        raise AppError(415, "UNSUPPORTED_FILE", "PNG, JPEG, WebP 이미지가 필요해요.")
    cover_id = await service.set_cover(project_id, current_member.id, rendered)
    return ApiResponse.success(ProjectCoverOut(cover_id=cover_id))


@router.delete("/{project_id}/cover", response_model=ApiResponse[ProjectCoverOut])
async def delete_project_cover(project_id: UUID, current_member: CurrentMemberDep, service: ProjectServiceDep):
    await service.set_cover(project_id, current_member.id, None)
    return ApiResponse.success(ProjectCoverOut(cover_id=None))


@router.get("/{project_id}/cover", response_class=Response, responses={200: {"content": {"image/jpeg": {}}}})
async def get_project_cover(project_id: UUID, current_member: CurrentMemberDep, service: ProjectServiceDep):
    data = await service.get_cover(project_id, current_member.id)
    return private_response("cover.jpg", "image/jpeg", data)


@router.put("/{project_id}/favorite", response_model=ApiResponse[FavoriteOut])
async def set_project_favorite(
    project_id: UUID, data: FavoriteIn, current_member: CurrentMemberDep, service: FavoriteServiceDep,
):
    enabled = await service.favorite(project_id, current_member.id, data.favorite)
    return ApiResponse.success(data=FavoriteOut(project_id=project_id, is_favorite=enabled))


@router.post("/invite/preview", response_model=ApiResponse[InvitationPreview])
async def preview_project_invitation(
    service: ProjectServiceDep, current_member: CurrentMemberDep, payload: InvitationPreviewIn, response: Response,
):
    response.headers["Cache-Control"] = "private, no-store"
    return ApiResponse.success(data=await service.preview_invitation(payload.token, current_member.id))


@router.get("/{project_id}/invitations", response_model=ApiResponse[list[InvitationRecord]])
async def list_project_invitations(service: ProjectServiceDep, project: ProjectLeaderDep, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return ApiResponse.success(data=await service.invitations(project.id))


@router.post("/{project_id}/invitations/{invitation_id}/resend", response_model=ApiResponse[ProjectInvitationOut])
async def resend_project_invitation(service: ProjectServiceDep, project: ProjectLeaderDep, invitation_id: UUID):
    invitation = await service.manage_invitation(project.id, invitation_id, resend=True)
    return ApiResponse.success(data=ProjectInvitationOut.model_validate(invitation))


@router.delete("/{project_id}/invitations/{invitation_id}", response_model=ApiResponse[ProjectInvitationOut])
async def cancel_project_invitation(service: ProjectServiceDep, project: ProjectLeaderDep, invitation_id: UUID):
    invitation = await service.manage_invitation(project.id, invitation_id, resend=False)
    return ApiResponse.success(data=ProjectInvitationOut.model_validate(invitation))
