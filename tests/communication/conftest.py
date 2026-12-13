from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.database import get_session
from app.modules.chat.router import router as chat
from app.modules.favorite.models import Favorite  # noqa: F401 — register ORM relationships
from app.modules.member.dependencies import get_current_member
from app.modules.member.models import Member
from app.modules.notice.router import router as notice
from app.modules.notification.router import router as notification
from app.modules.project.models import Project, ProjectMember
from app.modules.resource.models import Resource  # noqa: F401
from app.modules.work.models import Work  # noqa: F401


@pytest_asyncio.fixture
async def team(session):
    leader, reader, other, outsider = [
        Member(email=f"{uuid4()}@example.test", username=name)
        for name in ("leader", "reader", "other", "outsider")
    ]
    now = datetime.now(timezone.utc)
    project = Project(name="Team", leader_id=leader.id, start_date=now, end_date=now)
    session.add_all([leader, reader, other, outsider, project])
    await session.flush()
    session.add_all([ProjectMember(project_id=project.id, member_id=m.id) for m in (reader, other)])
    await session.commit()
    app = FastAPI()
    for router in (notice, chat, notification):
        app.include_router(router)
    app.dependency_overrides[get_session] = lambda: session
    state = SimpleNamespace(project=project, leader=leader, reader=reader, other=other,
                            outsider=outsider, user=leader)
    app.dependency_overrides[get_current_member] = lambda: state.user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        state.client = client
        yield state
