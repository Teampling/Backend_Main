import asyncio
from contextlib import suppress
from typing import cast


import pytest
from fastapi import WebSocket
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.modules.notification import realtime


@pytest.mark.asyncio
async def test_sockets_catch_up_only_after_redis_subscription_confirmation(monkeypatch, team, engine):
    replies = asyncio.Queue()

    class PubSub:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def subscribe(self, channel):
            assert channel.endswith(str(member_id))

        async def listen(self):
            while True:
                item = await replies.get()
                if isinstance(item, Exception):
                    raise item
                yield item

    class Socket:
        def __init__(self):
            self.frames = asyncio.Queue()

        async def send_json(self, message):
            self.frames.put_nowait(message)

    member_id, version = team.reader.id, team.reader.session_version
    monkeypatch.setattr(realtime, 'AsyncSessionDocker', async_sessionmaker(engine))
    monkeypatch.setattr(realtime.redis_client, 'pubsub', lambda: PubSub())
    manager = realtime.NotificationConnectionManager()
    manager.retry_delay = 0
    first, second, late = Socket(), Socket(), Socket()
    await manager.connect(member_id, cast(WebSocket, first), version)
    task = manager.sub_tasks[member_id]
    await manager.connect(member_id, cast(WebSocket, second), version)
    try:
        await asyncio.sleep(0)
        assert first.frames.empty() and second.frames.empty()
        replies.put_nowait({'type': 'subscribe'})
        ready = {'type': 'notification_subscription_ready'}
        assert await asyncio.wait_for(first.frames.get(), 0.5) == ready
        assert await asyncio.wait_for(second.frames.get(), 0.5) == ready
        await manager.connect(member_id, cast(WebSocket, late), version)
        assert await asyncio.wait_for(late.frames.get(), 0.5) == ready
        replies.put_nowait({'type': 'message', 'data': '{"event_type":"project_member_removed"}'})
        for socket in (first, second, late):
            assert await asyncio.wait_for(socket.frames.get(), 0.5) == {'event_type': 'project_member_removed'}
        replies.put_nowait(ConnectionError('transient Redis failure'))
        replies.put_nowait({'type': 'subscribe'})
        for socket in (first, second, late):
            assert await asyncio.wait_for(socket.frames.get(), 0.5) == ready
    finally:
        for socket in (first, second, late):
            manager.disconnect(member_id, cast(WebSocket, socket))
        with suppress(asyncio.CancelledError):
            await task
