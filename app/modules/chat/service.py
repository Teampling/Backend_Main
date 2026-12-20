import json
import asyncio
import logging
from uuid import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import WebSocket

from app.modules.chat.repository import ChatRepository
from app.modules.chat.models import ChatRoom, ChatMessage
from app.modules.chat.schemas import ChatRoomOut, ChatMessageOut
from app.modules.project.repository import ProjectRepository
from app.shared.enums import ChatRoomType
from app.core.database import AsyncSessionDocker
from app.core.exceptions import AppError
from app.core.redis import redis_client

logger = logging.getLogger(__name__)

class ConnectionManager:
    def __init__(self):
        self.active_connections: dict[UUID, dict[WebSocket, tuple[UUID, UUID, int]]] = {}
        self.sub_tasks: dict[UUID, asyncio.Task] = {}

    async def connect(self, room_id: UUID, websocket: WebSocket, project_id: UUID, member_id: UUID,
                      session_version: int):
        if room_id not in self.active_connections:
            self.active_connections[room_id] = {}
            self.sub_tasks[room_id] = asyncio.create_task(self._subscribe_room(room_id))
        self.active_connections[room_id][websocket] = (project_id, member_id, session_version)

    def disconnect(self, room_id: UUID, websocket: WebSocket):
        connections = self.active_connections.get(room_id)
        if connections is None:
            return
        connections.pop(websocket, None)
        if not connections:
            del self.active_connections[room_id]
            task = self.sub_tasks.pop(room_id)
            if task is not asyncio.current_task():
                task.cancel()

    async def _subscribe_room(self, room_id: UUID):
        try:
            async with redis_client.pubsub() as pubsub:
                await pubsub.subscribe(f"chat:{room_id}")
                async for message in pubsub.listen():
                    if message["type"] == "message":
                        await self._local_broadcast(room_id, json.loads(message["data"]))
                    if self.sub_tasks.get(room_id) is not asyncio.current_task():
                        return
        except Exception:
            logger.exception("Redis subscription failed for chat room %s", room_id)

    async def is_project_participant(self, project_id: UUID, member_id: UUID, session_version: int) -> bool:
        async with AsyncSessionDocker() as session:
            return await ChatRepository(session).is_project_participant(
                project_id, member_id, session_version=session_version,
            )

    async def can_deliver(self, room_id: UUID, project_id: UUID, member_id: UUID, session_version: int,
                          *, deleted: bool = False) -> bool:
        # Every worker checks committed membership using a short-lived session.
        async with AsyncSessionDocker() as session:
            return await ChatRepository(session).can_access_room(
                room_id, member_id, project_id=project_id, deleted=deleted, session_version=session_version,
            )

    async def _local_broadcast(self, room_id: UUID, message: dict):
        connections = self.active_connections.get(room_id, {})
        deleted = message.get("type") == "room_deleted"
        for connection, identity in list(connections.items()):
            try:
                if await self.can_deliver(room_id, *identity, deleted=deleted):
                    if connection in connections:
                        await connection.send_json(message)
                elif not deleted and not await self.can_deliver(room_id, *identity, deleted=True):
                    self.disconnect(room_id, connection)
            except Exception:
                logger.exception("Chat delivery failed for room %s", room_id)
            finally:
                if deleted:
                    self.disconnect(room_id, connection)

    async def publish(self, room_id: UUID, message: dict):
        """Redis 채널에 메시지를 발행해요 (전체 서버 인스턴스로 확산)."""
        await redis_client.publish(f"chat:{room_id}", json.dumps(message))

    async def publish_project(self, project_id: UUID, message: dict):
        """프로젝트 제어 채널에 발행 (방 목록 변경 알림용)"""
        await redis_client.publish(f"project:{project_id}", json.dumps(message))

    async def subscribe_project_events(self, project_id: UUID, member_id: UUID, websocket: WebSocket,
                                       room_ids: set[UUID], session_version: int):
        try:
            async with redis_client.pubsub() as pubsub:
                await pubsub.subscribe(f"project:{project_id}")
                async for message in pubsub.listen():
                    if message["type"] != "message":
                        continue
                    evt = json.loads(message["data"])
                    if evt.get("type") != "room_created":
                        continue
                    data = evt["data"]
                    if str(member_id) not in data["member_ids"]:
                        continue
                    new_room_id = UUID(data["room"]["id"])
                    if new_room_id in room_ids or not await self.can_deliver(
                            new_room_id, project_id, member_id, session_version):
                        continue
                    await self.connect(new_room_id, websocket, project_id, member_id, session_version)
                    room_ids.add(new_room_id)
                    await websocket.send_json({"type": "room_created", "data": data["room"]})
        except Exception:
            logger.exception("Redis subscription failed for chat project %s", project_id)

    def _presence_key(self, room_id: UUID) -> str:
        return f"presence:room:{room_id}"

    async def add_presence(self, room_id: UUID, member_id: UUID) -> int:
        """연결 수 +1, 갱신된 연결 수 반환. 1이면 '방금 온라인 됨'"""
        count = await redis_client.hincrby(self._presence_key(room_id), str(member_id), 1)
        return count

    async def remove_presence(self, room_id: UUID, member_id: UUID) -> int:
        """연결 수 -1, 0 이하면 필드 삭제. 0이면 '방금 오프라인 됨'"""
        key = self._presence_key(room_id)
        count = await redis_client.hincrby(key, str(member_id), -1)
        if count <= 0:
            await redis_client.hdel(key, str(member_id))
            return 0
        return count

    async def is_present(self, room_id: UUID, member_id: UUID) -> bool:
        return await redis_client.hexists(self._presence_key(room_id), str(member_id))

    async def enter_presence(self, room_id: UUID, member_id: UUID, username: str) -> None:
        """focus 시 호출: presence 등록, 첫 진입이면 online 브로드캐스트"""
        first = await self.add_presence(room_id, member_id)
        if first == 1:
            await self.publish(room_id, {
                "type": "presence",
                "data": {
                    "room_id": str(room_id),
                    "member_id": str(member_id),
                    "username": username,
                    "online": True,
                },
            })

    async def leave_presence(self, room_id: UUID, member_id: UUID, username: str) -> None:
        """blur/disconnect 시 호출: presence 해제, 마지막이면 offline 브로드캐스트"""
        last = await self.remove_presence(room_id, member_id)
        if last == 0:
            await self.publish(room_id, {
                "type": "presence",
                "data": {
                    "room_id": str(room_id),
                    "member_id": str(member_id),
                    "username": username,
                    "online": False,
                },
            })

    async def switch_focus(self, member_id: UUID, username: str, old_room: UUID | None, new_room: UUID | None) -> None:
        """보던 방(old)에서 나가고 새 방(new)으로 focus 이동"""
        if old_room == new_room:
            return
        if old_room is not None:
            await self.leave_presence(old_room, member_id, username)
        if new_room is not None:
            await self.enter_presence(new_room, member_id, username)


manager = ConnectionManager()

class ChatService:
    def __init__(self, session: AsyncSession, repository: ChatRepository):
        self.session = session
        self.repository = repository

    async def get_or_create_group_room(self, project_id: UUID) -> ChatRoom:
        """프로젝트의 단체 채팅방을 조회하거나 없으면 생성해요."""
        room = await self.repository.get_group_room(project_id)
        if not room:
            room = ChatRoom(
                project_id=project_id,
                type=ChatRoomType.GROUP,
                name="단체 채팅방"
            )
            room = await self.repository.save_room(room)
        return room

    async def get_or_create_direct_room(self, project_id: UUID, member_a: UUID, member_b: UUID) -> ChatRoom:
        """두 멤버 간의 1:1 채팅방을 조회하거나 없으면 생성해요."""
        if member_a == member_b:
            raise AppError.bad_request("자기 자신과는 대화할 수 없어요.")
        await self.repository.lock_project(project_id)
        if not await self.repository.is_project_participant(project_id, member_a, lock=True):
            raise AppError.forbidden("프로젝트 참여자가 아니에요.")
        participants = await ProjectRepository(self.session).get_member_ids(project_id, include_leader=True)
        if member_b not in participants:
            raise AppError.bad_request("프로젝트 참여자만 채팅에 초대할 수 있어요.")

        room = await self.repository.get_direct_room(project_id, member_a, member_b)
        if not room:
            room = ChatRoom(
                project_id=project_id,
                type=ChatRoomType.DIRECT
            )
            room = await self.repository.save_room(room)
            # 멤버 추가
            await self.repository.add_member_to_room(room.id, member_a)
            await self.repository.add_member_to_room(room.id, member_b)
        room_id = room.id
        await self.session.commit()
        return await self.repository.get_room_by_id(room_id)

    async def send_message(self, room_id: UUID, sender_id: UUID, content: str, *, session_version: int) -> ChatMessage:
        """메시지를 DB에 저장하고 반환해요."""
        await self._require_room_for_write(room_id, sender_id, session_version=session_version)

        message = ChatMessage(
            chat_room_id=room_id,
            sender_id=sender_id,
            content=content
        )
        saved = await self.repository.save_message(message)
        await self.session.commit()
        await self.session.refresh(saved)
        await self.session.refresh(saved, ["sender"])
        return saved

    async def get_history(self, room_id: UUID, member_id: UUID, limit: int = 50, offset: int = 0,
                          *, q: str | None = None, around_id: UUID | None = None):
        if not await self.repository.can_access_room(room_id, member_id):
            raise AppError.forbidden("채팅방 멤버가 아니에요.")
        if around_id:
            if q or offset:
                raise AppError.bad_request("원문 조회와 검색을 함께 사용할 수 없어요.")
            context = await self.repository.message_context(room_id, around_id, limit)
            if not context:
                raise AppError.not_found("메시지")
            return context
        return await self.repository.get_messages(room_id, limit, offset, q=q)

    async def list_rooms(self, project_id: UUID, member_id: UUID, *,
                         session_version: int | None = None) -> list[ChatRoomOut]:
        """참여 중인 채팅방 목록을 조회해요."""
        await self.repository.lock_project(project_id)
        if not await self.repository.is_project_participant(
                project_id, member_id, lock=True, session_version=session_version):
            raise AppError.forbidden("프로젝트 참여자가 아니에요.")
        group_room = await self.get_or_create_group_room(project_id)

        if not await self.repository.is_room_member(group_room.id, member_id):
            await self.repository.add_member_to_room(group_room.id, member_id)

        rooms = await self.repository.get_rooms_by_project(project_id, member_id)
        participants = set(await ProjectRepository(self.session).get_member_ids(project_id, include_leader=True))
        room_ids = [room.id for room in rooms]
        last_messages = await self.repository.get_last_messages(room_ids)
        unread_counts = await self.repository.get_unread_counts(room_ids, member_id)

        result = []
        for room in rooms:
            room_data = ChatRoomOut.model_validate(room)
            room_data.project_wide = (room.type == ChatRoomType.GROUP and member_id in participants
                                      and participants <= {member.id for member in room.members})
            room_data.unread_count = unread_counts.get(room.id, 0)
            last = last_messages.get(room.id)
            room_data.last_message = ChatMessageOut.model_validate(last) if last else None
            result.append(room_data)
        await self.session.commit()
        return result

    async def delete_room(self, room_id: UUID, member_id: UUID):
        """채팅방을 삭제해요."""
        if not await self.repository.get_room_by_id(room_id):
            raise AppError.not_found("채팅방")
        room = await self._require_room_for_write(room_id, member_id)

        if room.type == ChatRoomType.GROUP:
            raise AppError.bad_request("단체 채팅방은 삭제할 수 없어요.")

        await self.repository.delete_room(room)
        await self.session.commit()

    async def mark_as_read(self, room_id: UUID, member_id: UUID, message_id: UUID) -> None:
        await self._require_room_for_write(room_id, member_id)

        message = await self.repository.get_message_by_id(message_id)
        if not message or message.chat_room_id != room_id:
            raise AppError.not_found("메시지")

        await self.repository.mark_as_read(room_id, member_id, message_id)
        await self.session.commit()

    async def _require_room_for_write(self, room_id: UUID, member_id: UUID, *,
                                      session_version: int | None = None) -> ChatRoom:
        room = await self.repository.lock_room_for_member(room_id, member_id, session_version=session_version)
        if room is None:
            raise AppError.forbidden("채팅방 멤버가 아니에요.")
        return room
