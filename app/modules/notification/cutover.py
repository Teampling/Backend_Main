"""Read-only checks for the one-time legacy notification cutover."""
import argparse
import asyncio
import json
from dataclasses import asdict, dataclass

from sqlalchemy import func, select
from sqlmodel import col

from app.core.database import AsyncSessionDocker
from app.core.redis import redis_client
from .constants import NOTIFICATION_GROUP_NAME as GROUP, NOTIFICATION_STREAM_NAME as STREAM
from .models import OutboxEvent


@dataclass(frozen=True)
class Backlog:
    outbox: int
    pending: int | None
    unread: int | None

    @property
    def drained(self) -> bool:
        return self.outbox == self.pending == self.unread == 0


def classify_backlog(outbox: int, stream_length: int, groups: list[dict]) -> Backlog:
    group = next((row for row in groups if row.get('name') == GROUP), None)
    if group is None:
        return Backlog(outbox, 0 if stream_length == 0 else None, stream_length)
    return Backlog(outbox, group.get('pending'), group.get('lag'))


async def check() -> Backlog:
    async with AsyncSessionDocker() as session:
        count = await session.scalar(select(func.count()).select_from(OutboxEvent).where(
            col(OutboxEvent.dispatched_at).is_(None)))
    stream_length = await redis_client.xlen(STREAM)
    groups = await redis_client.xinfo_groups(STREAM) if await redis_client.exists(STREAM) else []
    return classify_backlog(count or 0, stream_length, groups)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--writers-paused', action='store_true', required=True,
                        help='Confirm that writes are fenced; the probe does not fence writers.')
    parser.parse_args()
    try:
        backlog = asyncio.run(check())
    except Exception as error:
        print(json.dumps({'drained': False, 'diagnostic': type(error).__name__}))
        return 2
    print(json.dumps({**asdict(backlog), 'drained': backlog.drained}))
    return 0 if backlog.drained else 1


if __name__ == '__main__':
    raise SystemExit(main())
