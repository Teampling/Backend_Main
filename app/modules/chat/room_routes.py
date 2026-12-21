from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query

from app.modules.chat.dependencies import ChatServiceDep
from app.modules.chat.service import manager
from app.modules.chat.schemas import ChatRoomOut, ChatMessageOut, DirectChatRoomCreateIn
from app.modules.member.dependencies import CurrentMemberDep
from app.modules.project.dependencies import ProjectParticipantDep
from app.shared.schemas import ApiResponse

router = APIRouter()


@router.get(
    path="/projects/{project_id}/rooms",
    response_model=ApiResponse[list[ChatRoomOut]],
    summary="채팅방 목록 조회",
    description="프로젝트 내에서 현재 회원이 참여 중인 채팅방 목록을 조회해요.",
)
async def list_rooms(
        service: ChatServiceDep,
        current_member: CurrentMemberDep,
        _project: ProjectParticipantDep,
        project_id: Annotated[UUID, Path(description="조회할 프로젝트 ID")],
):
    rooms = await service.list_rooms(project_id, current_member.id)
    return ApiResponse.success(
        code="CHAT_ROOM_LIST_FETCHED",
        message="채팅방 목록 조회 성공",
        data=rooms,
    )


@router.post(
    path="/projects/{project_id}/rooms/direct",
    response_model=ApiResponse[ChatRoomOut],
    summary="1:1 채팅방 생성",
    description="1:1 채팅방을 생성하거나 기존 방을 반환해요.",
)
async def create_direct_room(
        service: ChatServiceDep,
        current_member: CurrentMemberDep,
        _project: ProjectParticipantDep,
        project_id: Annotated[UUID, Path(description="프로젝트 ID")],
        data: DirectChatRoomCreateIn,
):
    room = await service.get_or_create_direct_room(project_id, current_member.id, data.target_member_id)

    await manager.publish_project(project_id, {
        "type": "room_created",
        "data": {
            "room": ChatRoomOut.model_validate(room).model_dump(mode="json"),
            "member_ids": [str(member.id) for member in room.members],
        },
    })
    return ApiResponse.success(
        code="CHAT_DIRECT_ROOM_CREATED",
        message="1:1 채팅방 생성 성공",
        data=ChatRoomOut.model_validate(room),
    )


@router.get(
    path="/rooms/{room_id}/messages",
    response_model=ApiResponse[list[ChatMessageOut]],
    summary="채팅 이력 조회",
    description="채팅방의 메시지 이력을 페이지네이션으로 조회해요.",
)
async def get_messages(
        service: ChatServiceDep,
        current_member: CurrentMemberDep,
        room_id: Annotated[UUID, Path(description="채팅방 ID")],
        limit: Annotated[int, Query(ge=1, le=100, description="조회 개수")] = 50,
        offset: Annotated[int, Query(ge=0, description="조회 시작 위치")] = 0,
        q: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
        around_id: UUID | None = None,
):
    messages = await service.get_history(room_id, current_member.id, limit, offset, q=q, around_id=around_id)
    return ApiResponse.success(
        code="CHAT_MESSAGE_LIST_FETCHED",
        message="채팅 이력 조회 성공",
        data=[ChatMessageOut.model_validate(message) for message in messages],
    )


@router.delete(
    path="/rooms/{room_id}",
    response_model=ApiResponse[None],
    summary="채팅방 삭제",
    description="1:1 채팅방을 삭제해요. 단체 채팅방은 삭제할 수 없어요.",
)
async def delete_room(
        service: ChatServiceDep,
        current_member: CurrentMemberDep,
        room_id: Annotated[UUID, Path(description="삭제할 채팅방 ID")],
):
    await service.delete_room(room_id, current_member.id)
    # 방 참여자들에게 실시간으로 삭제 알림
    await manager.publish(room_id, {
        "type": "room_deleted",
        "data": {"room_id": str(room_id)},
    })
    return ApiResponse.success(
        code="CHAT_ROOM_DELETED",
        message="채팅방 삭제 성공",
        data=None,
    )


@router.post(
    path="/rooms/{room_id}/read/{message_id}",
    response_model=ApiResponse[None],
    summary="채팅방 메시지 읽음 처리",
    description="채팅방에서 특정 메시지를 가장 최근에 읽은 메시지로 처리해요.",
)
async def mark_as_read(
        service: ChatServiceDep,
        current_member: CurrentMemberDep,
        room_id: Annotated[UUID, Path(description="채팅방 ID")],
        message_id: Annotated[UUID, Path(description="읽음 처리할 메시지 ID")],
):
    await service.mark_as_read(room_id, current_member.id, message_id)
    return ApiResponse.success(
        code="CHAT_MESSAGE_MARKED_AS_READ",
        message="메시지 읽음 처리 성공",
        data=None,
    )
