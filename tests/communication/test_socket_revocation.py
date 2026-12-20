import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import select

from app.core.security import create_access_token
from app.modules.chat import router as chat, service as chat_service
from app.modules.chat.dependencies import get_chat_service
from app.modules.chat.models import ChatMessage, ChatRoom, ChatRoomMember
from app.modules.member.dependencies import get_member_service
from app.modules.notification import realtime, router as notifications
from app.modules.project.dependencies import get_project_service
from app.shared.enums import ChatRoomType


pytestmark = pytest.mark.asyncio


async def withdraw_and_restore(session, member):
    accounts = get_member_service(session, AsyncMock())
    await accounts.delete(member.id, member)
    await accounts.restore(member.id)


@pytest.fixture
def sessions(engine, monkeypatch):
    factory = async_sessionmaker(engine)
    monkeypatch.setattr(chat_service, "AsyncSessionDocker", factory)
    monkeypatch.setattr(realtime, "AsyncSessionDocker", factory)
    return factory


async def run_chat(sessions, team, receive):
    socket = AsyncMock(scope={})
    socket.receive_text.side_effect = receive
    token = create_access_token(str(team.reader.id), session_version=team.reader.session_version)
    async with sessions() as db:
        await chat.project_websocket(socket, team.project.id, get_member_service(db, AsyncMock()),
                                     get_chat_service(db), get_project_service(db), token)
    return socket


@pytest.mark.parametrize("revoke_at", ["receive", "write"])
async def test_chat_cannot_mutate_after_restore(team, session, sessions, monkeypatch, revoke_at):
    worker = chat_service.ConnectionManager()
    monkeypatch.setattr(chat, "manager", worker)
    monkeypatch.setattr(worker, "_subscribe_room", AsyncMock())
    monkeypatch.setattr(worker, "subscribe_project_events", AsyncMock())
    publish = AsyncMock()
    monkeypatch.setattr(worker, "publish", publish)
    team.reader.email = f"{team.reader.id}@example.org"
    room, = await get_chat_service(session).list_rooms(team.project.id, team.reader.id)
    frame = json.dumps({"type": "message", "room_id": str(room.id), "content": "hello"})
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            raise WebSocketDisconnect()
        sent = True
        if revoke_at == "receive":
            await withdraw_and_restore(session, team.reader)
        return frame

    # Revoke in another transaction after the socket's preliminary room check.
    check = worker.can_deliver

    async def check_then_revoke(*args, **kwargs):
        allowed = await check(*args, **kwargs)
        if revoke_at == "write" and team.reader.session_version == 0:
            await withdraw_and_restore(session, team.reader)
        return allowed

    monkeypatch.setattr(worker, "can_deliver", check_then_revoke)
    old = await run_chat(sessions, team, receive)
    assert team.reader.session_version == 1
    messages = select(ChatMessage.content).where(ChatMessage.chat_room_id == room.id)
    assert list(await session.scalars(messages)) == []
    publish.assert_not_awaited()
    old.close.assert_awaited_once_with(code=1008)

    fresh = await run_chat(sessions, team, [frame, WebSocketDisconnect()])
    fresh.close.assert_not_awaited()
    assert list(await session.scalars(messages)) == ["hello"]
    publish.assert_awaited_once()


async def test_chat_room_and_project_events_recheck_the_connected_session(team, session, sessions, monkeypatch):
    worker = chat_service.ConnectionManager()
    monkeypatch.setattr(chat, "manager", worker)
    monkeypatch.setattr(worker, "_subscribe_room", AsyncMock())
    team.reader.email = f"{team.reader.id}@example.org"
    group, = await get_chat_service(session).list_rooms(team.project.id, team.reader.id)
    message = {"type": "message", "data": {"content": "private"}}
    created = asyncio.Queue()
    delivered = asyncio.Event()

    async def listen():
        yield {"type": "message", "data": json.dumps(await created.get())}
        delivered.set()

    pubsub = AsyncMock()
    pubsub.__aenter__.return_value = SimpleNamespace(subscribe=AsyncMock(), listen=listen)
    monkeypatch.setattr(chat_service, "redis_client", SimpleNamespace(pubsub=lambda: pubsub))

    async def deliver():
        room = ChatRoom(type=ChatRoomType.DIRECT, project_id=team.project.id)
        session.add(room)
        await session.flush()
        session.add(ChatRoomMember(chat_room_id=room.id, member_id=team.reader.id))
        await session.commit()
        if team.reader.session_version == 0:
            await withdraw_and_restore(session, team.reader)
        await worker._local_broadcast(group.id, message)
        delivered.clear()
        created.put_nowait({"type": "room_created", "data": {
            "room": {"id": str(room.id)}, "member_ids": [str(team.reader.id)],
        }})
        await asyncio.wait_for(delivered.wait(), 2)
        await worker._local_broadcast(room.id, message)
        raise WebSocketDisconnect()

    old = await run_chat(sessions, team, deliver)
    assert team.reader.session_version == 1
    old.close.assert_not_awaited()
    old.send_json.assert_not_awaited()
    fresh = await run_chat(sessions, team, deliver)
    fresh.close.assert_not_awaited()
    assert [call.args[0]["type"] for call in fresh.send_json.await_args_list] == [
        "message", "room_created", "message",
    ]


async def test_notification_fanout_separates_old_and_new_tabs_after_restore(team, session, sessions, monkeypatch):
    worker = realtime.NotificationConnectionManager()
    monkeypatch.setattr(notifications, "notification_manager", worker)
    monkeypatch.setattr(worker, "_subscribe", AsyncMock())
    member = team.reader
    old, fresh = AsyncMock(scope={}), AsyncMock(scope={})
    event = {"event_type": "project_member_removed"}

    async def connect(socket, receive):
        socket.receive_text.side_effect = receive
        token = create_access_token(str(member.id), session_version=member.session_version)
        async with sessions() as db:
            await notifications.notification_websocket(socket, get_member_service(db, AsyncMock()), token)

    async def deliver():
        await worker._local_broadcast(member.id, event)
        raise WebSocketDisconnect()

    async def restore_and_reconnect():
        await worker._local_broadcast(member.id, realtime.SUBSCRIPTION_READY)
        old.send_json.assert_awaited_once_with(realtime.SUBSCRIPTION_READY)
        old.send_json.reset_mock()
        await withdraw_and_restore(session, member)
        await connect(fresh, deliver)
        raise WebSocketDisconnect()

    await connect(old, restore_and_reconnect)
    fresh.send_json.assert_awaited_once_with(event)
    old.send_json.assert_not_awaited()
    old.close.assert_awaited_once_with(code=1008)
    assert not worker.active_connections and not worker.sub_tasks
