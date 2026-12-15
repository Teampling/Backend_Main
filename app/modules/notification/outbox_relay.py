import asyncio
import logging

from app.core.database import AsyncSessionDocker
from .constants import OUTBOX_BATCH_SIZE, OUTBOX_POLL_INTERVAL_SECONDS
from .delivery import broadcast, persist
from .repository import OutboxEventRepository

logger = logging.getLogger(__name__)


async def _dispatch_pending(session) -> int:
    repository = OutboxEventRepository(session)
    pending = await repository.get_undispatched(limit=OUTBOX_BATCH_SIZE)
    signals = []
    for event in pending:
        try:
            async with session.begin_nested():
                delivery = await persist(session, event.id, event.payload, event.created_at)
            await repository.mark_dispatched(event)
            signals.append(delivery)
        except Exception:
            logger.exception('Inbox delivery failed; will retry: %s', event.id)
            await repository.mark_failed(event)
    # The outbox stamp and the recipient rows become visible atomically. No Redis
    # round-trip while holding DB locks; a lost hint is repaired by reconciliation.
    await session.commit()
    for start in range(0, len(signals), 8):
        await asyncio.gather(*(broadcast(signal) for signal in signals[start:start + 8]))
    return len(signals)


async def run_outbox_relay():
    while True:
        try:
            async with AsyncSessionDocker() as session:
                processed = await _dispatch_pending(session)
        except Exception:
            logger.exception('Inbox relay batch failed')
            processed = 0
        await asyncio.sleep(0 if processed >= OUTBOX_BATCH_SIZE else OUTBOX_POLL_INTERVAL_SECONDS)
