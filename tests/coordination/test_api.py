import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, Header
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.database import get_session
from app.core.exception_handler import register_exception_handlers
from app.modules.coordination.router import router
from app.modules.favorite.models import Favorite  # noqa: F401
from app.modules.member.dependencies import get_current_member
from app.modules.member.models import Member
from app.modules.notice.models import Notice  # noqa: F401
from app.modules.project.models import Project, ProjectMember
from app.modules.resource.models import Resource  # noqa: F401
from app.modules.work.models import Work, WorkAssignee, WorkEvent

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def team(session, engine):
    roles = ("author", "worker", "peer", "other", "outsider")
    members = {role: Member(email=f"{uuid4()}@example.test", username=role) for role in roles}
    session.add_all(members.values())
    await session.flush()
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    project = Project(name="Release", leader_id=members["author"].id, start_date=now, end_date=now)
    session.add(project)
    await session.flush()
    session.add_all(ProjectMember(project_id=project.id, member_id=members[role].id) for role in roles[1:4])
    works = [Work(title=title, detail="private detail", author_id=members["author"].id,
                  project_id=project.id, start_date=now, end_date=now) for title in ("Alpha", "Beta", "Gamma")]
    works[2].source_message_id = uuid4()
    session.add_all(works)
    await session.flush()
    session.add_all(WorkAssignee(work_id=works[0].id, member_id=members[role].id) for role in ("worker", "other"))
    session.add_all([
        WorkEvent(work_id=works[2].id, actor_id=members["worker"].id, kind="approve", body="private review",
                  url="https://private.test", filename="private.pdf"),
        WorkEvent(work_id=works[0].id, actor_id=members["other"].id, kind="result", body="private artifact"),
    ])
    await session.commit()

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    factory = async_sessionmaker(engine, autoflush=False)

    async def db():
        async with factory() as connection:
            yield connection

    async def actor(role: str = Header()):
        return members[role]

    app.dependency_overrides[get_session] = db
    app.dependency_overrides[get_current_member] = actor
    base = f"/project/{project.id}/coordination"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def call(role, method="GET", path="", **kwargs):
            return await client.request(method, base + path, headers={"role": role}, **kwargs)
        yield SimpleNamespace(call=call, client=client, works=works, members=members, project=project)


def request_input(team, kind="transfer"):
    fields = {"progress": "draft", "working_material": "https://private.test/draft", "next_availability": "내일"} if kind == "transfer" else {}
    return dict(work_id=str(team.works[0].id), recipient_id=str(team.members["peer"].id), kind=kind,
                remaining="footnotes", **fields)


async def test_cycle_removal_and_deleted_work(team, session):
    alpha, beta, gamma = (work.id for work in team.works)
    assert (await team.call("outsider")).status_code == 403
    assert (await team.call("peer", "PUT", f"/dependencies/{alpha}/{beta}")).status_code == 403
    assert (await team.call("worker", "PUT", f"/dependencies/{alpha}/{beta}")).status_code == 200
    assert (await team.call("author", "PUT", f"/dependencies/{beta}/{gamma}")).status_code == 200
    assert (await team.call("author", "PUT", f"/dependencies/{gamma}/{alpha}")).status_code == 409
    assert (await team.call("author", "PUT", f"/dependencies/{alpha}/{alpha}")).status_code == 409
    rows = (await team.call("peer")).json()["data"]
    assert rows["works"][0]["end_date"]
    by_id = {row["id"]: row for row in rows["works"]}
    assert by_id[str(alpha)]["blocked"] and by_id[str(alpha)]["overdue"]
    team.works[1].is_deleted = True
    await session.commit()
    rows = (await team.call("peer")).json()["data"]
    assert not rows["dependencies"]
    assert (await team.call("worker", "DELETE", f"/dependencies/{alpha}/{beta}")).status_code == 200


async def test_transfer_requires_recipient_acceptance_and_replaces_one_slot(team, session):
    created = await team.call("worker", "POST", "/requests", json=request_input(team))
    assert created.status_code == 201, created.text
    path = f"/requests/{created.json()['data']}"
    assert (await team.call("author")).json()["data"]["requests"] == []
    assert (await team.call("worker", "PATCH", path, json={"action": "accept"})).status_code == 403
    assert (await team.call("other", "PATCH", path, json={"action": "accept"})).status_code == 404
    assert (await team.call("worker", "POST", "/requests", json=request_input(team))).status_code == 409
    responses = await asyncio.gather(*(team.call("peer", "PATCH", path, json={"action": "accept"}) for _ in range(2)))
    assert sorted(result.status_code for result in responses) == [200, 409]
    assignments = await session.scalars(select(WorkAssignee.member_id).where(WorkAssignee.work_id == team.works[0].id))
    assert set(assignments) == {team.members["other"].id, team.members["peer"].id}
    await session.refresh(team.works[0])
    assert team.works[0].author_id == team.members["author"].id


async def test_stale_transfer_and_help_decline(team, session):
    created = await team.call("worker", "POST", "/requests", json=request_input(team))
    path = f"/requests/{created.json()['data']}"
    team.works[0].title = "Updated"
    await session.commit()
    assert (await team.call("peer")).json()["data"]["requests"][0]["status"] == "stale"
    assert (await team.call("peer", "PATCH", path, json={"action": "accept"})).status_code == 409
    assert (await team.call("worker", "POST", "/requests", json=request_input(team))).status_code == 201
    help_request = await team.call("author", "POST", "/requests", json=request_input(team, "help"))
    assert help_request.status_code == 201
    assert (await team.call("peer", "PATCH", f"/requests/{help_request.json()['data']}",
                            json={"action": "decline"})).json()["data"] == "declined"


async def test_portfolio_is_personal_and_offline_review_is_versioned(team):
    results = (await team.call("worker")).json()["data"]["evidence"]
    assert {(item["title"], item["summary"]) for item in results} == {
        ("Alpha", "작업 담당"), ("대화에서 만든 작업", "검토 승인"),
    }
    assert all(set(item) == {"id", "title", "summary"} for item in results)
    data = {"title": "회의 진행", "summary": "오프라인 회의 진행", "reviewer_id": str(team.members["peer"].id)}
    response = await team.call("worker", "POST", "/offline", json=data)
    assert response.status_code == 201, response.text
    path = f"/offline/{response.json()['data']}"
    assert (await team.call("author")).json()["data"]["offline"] == []
    assert (await team.call("worker", "PATCH", path + "/review", json={"action": "confirm", "version": 1})).status_code == 404
    assert (await team.call("peer", "PATCH", path + "/review",
                            json={"action": "correct", "version": 1, "correction": "날짜를 추가해 주세요."})).status_code == 200
    assert (await team.call("worker", "PUT", path, json={**data, "version": 1})).status_code == 409
    assert (await team.call("worker", "PUT", path, json={**data, "version": 2})).status_code == 200
    assert (await team.call("peer", "PATCH", path + "/review", json={"action": "confirm", "version": 3})).status_code == 200
    assert (await team.call("worker", "DELETE", path + "?version=4")).status_code == 200
