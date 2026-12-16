import asyncio
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import pytest
import pytest_asyncio
from fastapi import FastAPI, Header
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.database import get_session
from app.core.exception_handler import register_exception_handlers
from app.modules.chat import models as chat_models  # noqa: F401
from app.modules.favorite import models as favorite_models  # noqa: F401
from app.modules.member.dependencies import get_current_member
from app.modules.member.models import Member
from app.modules.notice import models as notice_models  # noqa: F401
from app.modules.project.models import Project, ProjectMember
from app.modules.resource import models as resource_models  # noqa: F401
from app.modules.revisions.router import router as revision_router
from app.modules.submission.router import router
from app.modules.work.models import Work, WorkAttachment, WorkEvent
from app.modules.work.router import project_work_router

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def team(session, engine):
    members = {role: Member(email=f"{uuid4()}@example.test") for role in ("lead", "owner", "peer", "outsider")}
    session.add_all(members.values())
    await session.flush()
    now = datetime.now(timezone.utc)
    leader, owner, peer = [members[role] for role in ("lead", "owner", "peer")]
    main, other = [Project(name=label, leader_id=leader.id, start_date=now, end_date=now)
                   for label in ("main", "other")]
    session.add_all([main, other])
    await session.flush()
    session.add_all(ProjectMember(project_id=main.id, member_id=member.id) for member in (owner, peer))
    works = [Work(project_id=project.id, author_id=owner.id, title="결과", detail="",
                  start_date=now, end_date=now) for project in (main, other)]
    session.add_all(works)
    await session.flush()
    task, foreign_task = works
    file = WorkAttachment(work_id=task.id, data=b"private PDF")
    session.add(file)
    file_event = WorkEvent(work_id=task.id, kind="attachment", actor_id=owner.id, body="",
                           attachment_id=file.id, filename="팀.pdf", content_type="application/pdf")
    foreign_event = WorkEvent(work_id=foreign_task.id, kind="result", actor_id=owner.id, body="",
                              version=1, url="https://example.test/foreign")
    session.add_all([file_event, foreign_event])
    await session.commit()

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    app.include_router(project_work_router)
    app.include_router(revision_router)
    factory = async_sessionmaker(engine, autoflush=False)

    async def db():
        async with factory() as connection:
            yield connection

    async def actor(role: str = Header()):
        return members[role]

    app.dependency_overrides[get_session] = db
    app.dependency_overrides[get_current_member] = actor
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def call(role, method="GET", suffix="", **kwargs):
            return await client.request(method, f"/project/{main.id}/submission{suffix}", headers={"role": role}, **kwargs)

        async def work(role, kind, **kwargs):
            response = await client.post(f"/project/{main.id}/work/{task.id}/activity", headers={"role": role},
                                         json={"kind": kind, "body": "결과 확인", **kwargs})
            assert response.is_success, response.text
            return response.json()["data"]

        yield SimpleNamespace(call=call, work=work, ids={key: str(member.id) for key, member in members.items()},
                              task=task, foreign_task=foreign_task, foreign_event=foreign_event,
                              file=file, file_event=file_event, client=client)


def config(team, conditions, **changes):
    return dict(revision=0, source="팀 과제 안내", source_verified=True, deadline="2026-12-31T18:00:00+09:00",
                destination="LMS", submitter_id=team.ids["owner"], backup_id=team.ids["lead"],
                conditions=conditions) | changes


def condition(kind, **changes):
    return dict(id=str(uuid4()), kind=kind, label="확인") | changes


def result(response):
    assert response.is_success, response.text
    return response.json()["data"]


async def confirm(team, role, state, item, checked=True):
    check = next(check for check in state["checks"] if check["id"] == item["id"])
    return await team.call(role, "PUT", f"/conditions/{item['id']}/confirmation",
                           json={"token": check["token"], "confirmed": checked})


async def test_membership_and_configuration_conflicts(team):
    manual = condition("team")
    payload = config(team, [manual])
    assert (await team.call("outsider")).status_code == 403
    assert (await team.call("peer", "PUT", json=payload)).status_code == 403
    assert (await team.call("lead", "PUT", json=payload | {"source_verified": False})).status_code == 422
    foreign = condition("link", work_id=str(team.foreign_task.id), event_id=str(team.foreign_event.id))
    assert (await team.call("lead", "PUT", json=config(team, [foreign]))).status_code == 400
    result(await team.call("lead", "PUT", json=payload))
    assert (await team.call("lead", "PUT", json=payload)).status_code == 409
    status = result(await team.call("peer"))
    assert str(team.foreign_event.id) not in {item["event_id"] for item in status["candidates"]}


async def test_confirm_review_zip_and_report_then_fail_closed(team, session):
    link = await team.work("owner", "result", url="https://example.test/first")
    review = await team.work("owner", "request", reviewer_id=team.ids["peer"])
    await team.work("peer", "approve", review_request_id=review["id"])
    file_condition = condition("file", work_id=str(team.task.id), event_id=str(team.file_event.id),
                               format="pdf", filename="팀.pdf", max_bytes=11)
    link_condition = condition("link", work_id=str(team.task.id), event_id=link["id"])
    individual = condition("individual")
    manual = condition("team")
    state = result(await team.call("lead", "PUT", json=config(team, [file_condition, link_condition, individual, manual])))
    assert not state["ready"] and state["can_download"]
    response = await team.call("peer", suffix="/files.zip", params={"snapshot": state["snapshot"]})
    assert response.is_success
    with ZipFile(BytesIO(response.content)) as archive:
        assert archive.namelist() == ["01-팀.pdf"]
        assert archive.read("01-팀.pdf") == b"private PDF"
    owner_state = result(await team.call("owner"))
    assert (await confirm(team, "owner", owner_state, link_condition)).status_code == 403
    peer_state = result(await team.call("peer"))
    state = result(await confirm(team, "peer", peer_state, link_condition))
    assert (await confirm(team, "peer", peer_state, link_condition)).status_code == 409
    state = result(await confirm(team, "peer", state, manual))
    for actor in ("peer", "lead", "owner"):
        state = result(await confirm(team, actor, result(await team.call(actor)), individual))
    assert state["ready"] and state["can_report"]
    body = {"token": state["snapshot"], "note": "접수번호 42"}
    assert (await team.call("peer", "POST", "/report", json=body)).status_code == 403
    first, duplicate = await asyncio.gather(*(team.call("owner", "POST", "/report", json=body) for _ in range(2)))
    assert sorted([first.status_code, duplicate.status_code]) == [200, 409]

    peer_state = result(await team.call("peer"))
    await team.work("owner", "result", url="https://example.test/new")
    assert (await confirm(team, "peer", peer_state, link_condition)).status_code == 409
    assert (await team.call("owner", "POST", "/report", json=body)).status_code == 409
    state = result(await team.call("peer"))
    assert not state["ready"] and not state["can_download"] and not state["report"]["current"]
    issues = {check["id"]: check["issue"] for check in state["checks"]}
    assert issues == {file_condition["id"]: "review", link_condition["id"]: "superseded",
                      individual["id"]: None, manual["id"]: None}

    await session.delete(team.file)
    await session.commit()
    state = result(await team.call("peer"))
    assert state["checks"][0]["issue"] == "missing"
