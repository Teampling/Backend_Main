from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlmodel import col

from app.modules.notification.models import NotificationRecipient, OutboxEvent
from app.shared.enums import NotificationEventType


@pytest.mark.asyncio
async def test_action_is_for_current_recipients_only_and_atomic(team, session):
    assert 'help_requested' in [kind.value for kind in NotificationEventType]
    from app.modules.notification.activity import emit
    target = uuid4()
    await emit(session, 'help_requested', project_id=team.project.id, actor_id=team.reader.id,
               recipients=[team.leader.id, team.other.id, team.leader.id, team.reader.id, team.outsider.id],
               title='도록', detail='표지를 골라 주세요', target_id=target)
    await session.flush()
    events = select(OutboxEvent).where(OutboxEvent.payload['target_id'].astext == str(target))
    event = (await session.scalars(events)).one()
    assert set(event.payload['recipient_ids']) == {str(team.leader.id), str(team.other.id)}
    assert event.payload['target_type'] == 4
    await session.rollback()
    assert await session.scalar(events) is None

@pytest.mark.asyncio
async def test_storage_survives_signal_failure_and_broadcast_continues(team, session, monkeypatch):
    from app.modules.notification import outbox_relay as relay
    from app.modules.notification.activity import emit
    from app.modules.notification.realtime import notification_manager
    from app.core.redis import redis_client
    event = await emit(session, 'work_comment', project_id=team.project.id, actor_id=team.leader.id,
                       recipients=None, target_id=uuid4(), title='확인', detail='새 댓글')
    await session.commit()
    monkeypatch.setattr(redis_client, 'xadd', AsyncMock(side_effect=ConnectionError()))
    notify = AsyncMock(side_effect=[ConnectionError(), None])
    monkeypatch.setattr(notification_manager, 'publish', notify)
    await relay._dispatch_pending(session)
    await session.refresh(event)
    assert event.dispatched_at
    ids = await session.scalars(select(NotificationRecipient.member_id).where(
        NotificationRecipient.notification_id == event.id))
    assert set(ids) == {team.reader.id, team.other.id}
    assert notify.await_count == 2
    assert not await relay._dispatch_pending(session)


@pytest.mark.asyncio
async def test_new_actions_are_readable_with_the_base_release_storage_contract(team, session, monkeypatch):
    from sqlalchemy import String, cast
    from app.modules.notification import outbox_relay as relay
    from app.modules.notification.activity import emit
    from app.modules.notification.models import Notification
    from app.modules.notification.schemas import NotificationOut
    from app.modules.notification.repository import NotificationRepository

    event = await emit(session, 'notice_reminder', project_id=team.project.id, actor_id=team.leader.id,
                       recipients=[team.reader.id], target_id=uuid4(), title='확인')
    await session.commit()
    assert event.payload['event_type'] == 'work_status_changed'  # Old stream parser can consume it.
    monkeypatch.setattr(relay, 'broadcast', AsyncMock())
    await relay._dispatch_pending(session)
    stored = await session.scalar(select(cast(col(Notification.event_type), String)).where(col(Notification.id) == event.id))
    assert stored == 'work_status_changed'  # Old SQLAlchemy enum can read it.
    rows = await NotificationRepository(session).list_by_member(team.reader.id, offset=0, limit=20)
    assert [NotificationOut.from_recipient(row).event_type.value for row in rows] == ['notice_reminder']


@pytest.mark.asyncio
async def test_delivery_waits_for_concurrent_membership_revocation(team, session, engine, monkeypatch):
    import asyncio
    from sqlalchemy import delete
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from app.modules.notification import outbox_relay as relay
    from app.modules.notification.activity import emit
    from app.modules.project.models import ProjectMember

    project_id, actor, removed = team.project.id, team.leader.id, team.reader.id
    event = await emit(session, 'work_comment', project_id=project_id, actor_id=actor,
                       recipients=[removed], target_id=uuid4(), title='제한된 작업')
    await session.commit()
    signal = AsyncMock()
    monkeypatch.setattr(relay, 'broadcast', signal)
    make_session = async_sessionmaker(engine)
    async with make_session() as membership_change, make_session() as worker:
        await membership_change.execute(delete(ProjectMember).where(
            col(ProjectMember.project_id) == project_id, col(ProjectMember.member_id) == removed))
        delivery = asyncio.create_task(relay._dispatch_pending(worker))
        try:
            done, _ = await asyncio.wait([delivery], timeout=.25)
            assert not done, 'delivery must wait for the uncommitted membership change'
            await membership_change.commit()
            assert await asyncio.wait_for(delivery, timeout=4) >= 1
        finally:
            if not delivery.done():
                delivery.cancel()
                await asyncio.gather(delivery, return_exceptions=True)
    assert await session.scalar(select(NotificationRecipient).where(col(NotificationRecipient.notification_id) == event.id)) is None
    assert all(call.args[0] is None or call.args[0][1]['notification_id'] != str(event.id)
               for call in signal.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize('has_delivery_id', [False, True])
async def test_replayed_stream_message_is_idempotent(team, session, engine, monkeypatch, has_delivery_id):
    import json
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from app.modules.notification import consumer
    from app.modules.notification.activity import emit
    from app.modules.notification.models import Notification
    monkeypatch.setattr(consumer, 'AsyncSessionDocker', async_sessionmaker(engine))
    ack = AsyncMock(side_effect=[ConnectionError(), None])
    monkeypatch.setattr(consumer.redis_client, 'xack', ack)
    monkeypatch.setattr(consumer.notification_manager, 'publish', AsyncMock())
    target = uuid4()
    event = await emit(session, 'work_comment', project_id=team.project.id, actor_id=team.leader.id,
                       recipients=[team.reader.id], target_id=target, title='파일', detail='새 댓글')
    payload = dict(event.payload)
    if not has_delivery_id:
        payload.pop('delivery_id')
        await session.rollback()
    else:
        await session.commit()
    data = {'data': json.dumps(payload)}
    key = str(uuid4())
    with pytest.raises(ConnectionError):
        await consumer._handle_message(key, data)
    await consumer._handle_message(key, data)
    if has_delivery_id:
        from app.modules.notification import outbox_relay as relay
        await relay._dispatch_pending(session)  # A stale outbox and the stream share the delivery ID.
        assert await session.get(Notification, event.id) is not None
    assert len((await session.scalars(select(Notification).where(Notification.target_id == target))).all()) == 1
    assert ack.await_count == 2

@pytest.mark.asyncio
async def test_one_database_failure_stays_pending_without_blocking_the_next_event(team, session, monkeypatch):
    from sqlalchemy import text
    from app.modules.notification import outbox_relay as relay
    from app.modules.notification.activity import emit
    from app.modules.notification.models import Notification

    keys = []
    for i in range(2):
        event = await emit(session, 'work_comment', project_id=team.project.id, actor_id=team.leader.id,
                           recipients=[team.reader.id], target_id=uuid4(), title=f'테스트 {i}')
        await session.flush()
        keys.append(event.id)
    await session.commit()
    original = relay.persist
    failed = set()

    async def intermittently_broken(db, key, payload, created_at):
        if key == keys[0] and key not in failed:
            failed.add(key)
            await db.execute(text('SELECT 1 / 0'))
        return await original(db, key, payload, created_at)

    monkeypatch.setattr(relay, 'persist', intermittently_broken)
    monkeypatch.setattr(relay, 'broadcast', AsyncMock())
    await relay._dispatch_pending(session)
    retry = await session.get(OutboxEvent, keys[0])
    assert retry.dispatched_at is None and retry.attempts == 1
    assert await session.get(Notification, keys[0]) is None
    assert await session.get(Notification, keys[1]) is not None
    await relay._dispatch_pending(session)
    assert retry.dispatched_at is not None and retry.attempts == 1
    assert await session.get(Notification, keys[0]) is not None
