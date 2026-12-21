import json
import asyncio
from contextlib import suppress
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.core.exceptions import AppError
from app.modules.chat.dependencies import ChatServiceDep
from app.modules.chat.service import manager
from app.modules.chat.schemas import ChatMessageOut
from app.modules.member.dependencies import MemberServiceDep, get_current_member
from app.modules.project.dependencies import ProjectServiceDep
from app.shared.websocket_auth import accept_authenticated_protocol
from app.modules.chat.room_routes import router as room_routes

router = APIRouter(prefix="/chat", tags=["Chat"])

router.include_router(room_routes)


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
