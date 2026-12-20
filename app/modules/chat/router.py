import json
import asyncio
from contextlib import suppress
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query, WebSocket, WebSocketDisconnect

from app.core.exceptions import AppError
from app.modules.chat.dependencies import ChatServiceDep
from app.modules.chat.service import manager
from app.modules.chat.schemas import ChatRoomOut, ChatMessageOut, DirectChatRoomCreateIn
from app.modules.member.dependencies import CurrentMemberDep, MemberServiceDep, get_current_member
from app.modules.project.dependencies import ProjectParticipantDep, ProjectServiceDep
from app.shared.schemas import ApiResponse
from app.shared.websocket_auth import accept_authenticated_protocol

router = APIRouter(prefix="/chat", tags=["Chat"])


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


@router.websocket("/ws/projects/{project_id}")
async def project_websocket(
        websocket: WebSocket,
        project_id: UUID,
        member_service: MemberServiceDep,
        chat_service: ChatServiceDep,
        project_service: ProjectServiceDep,
        token: Annotated[str | None, Query()] = None,
):
    access_token = await accept_authenticated_protocol(websocket, token)

    try:
        current_member = await get_current_member(member_service, access_token)
        await project_service.get(project_id, include_deleted=False)
        if not await project_service.is_member(project_id, current_member.id):
            await websocket.close(code=1008)
            return
    except Exception:
        await websocket.close(code=1008)
        return

    member_id, username = current_member.id, current_member.username
    session_version = current_member.session_version
    room_ids: set[UUID] = set()
    project_task: asyncio.Task | None = None
    focused_room: UUID | None = None

    try:
        rooms = await chat_service.list_rooms(project_id, member_id, session_version=session_version)
        room_ids.update(room.id for room in rooms)
        for rid in room_ids:
            await manager.connect(rid, websocket, project_id, member_id, session_version)

        project_task = asyncio.create_task(
            manager.subscribe_project_events(project_id, member_id, websocket, room_ids, session_version)
        )

        while True:
            # Idle connections also release their subscriptions and presence after removal.
            try:
                data = await asyncio.wait_for(websocket.receive_text(), timeout=5)
            except TimeoutError:
                if not await manager.is_project_participant(project_id, member_id, session_version):
                    await websocket.close(code=1008)
                    return
                continue

            if not await manager.is_project_participant(project_id, member_id, session_version):
                await websocket.close(code=1008)
                return

            payload = json.loads(data)
            event_type = payload.get("type")
            if event_type in ("message", "typing_start", "typing_stop", "focus"):
                rid = UUID(payload["room_id"])
                if rid not in room_ids or not await manager.can_deliver(rid, project_id, member_id, session_version):
                    continue

            if event_type == "message":
                content = (payload.get("content") or "").strip()

                if not content:
                    continue

                message = await chat_service.send_message(rid, member_id, content, session_version=session_version)
                msg_data = ChatMessageOut.model_validate(message).model_dump(mode="json")
                await manager.publish(
                    rid,
                    {
                        "type": "message",
                        "data": msg_data
                    }
                )

            elif event_type in ("typing_start", "typing_stop"):
                await manager.publish(
                    rid,
                    {
                        "type": "typing",
                        "data": {
                            "room_id": str(rid),
                            "member_id": str(member_id),
                            "username": username,
                            "is_typing": event_type == "typing_start"
                        }
                    }
                )

            elif event_type == "focus":
                await manager.switch_focus(member_id, username, focused_room, rid)
                focused_room = rid

            elif event_type == "blur":
                await manager.switch_focus(member_id, username, focused_room, None)
                focused_room = None

    except WebSocketDisconnect:
        pass
    except AppError as error:
        await websocket.close(code=1008 if error.status_code == 403 else 1011)
    except Exception:
        await websocket.close(code=1011)  # Internal Error
    finally:
        if project_task is not None:
            project_task.cancel()
            with suppress(asyncio.CancelledError):
                await project_task
        for rid in list(room_ids):
            manager.disconnect(rid, websocket)

        if focused_room is not None:
            await manager.leave_presence(focused_room, member_id, username)

# @router.websocket("/ws/{room_id}")
# async def chat_websocket(
#         websocket: WebSocket,
#         room_id: UUID,
#         token: Annotated[str, Query()],
#         member_service: MemberServiceDep,
#         chat_service: ChatServiceDep,
# ):
#     # 핸드쉐이크 먼저 수락
#     await websocket.accept()
#
#     # 인증
#     try:
#         current_member = await get_ws_current_member(token, member_service)
#     except Exception:
#         await websocket.close(code=1008)  # Policy Violation
#         return
#
#     # 연결
#     await manager.connect(room_id, websocket)
#     first = await manager.add_presence(room_id, current_member.id)
#     if first == 1:
#         await manager.publish(room_id, {
#             "type": "presence",
#             "data": {
#                 "member_id": str(current_member.id),
#                 "username": current_member.username,
#                 "online": True,
#             },
#         })
#
#     try:
#         while True:
#             # 클라이언트로부터 메시지 대기
#             data = await websocket.receive_text()
#
#             try:
#                 payload = json.loads(data)
#                 if not isinstance(payload, dict):
#                     raise ValueError
#                 event_type = payload.get("type", "message")
#
#             except (json.JSONDecodeError, ValueError):
#                 event_type = "message"
#                 payload = {"content": data}
#
#             if event_type == "message":
#                 content = (payload.get("content") or "").strip()
#
#                 if not content:
#                     continue
#                 message = await chat_service.send_message(
#                     room_id=room_id,
#                     sender_id=current_member.id,
#                     content=content,
#                 )
#                 msg_data = ChatMessageOut.model_validate(message).model_dump(mode="json")
#                 await manager.publish(
#                     room_id,
#                     {
#                         "type": "message",
#                         "data": msg_data
#                     }
#                 )
#
#             elif event_type in ("typing_start", "typing_stop"):
#                 await manager.publish(
#                     room_id,
#                     {
#                         "type": "typing",
#                         "data": {
#                             "member_id": str(current_member.id),
#                             "username": current_member.username,
#                             "is_typing": event_type == "typing_start"
#                         }
#                     }
#                 )
#
#     except WebSocketDisconnect:
#         pass
#     except Exception:
#         await websocket.close(code=1011)  # Internal Error
#     finally:
#         manager.disconnect(room_id, websocket)
#         last = await manager.remove_presence(room_id, current_member.id)
#         if last == 0:
#             await manager.publish(
#                 room_id,
#                 {
#                     "type": "presence",
#                     "data": {
#                         "member_id": str(current_member.id),
#                         "username": current_member.username,
#                         "online": False,
#                     }
#                 }
#             )