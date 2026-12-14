import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, Header
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.database import get_session
from app.modules.chat.models import ChatRoom  # noqa: F401
from app.modules.favorite.models import Favorite  # noqa: F401
from app.modules.member.dependencies import get_current_member
from app.modules.member.models import Member
from app.modules.notice.models import Notice  # noqa: F401
from app.modules.project.models import Project, ProjectMember
from app.modules.resource.models import Resource  # noqa: F401
from app.modules.revisions.router import router
from app.modules.work.models import Work, WorkAssignee, WorkEvent

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def review(session, engine):
    users = {role: Member(email=f"{uuid4()}@example.test") for role in ("reviewer", "owner", "peer", "outsider")}
    session.add_all(users.values())
    await session.flush()
    now = datetime.now(timezone.utc)
    project = Project(name="검토", leader_id=users["reviewer"].id, start_date=now, end_date=now)
    session.add(project)
    await session.flush()
    session.add_all(ProjectMember(project_id=project.id, member_id=users[role].id) for role in ("owner", "peer"))
    work = Work(project_id=project.id, author_id=users["owner"].id, reviewer_id=users["reviewer"].id,
                title="결과 확인", detail="", start_date=now, end_date=now)
    other = Work(project_id=project.id, author_id=users["owner"].id,
                 title="다른 작업", detail="", start_date=now, end_date=now)
    session.add_all([work, other])
    await session.flush()
    session.add(WorkAssignee(work_id=work.id, member_id=users["owner"].id))
    source = WorkEvent(work_id=work.id, actor_id=users["owner"].id, kind="result", body="이전", version=1, created_at=now)
    result = WorkEvent(work_id=work.id, actor_id=users["owner"].id, kind="result", body="이후", version=2,
                       created_at=now + timedelta(microseconds=1))
    foreign = WorkEvent(work_id=other.id, actor_id=users["owner"].id, kind="result", body="비공개", version=1)
    session.add_all([source, result, foreign])
    await session.commit()

    app = FastAPI()
    app.include_router(router)
    factory = async_sessionmaker(engine, autoflush=False)

    async def db():
        async with factory() as connection:
            yield connection

    async def actor(role: str = Header()):
        return users[role]

    app.dependency_overrides[get_session] = db
    app.dependency_overrides[get_current_member] = actor
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        root = f"/project/{project.id}/work/{work.id}/revisions"

        async def call(role, method="GET", issue_id="", **kwargs):
            return await client.request(method, root + ("/" + issue_id if issue_id else ""),
                                        headers={"role": role}, **kwargs)

        yield call, source, result, foreign, users


async def test_review_lifecycle_enforces_project_roles_event_scope_and_optimistic_lock(review):
    call, source, result, foreign, users = review
    inputs = dict(source_event_id=str(source.id), expected_head_id=str(result.id),
                  owner_id=str(users["owner"].id), page=2, region="범례", requested_change="단위를 추가해 주세요")
    assert (await call("outsider")).status_code == 403
    assert (await call("peer", "POST", json=inputs)).status_code == 403
    assert (await call("reviewer", "POST", json=inputs | {"expected_head_id": str(source.id)})).status_code == 409
    assert (await call("reviewer", "POST", json=inputs | {"source_event_id": str(foreign.id)})).status_code == 404
    assert (await call("reviewer", "POST", json=inputs | {"owner_id": str(users["peer"].id)})).status_code == 400
    attempts = await asyncio.gather(*(call("reviewer", "POST", json=inputs) for _ in range(2)))
    assert sorted(reply.status_code for reply in attempts) == [201, 409]
    created = next(reply for reply in attempts if reply.status_code == 201)
    issue = created.json()["data"]
    issue_id = issue["id"]
    assert issue["source"]["id"] == str(source.id)
    assert (await call("reviewer", "POST", json=inputs)).status_code == 409

    response = dict(action="respond", revision=1, response_event_id=str(result.id),
                    response_page=3, changed_location="상단 범례에 단위 추가")
    assert (await call("peer", "PATCH", issue_id, json=response)).status_code == 403
    assert (await call("owner", "PATCH", issue_id, json=response | {"response_event_id": str(foreign.id)})).status_code == 404
    linked = await call("owner", "PATCH", issue_id, json=response)
    assert linked.status_code == 200, linked.text
    assert linked.json()["data"]["response"]["id"] == str(result.id)
    assert (await call("owner", "PATCH", issue_id, json=response)).status_code == 409

    resolve = dict(action="resolve", revision=2)
    assert (await call("owner", "PATCH", issue_id, json=resolve)).status_code == 403
    resolved = await call("reviewer", "PATCH", issue_id, json=resolve)
    assert resolved.json()["data"]["status"] == "resolved"
    reopened = await call("reviewer", "PATCH", issue_id, json=dict(action="reopen", revision=3))
    assert reopened.json()["data"]["status"] == "open"
    assert (await call("owner", "PATCH", issue_id, json=response | {"revision": 4})).status_code == 400
    listed = (await call("peer")).json()["data"]
    assert [(row["revision"], row["status"], row["response_page"]) for row in listed] == [(4, "open", 3)]
