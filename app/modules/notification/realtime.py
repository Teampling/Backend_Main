import asyncio
import json
import logging
from uuid import UUID
from fastapi import WebSocket
from sqlmodel import col, select

from app.core.database import AsyncSessionDocker
from app.core.redis import redis_client
from app.modules.member.models import Member
from app.modules.notification.constants import NOTIFICATION_CHANNEL_PREFIX


logger = logging.getLogger(__name__)
SUBSCRIPTION_READY = {"type": "notification_subscription_ready"}

class NotificationConnectionManager:
    retry_delay = 1.0

    def __init__(self):
        self.active_connections: dict[UUID, dict[WebSocket, int]] = {}
        self.sub_tasks: dict[UUID, asyncio.Task] = {}
        self.ready_members: set[UUID] = set()

    async def connect(self, member_id: UUID, websocket: WebSocket, session_version: int):
        if member_id not in self.active_connections:
            self.active_connections[member_id] = {}
            self.sub_tasks[member_id] = asyncio.create_task(self._subscribe(member_id))

        self.active_connections[member_id][websocket] = session_version
        if member_id in self.ready_members:
            await self._local_broadcast(member_id, SUBSCRIPTION_READY, only=websocket)

    def disconnect(self, member_id: UUID, websocket: WebSocket):
        if member_id not in self.active_connections:
            return

        self.active_connections[member_id].pop(websocket, None)

        if not self.active_connections[member_id]:
            self.ready_members.discard(member_id)
            task = self.sub_tasks.pop(member_id, None)
            if task and task is not asyncio.current_task():
                task.cancel()
            del self.active_connections[member_id]

    async def _subscribe(self, member_id: UUID):
        channel = f"{NOTIFICATION_CHANNEL_PREFIX}{member_id}"
        while True:
            try:
                async with redis_client.pubsub() as pubsub:
                    await pubsub.subscribe(channel)
                    async for message in pubsub.listen():
                        if message["type"] == "subscribe":
                            self.ready_members.add(member_id)
                            await self._local_broadcast(member_id, SUBSCRIPTION_READY)
                        elif message["type"] == "message":
                            data = json.loads(message["data"])
                            await self._local_broadcast(member_id, data)
                        if self.sub_tasks.get(member_id) is not asyncio.current_task():
                            return
            except Exception as e:
                logger.warning("알림 구독 오류 (member: %s): %s", member_id, e)
            self.ready_members.discard(member_id)
            await asyncio.sleep(self.retry_delay)

    async def _local_broadcast(self, member_id: UUID, message: dict, *, only: WebSocket | None = None):
        connections = self.active_connections.get(member_id)
        if not connections:
            return
        # Snapshot before awaiting: a reconnect must not inherit an earlier check.
        targets = [only] if only is not None else list(connections)
        close_code = 1008
        try:
            async with AsyncSessionDocker() as session:
                version = await session.scalar(select(Member.session_version).where(
                    Member.id == member_id, col(Member.is_deleted).is_(False),
                ))
        except Exception:
            logger.exception("Notification session check failed for member %s", member_id)
            version, close_code = None, 1011

        for connection in targets:
            if connection not in connections:
                continue
            try:
                if version is not None and connections[connection] == version:
                    await connection.send_json(message)
                    continue
                await connection.close(code=close_code)
            except Exception:
                logger.debug("Notification socket unavailable", exc_info=True)
            self.disconnect(member_id, connection)

    @staticmethod
    async def publish(member_id: UUID, message: dict):
        await redis_client.publish(f"{NOTIFICATION_CHANNEL_PREFIX}{member_id}", json.dumps(message))

notification_manager = NotificationConnectionManager()