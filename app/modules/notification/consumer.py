"""Drain pre-upgrade Redis stream entries, including abandoned pending deliveries."""
import asyncio
import json
import logging
from uuid import NAMESPACE_URL, UUID, uuid5

import redis

from app.core.database import AsyncSessionDocker
from app.core.redis import redis_client
from .constants import (
    CONSUMER_BLOCK_MS, CONSUMER_NAME, CONSUMER_READ_COUNT,
    NOTIFICATION_GROUP_NAME as GROUP, NOTIFICATION_STREAM_NAME as STREAM,
)
from .delivery import broadcast, persist
from .realtime import notification_manager  # noqa: F401 - legacy integration hook

logger = logging.getLogger(__name__)


async def _handle_message(message_id: str, fields: dict):
    payload = json.loads(fields['data'])
    delivery_id = payload.get('delivery_id')
    key = UUID(delivery_id) if delivery_id else uuid5(NAMESPACE_URL, f'teampling:{STREAM}:{message_id}')
    async with AsyncSessionDocker() as session:
        delivery = await persist(session, key, payload)
        await session.commit()
    await broadcast(delivery)
    await redis_client.xack(STREAM, GROUP, message_id)


async def _process(messages):
    for message_id, fields in messages:
        try:
            await _handle_message(message_id, fields)
        except Exception:
            logger.exception('Pending legacy notification %s', message_id)


async def run_notification_consumer():
    cursor = '0-0'
    ready = False
    while True:
        try:
            if not ready:
                try:
                    await redis_client.xgroup_create(STREAM, GROUP, id='0-0', mkstream=True)
                except redis.exceptions.ResponseError as error:
                    if 'BUSYGROUP' not in str(error):
                        raise
                ready = True
            cursor, claimed, *_ = await redis_client.xautoclaim(
                STREAM, GROUP, CONSUMER_NAME, 60000, cursor, count=CONSUMER_READ_COUNT)
            await _process(claimed)
            rows = await redis_client.xreadgroup(GROUP, CONSUMER_NAME, {STREAM: '>'},
                                                 count=CONSUMER_READ_COUNT, block=CONSUMER_BLOCK_MS)
            for _, messages in rows:
                await _process(messages)
        except Exception:
            ready = False
            logger.exception('Retrying legacy notification stream')
            await asyncio.sleep(5)
