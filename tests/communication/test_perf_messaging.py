from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.modules.chat.models import ChatMessage, ChatRoom, ChatRoomMember
from app.modules.chat.repository import ChatRepository
from app.modules.notification.service import NotificationService
from app.shared.enums import ChatRoomType


@pytest.mark.asyncio
async def test_batch_unread_preserves_legacy_timestamp_boundary(team, session):
    rooms = [ChatRoom(project_id=team.project.id, type=ChatRoomType.DIRECT) for _ in range(3)]
    session.add_all(rooms)
    await session.flush()
    now = datetime.now(timezone.utc)

    def message(room, seconds, deleted=False):
        return ChatMessage(
            chat_room_id=room.id, sender_id=team.reader.id, content="메시지",
            created_at=now + timedelta(seconds=seconds), is_deleted=deleted,
        )

    cursor = message(rooms[0], 0, deleted=True)
    session.add_all([cursor, message(rooms[0], -1), message(rooms[0], 0),
                     message(rooms[0], 1), message(rooms[0], 2, deleted=True), message(rooms[1], 0)])
    await session.flush()
    session.add_all([
        ChatRoomMember(chat_room_id=rooms[0].id, member_id=team.reader.id, last_read_message_id=cursor.id),
        ChatRoomMember(chat_room_id=rooms[1].id, member_id=team.reader.id),
        ChatRoomMember(chat_room_id=rooms[2].id, member_id=team.reader.id),
    ])
    await session.flush()

    execute = AsyncMock(wraps=session.execute)
    counts = await ChatRepository(SimpleNamespace(execute=execute)).get_unread_counts(
        [room.id for room in rooms], team.reader.id,
    )
    assert [counts.get(room.id, 0) for room in rooms] == [1, 1, 0]
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_short_first_unread_page_has_exact_total_without_count_query():
    repository = AsyncMock()
    repository.list_by_member.return_value = [object()]
    repository.invitation_states.return_value = {}
    service = NotificationService(None, repository)
    result = await service.list_by_member(uuid4(), size=2, unread_only=True)
    assert result["total"] == 1
    repository.count_by_member.assert_not_awaited()

    repository.list_by_member.return_value = []
    repository.count_by_member.return_value = 1
    result = await service.list_by_member(uuid4(), page=2, size=2, unread_only=True)
    assert result["total"] == 1
    repository.count_by_member.assert_awaited_once()


@pytest.mark.asyncio
async def test_batch_unread_uses_one_grouped_statement_and_skips_empty_input():
    member = uuid4()
    rooms = [uuid4() for _ in range(4)]
    session = SimpleNamespace(execute=AsyncMock(return_value=[(rooms[0], 3), (rooms[2], 2)]))
    repository = ChatRepository(session)

    assert await repository.get_unread_counts([], member) == {}
    session.execute.assert_not_awaited()
    assert await repository.get_unread_counts(rooms, member) == {rooms[0]: 3, rooms[2]: 2}
    session.execute.assert_awaited_once()
    query = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert set(query.params) == {"member_id_1", "chat_room_id_1"}
    assert query.params["member_id_1"] == member
    assert query.params["chat_room_id_1"] == rooms
    assert "chat_messages.created_at > read_cursor.created_at" in str(query)
    assert "GROUP BY chat_messages.chat_room_id" in str(query)
