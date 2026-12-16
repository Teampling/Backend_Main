import asyncio
import runpy
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from sqlalchemy import text
from sqlmodel import col, select

from app.modules.notification.models import OutboxEvent
from app.modules.revisions.router import router
from app.modules.work.router import project_work_router
from tests.work.test_collaboration import event, team

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def mount_revisions(monkeypatch):
    include = FastAPI.include_router

    def include_revisions(app, routes, *args, **kwargs):
        include(app, routes, *args, **kwargs)
        if routes is project_work_router:
            include(app, router)

    monkeypatch.setattr(FastAPI, "include_router", include_revisions)


async def pending(team):
    source = (await event(team, "worker", "result")).json()["data"]
    request = (await event(team, "worker", "request", reviewer_id=team.ids["peer"])).json()["data"]
    return dict(source_event_id=source["id"], expected_head_id=request["id"], owner_id=team.ids["worker"],
                page=1, region="표", requested_change="수치 확인")


async def test_required_returns_to_owner_and_needs_a_fresh_review(team, session):
    payload = await pending(team)
    created = await team.call("peer", "POST", "/revisions", json=payload)
    assert created.status_code == 201, created.text
    issue = created.json()["data"]
    assert issue["required"] is True
    path = "/revisions/" + issue["id"]
    assert (await team.call("peer")).json()["data"]["review_status"] == "changes"
    activity = (await team.call("worker", suffix="/activity")).json()["data"]
    assert activity["review_request_id"] is None
    assert [(e["kind"], e["body"]) for e in activity["events"][-1:]] == [("changes", "수치 확인")]
    assert (await event(team, "worker", "request", reviewer_id=team.ids["peer"])).status_code == 409
    assert (await team.call("worker", "PATCH", json={"state": "done"})).status_code == 409
    corrected = (await event(team, "worker", "result")).json()["data"]
    response = dict(action="respond", revision=1, response_event_id=corrected["id"],
                    response_page=1, changed_location="고친 표")
    assert (await team.call("worker", "PATCH", path, json=response)).is_success
    fresh = (await event(team, "worker", "request", reviewer_id=team.ids["peer"])).json()["data"]
    assert (await event(team, "peer", "approve", review_request_id=fresh["id"])).status_code == 409
    assert (await team.call("peer", "PATCH", path, json=dict(action="resolve", revision=2))).is_success
    assert (await event(team, "peer", "approve", review_request_id=payload["expected_head_id"])).status_code == 409
    assert (await event(team, "peer", "approve", review_request_id=fresh["id"])).is_success
    assert (await team.call("worker", "PATCH", json={"state": "done"})).is_success
    assert (await team.call("peer", "PATCH", path, json=dict(action="reopen", revision=3))).is_success
    current = (await team.call("worker")).json()["data"]
    assert (current["review_status"], current["state"]) == ("changes", "doing")
    rows = col(OutboxEvent.payload)
    notifications = (await session.scalars(select(rows).where(
        rows["target_id"].astext == str(team.task.id), rows["action_type"].astext.like("revision_%"),
    ).order_by(col(OutboxEvent.created_at)))).all()
    assert [(n["action_type"], n["recipient_ids"]) for n in notifications] == [
        ("revision_requested", [team.ids["worker"]]), ("revision_responded", [team.ids["peer"]]),
        ("revision_resolved", [team.ids["worker"]]), ("revision_requested", [team.ids["worker"]]),
    ]
    assert all(n["title"] == team.task.title and "수치 확인" not in n["detail"]
               and "고친 표" not in n["detail"] for n in notifications)


async def test_feedback_is_nonblocking_and_required_is_strict(team):
    payload = await pending(team)
    for value in ("false", 0, None):
        assert (await team.call("peer", "POST", "/revisions", json=payload | {"required": value})).status_code == 422
    note = await team.call("peer", "POST", "/revisions", json=payload | {"required": False})
    assert note.status_code == 201 and not note.json()["data"]["required"]
    assert (await event(team, "peer", "approve", review_request_id=payload["expected_head_id"])).is_success
    assert (await team.call("worker", "PATCH", json={"state": "done"})).is_success


async def test_racing_required_and_approval_never_leaves_approved(team):
    payload = await pending(team)
    created, approval = await asyncio.gather(
        team.call("peer", "POST", "/revisions", json=payload),
        event(team, "peer", "approve", review_request_id=payload["expected_head_id"]),
    )
    assert created.status_code == 201 and approval.status_code in (200, 409)
    assert (await team.call("worker")).json()["data"]["review_status"] == "changes"


async def test_required_migration_reopens_legacy_unresolved_reviews(engine):
    migration = runpy.run_path(str(Path(__file__).parents[2] / "alembic/versions/71c0a1100010_required_revisions.py"))
    assert migration["revision"] == "71c0a1100010" and migration["down_revision"] == "71c0a1100009"

    def migrate(conn):
        conn.execute(text("SET LOCAL search_path = pg_temp"))
        conn.execute(text("CREATE TYPE pg_temp.workstate AS ENUM ('planned', 'doing', 'done')"))
        conn.execute(text("CREATE TEMP TABLE works (id int PRIMARY KEY, review_status text, state pg_temp.workstate)"))
        conn.execute(text("CREATE TEMP TABLE revision_issues (work_id int, status text)"))
        conn.execute(text("INSERT INTO works VALUES (1,'approved','done'),(2,'approved','done'),(3,'requested','doing')"))
        conn.execute(text("INSERT INTO revision_issues VALUES (1,'open'),(2,'resolved'),(3,'responded')"))
        with Operations.context(MigrationContext.configure(conn)):
            migration["upgrade"]()
            assert conn.scalars(text("SELECT required FROM revision_issues")).all() == [True] * 3
            assert conn.execute(text("SELECT review_status, state FROM works ORDER BY id")).all() == [
                ("changes", "doing"), ("approved", "done"), ("changes", "doing"),
            ]
            conn.execute(text("INSERT INTO revision_issues (work_id, status) VALUES (2, 'open')"))
            assert conn.scalars(text("SELECT required FROM revision_issues")).all() == [True] * 4
            migration["downgrade"]()
            assert conn.scalar(text("SELECT count(*) FROM revision_issues")) == 4

    async with engine.connect() as conn:
        await conn.run_sync(migrate)
        await conn.rollback()
