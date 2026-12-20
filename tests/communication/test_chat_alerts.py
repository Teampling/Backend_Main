import asyncio
import json
from unittest.mock import AsyncMock
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker


from app.core.exceptions import AppError
from app.modules.chat.repository import ChatRepository
from app.modules.chat.service import ChatService, ConnectionManager
from app.modules.chat import service as chat_service_module
from app.modules.chat.models import ChatMessage, ChatRoom, ChatRoomMember
from app.modules.notification.repository import NotificationRepository
from app.modules.project.models import ProjectInvitation, ProjectMember
from app.shared.enums import ChatRoomType, InvitationStatus, NotificationEventType, NotificationTargetType


@pytest.mark.asyncio
async def test_history_literal_search_context_and_access(team, session):
    team.reader.email = f"{uuid4()}@example.com"
    room, other = [ChatRoom(type=kind, project_id=team.project.id) for kind in ChatRoomType]
    session.add_all([room, other])
    await session.flush()
    for member in (team.reader, team.outsider):
        session.add(ChatRoomMember(chat_room_id=room.id, member_id=member.id))
    now = datetime.now(timezone.utc)
    history = [ChatMessage(chat_room_id=room.id, sender_id=team.reader.id,
                           content="PDF_100%" if i == 1 else "PDFx10000",
                           created_at=now + timedelta(seconds=i)) for i in range(60)]
    private = ChatMessage(chat_room_id=other.id, sender_id=team.leader.id, content="PDF_100%")
    deleted = ChatMessage(chat_room_id=room.id, sender_id=team.reader.id, content="PDF_100%", is_deleted=True)
    session.add_all([*history, private, deleted])
    await session.commit()
    team.user = team.reader
    path = f"/chat/rooms/{room.id}/messages"
    results = (await team.client.get(path, params={"q": "pdf_100%"})).json()["data"]
    assert [row["id"] for row in results] == [str(history[1].id)]
    assert results[0]["sender"]["username"] == "reader"
    context = await team.client.get(path, params={"around_id": history[1].id, "limit": 3})
    assert [row["id"] for row in context.json()["data"]] == [str(m.id) for m in reversed(history[:3])]
    for invalid in (private, deleted):
        assert (await team.client.get(path, params={"around_id": invalid.id})).status_code == 404
    for user in (team.other, team.outsider):
        team.user = user
        assert (await team.client.get(path + "?q=PDF")).status_code == 403
    team.user = team.reader
    room.is_deleted = True
    session.add(room)
    await session.commit()
    assert (await team.client.get(path + "?q=PDF")).status_code == 403

@pytest.mark.asyncio
async def test_alert_only_links_current_recipients_active_invitation(team, session):
    invitation = ProjectInvitation(project_id=team.project.id, member_id=team.outsider.id,
                                   token=uuid4().hex, expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    session.add(invitation)
    notice = await NotificationRepository(session).create(
        event_type=NotificationEventType.PROJECT_INVITED, title=team.project.name,
        detail=None, target_type=NotificationTargetType.PROJECT, target_id=team.project.id,
        project_id=team.project.id, recipient_ids=[team.outsider.id, team.other.id],
    )
    await session.commit()

    async def latest():
        page = (await team.client.get("/notifications?unread_only=true")).json()["data"]
        return page["items"][0]

    team.user = team.outsider
    assert (await latest()).get("invitation_token") == invitation.token
    team.user = team.other
    assert not (await latest()).get("invitation_token")
    team.user = team.outsider
    invitation.status = InvitationStatus.CANCELLED
    session.add(invitation)
    await session.commit()
    assert not (await latest()).get("invitation_token")
    for _ in range(2):
        assert (await team.client.patch(f"/notifications/read/one/{notice.id}")).status_code == 200
    assert (await team.client.get("/notifications/count/unread")).json()["data"]["count"] == 0
    team.user = team.other
    assert (await team.client.get("/notifications/count/unread")).json()["data"]["count"] == 1

@pytest.mark.asyncio
async def test_only_full_group_is_project_wide(team, session):
    for member in (team.leader, team.reader, team.other):
        member.email = f"{uuid4()}@example.com"
    room = ChatRoom(type=ChatRoomType.GROUP, project_id=team.project.id)
    session.add(room)
    await session.flush()
    session.add(ChatRoomMember(chat_room_id=room.id, member_id=team.leader.id))
    await session.commit()
    path = f"/chat/projects/{team.project.id}/rooms"
    assert (await team.client.get(path)).json()["data"][0].get("project_wide") is False
    for member in (team.reader, team.other):
        session.add(ChatRoomMember(chat_room_id=room.id, member_id=member.id))
    await session.commit()
    session.expire(room, ["members"])
    assert (await team.client.get(path)).json()["data"][0]["project_wide"]


@pytest.mark.asyncio
async def test_room_actions_require_current_project_membership(team, session):
    room = ChatRoom(type=ChatRoomType.DIRECT, project_id=team.project.id)
    session.add(room)
    await session.flush()
    session.add_all([
        ChatRoomMember(chat_room_id=room.id, member_id=member.id)
        for member in (team.leader, team.reader)
    ])
    await session.commit()
    service = ChatService(session, ChatRepository(session))
    message = await service.send_message(room.id, team.leader.id, "For current members",
                                         session_version=team.leader.session_version)
    room_id, reader_id, message_id, leader_id = room.id, team.reader.id, message.id, team.leader.id
    await session.execute(delete(ProjectMember).where(
        ProjectMember.project_id == team.project.id, ProjectMember.member_id == reader_id,
    ))
    await session.commit()

    version = team.reader.session_version
    for action in (
        lambda: service.get_history(room_id, reader_id),
        lambda: service.mark_as_read(room_id, reader_id, message_id),
        lambda: service.delete_room(room_id, reader_id),
        lambda: service.send_message(room_id, reader_id, "Should be rejected", session_version=version),
    ):
        with pytest.raises(AppError) as denied:
            await action()
        assert denied.value.status_code == 403
        await session.rollback()

    membership = await session.get(ChatRoomMember, (room_id, reader_id))
    assert membership.last_read_message_id is None
    assert len(await service.get_history(room_id, leader_id)) == 1


@pytest.mark.asyncio
async def test_room_delivery_checks_membership_on_each_worker(team, session, engine, monkeypatch):
    monkeypatch.setattr(chat_service_module, "AsyncSessionDocker", async_sessionmaker(engine))
    room = ChatRoom(type=ChatRoomType.GROUP, project_id=team.project.id)
    session.add(room)
    await session.flush()
    for member in (team.reader, team.leader):
        session.add(ChatRoomMember(chat_room_id=room.id, member_id=member.id))
    await session.commit()

    async def idle_subscription(room_id):
        await asyncio.Event().wait()

    monkeypatch.setattr(ConnectionManager, "_subscribe_room", AsyncMock(side_effect=idle_subscription))
    workers = [ConnectionManager(), ConnectionManager()]
    sockets = [(AsyncMock(), AsyncMock()) for _ in workers]
    event = {"type": "message", "data": {"room_id": str(room.id), "content": "For current members"}}
    try:
        for worker, (reader, leader) in zip(workers, sockets):
            await worker.connect(room.id, reader, team.project.id, team.reader.id, team.reader.session_version)
            await worker.connect(room.id, leader, team.project.id, team.leader.id, team.leader.session_version)
            await worker._local_broadcast(room.id, event)
            reader.send_json.assert_awaited_once_with(event)
            reader.reset_mock()
            leader.reset_mock()

        await session.execute(delete(ProjectMember).where(
            ProjectMember.project_id == team.project.id, ProjectMember.member_id == team.reader.id,
        ))
        await session.commit()
        for worker, (reader, leader) in zip(workers, sockets):
            await worker._local_broadcast(room.id, event)
            reader.send_json.assert_not_awaited()
            leader.send_json.assert_awaited_once_with(event)
            assert reader not in worker.active_connections[room.id]
            leader.reset_mock()

        room.is_deleted = True
        await session.commit()
        deleted_event = {"type": "room_deleted", "data": {"room_id": str(room.id)}}
        for worker, (_, leader) in zip(workers, sockets):
            await worker._local_broadcast(room.id, event)
            leader.send_json.assert_not_awaited()
            await worker._local_broadcast(room.id, deleted_event)
            leader.send_json.assert_awaited_once_with(deleted_event)
            assert room.id not in worker.active_connections
    finally:
        for worker, (reader, leader) in zip(workers, sockets):
            worker.disconnect(room.id, reader)
            worker.disconnect(room.id, leader)


@pytest.mark.asyncio
async def test_project_room_events_check_membership_before_subscribing(team, session, engine, monkeypatch):
    monkeypatch.setattr(chat_service_module, "AsyncSessionDocker", async_sessionmaker(engine))
    room = ChatRoom(type=ChatRoomType.DIRECT, project_id=team.project.id)
    session.add(room)
    await session.flush()
    session.add(ChatRoomMember(chat_room_id=room.id, member_id=team.reader.id))
    await session.commit()
    await session.execute(delete(ProjectMember).where(
        ProjectMember.project_id == team.project.id, ProjectMember.member_id == team.reader.id,
    ))
    await session.commit()

    async def listen():
        event = {
            "type": "room_created",
            "data": {"room": {"id": str(room.id)}, "member_ids": [str(team.reader.id)]},
        }
        yield {"type": "message", "data": json.dumps(event)}

    pubsub = AsyncMock()
    pubsub.__aenter__.return_value = SimpleNamespace(subscribe=AsyncMock(), listen=listen)
    monkeypatch.setattr(chat_service_module, "redis_client", SimpleNamespace(pubsub=lambda: pubsub))
    worker, socket = ConnectionManager(), AsyncMock()
    subscribed_rooms = set()

    await worker.subscribe_project_events(team.project.id, team.reader.id, socket, subscribed_rooms,
                                          team.reader.session_version)

    assert subscribed_rooms == set()
    assert worker.active_connections == {}
    socket.send_json.assert_not_awaited()
