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
from app.modules.chat.models import ChatMessage, ChatRoom, ChatRoomMember
from app.modules.favorite.models import Favorite  # noqa: F401 - register relationships
from app.modules.member.dependencies import get_current_member
from app.modules.member.models import Member
from app.modules.notice.models import Notice  # noqa: F401
from app.modules.notification.models import OutboxEvent
from app.modules.project.models import Project, ProjectMember
from app.modules.resource.models import Resource  # noqa: F401
from app.modules.work.models import Work, WorkAssignee
from app.modules.work.router import project_work_router, work_router
from app.shared.enums import ChatRoomType

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def team(session, engine):
    roles = ("lead", "author", "worker", "peer", "outsider")
    members = {role: Member(email=f"{uuid4()}@example.org") for role in roles}
    session.add_all(members.values())
    await session.flush()
    ids = {k: v.id for k, v in members.items()}
    now = datetime.now(timezone.utc)
    p, other = [Project(name=name, leader_id=ids["lead"], start_date=now, end_date=now)
                for name in ("team", "other")]
    session.add_all([p, other])
    await session.flush()
    session.add_all(ProjectMember(project_id=p.id, member_id=ids[k]) for k in roles[1:4])
    task = Work(project_id=p.id, author_id=ids["author"], title="draft", detail="",
                start_date=now, end_date=now)
    session.add(task)
    await session.flush()
    session.add(WorkAssignee(work_id=task.id, member_id=ids["worker"]))
    await session.commit()

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(work_router)
    app.include_router(project_work_router)
    factory = async_sessionmaker(engine, autoflush=False)

    async def db():
        async with factory() as connection:
            yield connection

    async def actor(role: str = Header()):
        return members[role]

    app.dependency_overrides[get_session] = db
    app.dependency_overrides[get_current_member] = actor
    base = f"/project/{p.id}/work"
    path = f"{base}/{task.id}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def call(role, method="GET", suffix="", *, path=path, **kwargs):
            return await client.request(method, path + suffix, headers={"role": role}, **kwargs)

        yield SimpleNamespace(call=call, p=p, other=other, task=task, base=base, path=path,
                              ids={k: str(v) for k, v in ids.items()}, members=members)


async def test_assignee_can_edit_plan_but_not_reassign_or_delete(team):
    call = team.call
    changes = dict(title="updated", detail="instructions", state="doing", all_day=False,
                   start_date="2026-12-15T11:30:00+09:00", end_date="2026-12-16T17:40:00+09:00")
    for role in ("peer", "lead", "outsider"):
        for patch in ({"state": "doing"}, changes):
            assert (await call(role, "PATCH", json=patch)).status_code == 403
    for ids in ([], [team.ids["worker"]], [team.ids["peer"]]):
        assert (await call("worker", "PATCH", json={**changes, "assignee_ids": ids})).status_code == 403
    assert (await call("author")).json()["data"]["title"] == "draft"
    result = await call("worker", "PATCH", json=changes)
    assert result.status_code == 200, result.text
    saved = (await call("author")).json()["data"]
    assert saved.items() >= dict(title="updated", detail="instructions", state="doing", all_day=False,
                                 author_id=team.ids["author"], assignee_ids=[team.ids["worker"]]).items()
    assert saved["start_date"].startswith("2026-12-15T02:30:00")
    assert saved["end_date"].startswith("2026-12-16T08:40:00")
    assert (await call("worker", "PATCH", json={"all_day": True})).json()["data"]["all_day"]
    assert (await call("worker", "DELETE")).status_code == 403
    assert (await call("author", "PATCH", json={"title": "revise", "assignee_ids": []})).json()["data"]["assignee_ids"] == []
    for patch in ({"state": "done"}, changes):
        assert (await call("worker", "PATCH", json=patch)).status_code == 403
    assert (await call("worker", "PUT", "/checklist", json={"items": []})).status_code == 403


async def test_assignee_plan_change_invalidates_approval_before_completion(team):
    assert (await event(team, "worker", "result", "v1")).is_success
    request = (await event(team, "worker", "request", reviewer_id=team.ids["peer"])).json()["data"]
    assert (await event(team, "peer", "approve", "", review_request_id=request["id"])).is_success
    combined = await team.call("worker", "PATCH", json={"title": "v2", "state": "done"})
    assert combined.status_code == 409 and combined.json()["code"] == "REVIEW_REQUIRED"
    assert (await team.call("author")).json()["data"]["title"] == "draft"
    assert (await team.call("worker", "PATCH", json={"state": "done"})).is_success
    changed = (await team.call("worker", "PATCH", json={"title": "v2"})).json()["data"]
    assert (changed["state"], changed["review_status"]) == ("doing", "changes")
    assert (await team.call("worker", "PATCH", json={"state": "done"})).status_code == 409


async def test_archived_project_is_inaccessible_even_to_lead(team, session):
    other = f"/project/{team.other.id}/work/{team.task.id}"
    assert (await team.call("lead", path=other)).status_code == 404
    team.p.is_deleted = True
    await session.commit()
    for path in (team.path, team.base, team.base + "/stats"):
        assert (await team.call("lead", path=path)).status_code == 404
    assert (await team.call("worker", "PATCH", json={"state": "done"})).status_code == 404


async def test_personal_feed_filters_before_paging_and_excludes_departed(team, session):
    async def mine(role, query=""):
        return (await team.call(role, path="/work/me" + query)).json()["data"]

    assert (await mine("worker"))["total"] == 0
    assert (await mine("worker", "?relation=all&keyword=draft&states=planned"))["total"] == 1
    assert (await mine("worker", "?relation=assigned&states=done"))["total"] == 0
    session.add(WorkAssignee(work_id=team.task.id, member_id=team.task.author_id))
    session.add(Work(project_id=team.p.id, author_id=team.task.author_id, title="second", detail="",
                     start_date=team.task.start_date, end_date=team.task.end_date))
    await session.commit()
    second = await mine("author", "?relation=all&size=1&page=2")
    assert second["total"] == 2 and [x["title"] for x in second["items"]] == ["draft"]
    assert (await mine("author", "?relation=assigned"))["total"] == 1
    assert (await mine("author", "?relation=all&due_before=2000-01-01"))["total"] == 0
    await session.delete(await session.get(ProjectMember, (team.p.id, team.task.author_id)))
    await session.commit()
    assert (await mine("author"))["total"] == 0
    assert (await mine("author", "?relation=all"))["total"] == 0
    team.p.is_deleted = True
    await session.commit()
    assert (await mine("worker", "?relation=all"))["total"] == 0


def new_work(team, **changes):
    return dict(project_id=str(team.p.id), title="create", detail="", start_date="2026-12-13",
                end_date="2026-12-13") | changes


async def test_legacy_summary_and_all_day_kst_boundaries(team):
    legacy = (await team.call("author")).json()["data"]
    assert legacy.items() >= dict(review_status="none", reviewer_id=None, comment_count=0,
                                  attachment_count=0, preview_id=None, checklist_done=0,
                                  checklist_total=0, all_day=False, source_message_id=None).items()
    data = new_work(team, all_day=True)
    reply = await team.call("author", "POST", path=team.base, json=data)
    assert reply.status_code == 201, reply.text
    result = reply.json()["data"]
    assert result["all_day"] and result["start_date"].startswith("2026-12-12T15:00:00")
    assert result["end_date"].startswith("2026-12-13T14:59:59")
    updated = await team.call("author", "PATCH", path=team.base + "/" + result["id"],
                              json={"end_date": "2026-12-13T15:01:00Z"})
    assert updated.json()["data"]["end_date"].startswith("2026-12-14T14:59:59")
    for invalid in ({"state": None}, {"review_status": "approved"}, {"title": " "},
                    {"detail": "x" * 20001}, {"all_day": None}, {"author_id": team.ids["peer"]}):
        assert (await team.call("author", "PATCH", json=invalid)).status_code == 422


async def test_only_project_wide_message_can_convert_once(team, session):
    import asyncio

    async def message(room_type, roles, project=None):
        room = ChatRoom(project_id=(project or team.p).id, type=room_type)
        session.add(room)
        await session.flush()
        for role in roles:
            session.add(ChatRoomMember(chat_room_id=room.id, member_id=team.members[role].id))
        msg = ChatMessage(chat_room_id=room.id, sender_id=team.members["lead"].id, content="decide")
        session.add(msg)
        await session.commit()
        return msg

    async def convert(msg):
        return await team.call("lead", "POST", path=team.base, json=new_work(team, source_message_id=str(msg.id)))

    all_roles = ["author", "lead", "worker", "peer"]
    for msg in (await message(ChatRoomType.DIRECT, ["lead", "author"]),
                await message(ChatRoomType.GROUP, ["lead", "author"]),
                await message(ChatRoomType.GROUP, all_roles, team.other)):
        assert (await convert(msg)).status_code == 404
    msg = await message(ChatRoomType.GROUP, all_roles)
    first, second = await asyncio.gather(convert(msg), convert(msg))
    result = first.json()["data"]
    assert result["source_message_id"] == str(msg.id)
    assert result["id"] == second.json()["data"]["id"]
    assert (await team.call("lead", "DELETE", path=team.base + "/" + result["id"])).status_code == 200
    assert (await convert(msg)).status_code == 409


async def event(team, actor, kind, body="check", **extra):
    return await team.call(actor, "POST", "/activity", json=dict(kind=kind, body=body, **extra))


async def test_project_activity_preserves_versions_and_safe_links(team):
    assert (await team.call("peer", suffix="/activity")).json()["data"] == {
        "events": [], "checklist": [], "review_request_id": None,
    }
    assert (await team.call("outsider", suffix="/activity")).status_code == 403
    assert (await event(team, "peer", "result")).status_code == 403
    assert (await event(team, "worker", "result", url="javascript:alert(0)")).status_code == 422
    assert (await event(team, "worker", "comment", " ")).status_code == 422
    assert (await event(team, "worker", "comment", "x" * 4001)).status_code == 422
    for kind, role in (("result", "worker"), ("comment", "peer"), ("result", "author")):
        assert (await event(team, role, kind, url="https://example.org/doc")).is_success
    events = (await team.call("lead", suffix="/activity")).json()["data"]["events"]
    assert [(e["kind"], e.get("version")) for e in events] == [("result", 1), ("comment", None), ("result", 2)]
    assert events[0]["actor_id"] == team.ids["worker"] and events[0]["url"] == "https://example.org/doc"
    assert (await team.call("author")).json()["data"]["comment_count"] == 1


@pytest.mark.parametrize("editor", ["author", "worker"])
async def test_nonfinal_stage_controls_keep_the_pending_review_and_its_material(team, editor):
    result = await event(team, "worker", "result", "current material", url="https://example.org/result")
    assert result.is_success
    response = await event(team, "worker", "request", reviewer_id=team.ids["peer"])
    assert response.is_success, response.text
    request = response.json()["data"]
    for unrelated_role in ("peer", "outsider"):
        assert (await team.call(unrelated_role, "PATCH", json={"state": "doing"})).status_code == 403
    for state in ("doing", "planned", "doing"):
        moved = await team.call(editor, "PATCH", json={"state": state})
        assert moved.is_success, moved.text
        item = moved.json()["data"]
        assert (item["state"], item["review_status"], item["reviewer_id"]) == (state, "requested", team.ids["peer"])
        activity = (await team.call("peer", suffix="/activity")).json()["data"]
        assert activity["review_request_id"] == request["id"]
        assert next(row for row in activity["events"] if row["id"] == request["id"]) == request
    assert (await team.call(editor, "PATCH", json={"state": "done"})).status_code == 409
    assert (await event(team, "peer", "approve", "", review_request_id=request["id"])).is_success
    assert (await team.call(editor, "PATCH", json={"state": "done"})).is_success


async def test_review_is_scoped_notified_and_gates_completion(team, session):
    peer = team.ids["peer"]
    async def complete(role):
        return await team.call(role, "PATCH", json={"state": "done"})

    assert (await event(team, "worker", "result", "v1")).is_success
    assert (await event(team, "peer", "request", reviewer_id=team.ids["worker"])).status_code == 403
    for invalid in (team.ids["worker"], team.ids["outsider"]):
        assert (await event(team, "worker", "request", reviewer_id=invalid)).status_code == 400
    assert (await complete("worker")).is_success
    request = (await event(team, "worker", "request", "please", reviewer_id=peer)).json()["data"]
    decision = {"review_request_id": request["id"]}
    pending = (await team.call("author")).json()["data"]
    assert (pending["review_status"], pending["reviewer_id"], pending["state"]) == ("requested", peer, "doing")
    outbox = await session.scalars(select(OutboxEvent).where(
        OutboxEvent.payload["target_id"].astext == str(team.task.id)))
    notices = [e.payload for e in outbox if e.payload["recipient_ids"] == [peer]]
    assert len(notices) == 1 and notices[0]["action_type"] == "review_requested"
    assert notices[0]["detail"] and "please" not in notices[0]["detail"]
    assert (await event(team, "author", "approve", **decision)).status_code == 403
    assert (await complete("author")).status_code == 409
    assert (await event(team, "peer", "changes", **decision)).json()["data"]["version"] == 1
    assert (await complete("worker")).status_code == 409
    assert (await event(team, "peer", "approve", **decision)).status_code == 409
    assert (await event(team, "worker", "result", "v2")).is_success
    request = (await event(team, "worker", "request", reviewer_id=peer)).json()["data"]
    assert request["version"] == 2
    assert (await event(team, "peer", "approve", "", review_request_id=request["id"])).json()["data"]["version"] == 2
    assert (await complete("worker")).is_success
    assert (await team.call("author")).json()["data"]["review_status"] == "approved"
    assert (await event(team, "worker", "result", "v3")).is_success
    assert (await complete("worker")).status_code == 409
    stats = (await team.call("lead", path=team.base + "/stats")).json()["data"]
    assert stats["done"] == 0


async def test_decision_rejects_superseded_request_for_same_reviewer_and_version(team):
    peer = team.ids["peer"]
    empty = await event(team, "worker", "request", "instructions without a result", reviewer_id=peer)
    assert empty.status_code == 409 and empty.json()["code"] == "REVIEW_RESULT_REQUIRED"
    assert (await event(team, "worker", "result", "v1")).is_success
    first = (await event(team, "worker", "request", "first", reviewer_id=peer)).json()["data"]
    assert (await team.call("peer", suffix="/activity")).json()["data"]["review_request_id"] == first["id"]
    latest = (await event(team, "worker", "request", "second", reviewer_id=peer)).json()["data"]
    assert first["id"] != latest["id"] and first["version"] == latest["version"] == 1
    assert (await event(team, "peer", "approve")).status_code == 422
    for kind in ("approve", "changes"):
        stale = await event(team, "peer", kind, review_request_id=first["id"])
        assert stale.status_code == 409
        assert stale.json()["code"] == "STALE_REVIEW_REQUEST"

    activity = (await team.call("peer", suffix="/activity")).json()["data"]
    assert activity["review_request_id"] == latest["id"]
    assert [row["kind"] for row in activity["events"]] == ["result", "request", "request"]
    assert (await team.call("peer")).json()["data"]["review_status"] == "requested"
    approved = await event(team, "peer", "approve", "", review_request_id=latest["id"])
    assert approved.json()["data"]["version"] == latest["version"]
    assert (await event(team, "worker", "result", "v2")).is_success
    activity = (await team.call("peer", suffix="/activity")).json()["data"]
    assert activity["review_request_id"] is None
    assert [row["version"] for row in activity["events"] if row["kind"] == "approve"] == [1]


@pytest.mark.parametrize("editor", ["author", "worker"])
async def test_contributor_manages_checklist_without_bypassing_review(team, editor):
    async def save(role, *items):
        return await team.call(role, "PUT", "/checklist", json={"items": list(items)})

    a = {"text": "draft", "done": False}
    b = {"text": "publish", "done": False}
    assert (await save(editor, dict(a, text="  "))).status_code == 422
    assert (await save(editor, *([a] * 101))).status_code == 422
    assert (await save(editor, a)).is_success
    assert (await save(editor, a, b)).is_success
    for role in ("peer", "lead", "outsider"):
        assert (await save(role, a, b)).status_code == 403
    assert (await event(team, "worker", "result", "검토할 결과")).is_success
    assert (await event(team, "worker", "request", reviewer_id=team.ids["peer"])).is_success
    before = (await team.call("worker", suffix="/activity")).json()["data"]["checklist"]
    assert (await save(editor, dict(a, done=True), b)).is_success
    after = (await team.call("worker", suffix="/activity")).json()["data"]["checklist"]
    assert after[0] == dict(before[0], done=True) and before[1] == after[1]
    summary = (await team.call("peer")).json()["data"]
    assert summary["checklist_done"] == 1 and summary["checklist_total"] == 2
    assert summary["review_status"] == "changes"
    assert (await team.call(editor, "PATCH", json={"state": "done"})).status_code == 409
    renamed = {"text": "revised draft", "done": True}
    assert (await save(editor, renamed, b)).is_success
    assert (await save(editor, renamed)).is_success
    final = (await team.call("peer", suffix="/activity")).json()["data"]["checklist"]
    assert len(final) == 1 and final[0].items() >= renamed.items()
    assert (await save(editor)).is_success
    summary = (await team.call("peer")).json()["data"]
    assert summary["checklist_done"] == summary["checklist_total"] == 0


async def test_stale_checklist_edit_cannot_undo_another_contributors_toggle(team):
    path = "/checklist"
    a = {"text": "draft", "done": False}
    initial = await team.call("worker", "PUT", path, json={"items": [a]})
    snapshot = initial.json()["data"]
    checked = await team.call("author", "PUT", path, json={"items": [dict(a, done=True)]})
    stale = await team.call("worker", "PUT", path, json={"expected_items": snapshot, "items": [dict(a, text="new")]})
    assert stale.status_code == 409 and stale.json()["code"] == "STALE_CHECKLIST"
    current = (await team.call("worker", suffix="/activity")).json()["data"]["checklist"]
    assert current == checked.json()["data"]
    retry = await team.call("worker", "PUT", path, json={
        "expected_items": current, "items": [{"text": "new", "done": True}],
    })
    assert retry.is_success and retry.json()["data"][0]["done"]


async def test_handover_only_to_current_leader_after_departure(team, session):
    async def claim(role):
        return await team.call(role, "POST", "/handover")

    assert (await claim("lead")).status_code == 409
    await session.delete(await session.get(ProjectMember, (team.p.id, team.task.author_id)))
    await session.commit()
    assert (await claim("worker")).status_code == 403
    assert (await team.call("author")).status_code == 403
    assert (await claim("lead")).json()["data"]["author_id"] == team.ids["lead"]
    assert (await team.call("lead", "PATCH", json={"title": "new"})).is_success
    assert (await claim("lead")).status_code == 409


def tiny_png():
    import struct
    import zlib

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(4))) + chunk(b"IEND", b""))


def blank_pdf(extra=b""):
    pdf = b"%PDF-1.4\n"
    entries = [b"0000000000 65535 f \n"]
    for i, obj in enumerate([b"/Type /Catalog /Pages 2 0 R " + extra,
                             b"/Type /Pages /Count 1 /Kids [3 0 R]",
                             b"/Type /Page /Parent 2 0 R /MediaBox [0 0 72 72]"], 1):
        entries.append(b"%010d 00000 n \n" % len(pdf))
        pdf += b"%d 0 obj\n<<" % i + obj + b">>\nendobj\n"
    return (pdf + b"xref\n0 4\n" + b"".join(entries) + b"trailer\n<</Root 1 0 R /Size 4>>\n"
            + b"startxref\n%d\n%%%%EOF\n" % len(pdf))


async def test_private_attachment_storage_and_latest_image_preview(team):
    async def upload(name, content, mime, role="worker"):
        return await team.call(role, "POST", "/attachments", files={"file": (name, content, mime)})

    png = tiny_png()
    assert (await upload("pic.png", png, "image/png", "peer")).status_code == 403
    for name, content, mime in (("a.svg", b"<svg/>", "image/svg+xml"), ("a.png", b"<svg/>", "image/png"),
                                ("a.png", png + b"<script>", "image/png"), ("a.jpg", png, "image/jpeg"),
                                ("a.pdf", blank_pdf(b"/J#53 (evil)"), "application/pdf"),
                                ("a.pdf", blank_pdf(b"/OpenAction 4 0 R"), "application/pdf")):
        assert (await upload(name, content, mime)).status_code == 415
    assert (await upload("a.png", bytes(10 * 1024 * 1024 + 1), "image/png")).status_code == 413
    for name in ("one.png", "표지.png"):
        image = (await upload(name, png, "image/png")).json()["data"]
    doc = (await upload("report.pdf", blank_pdf(), "application/pdf")).json()["data"]
    activity = (await team.call("peer", suffix="/activity")).json()["data"]
    assert [e["kind"] for e in activity["events"]] == ["attachment"] * 3
    summary = (await team.call("author")).json()["data"]
    assert summary["attachment_count"] == 3 and summary["preview_id"] == image["attachment_id"]
    suffix = "/attachments/" + image["attachment_id"]
    download = await team.call("peer", suffix=suffix)
    assert download.content == png and "no-store" in download.headers["cache-control"]
    assert download.headers["x-content-type-options"] == "nosniff"
    assert (await team.call("outsider", suffix=suffix)).status_code == 403
    other = (await team.call("author", "POST", path=team.base, json=new_work(team))).json()["data"]
    assert (await team.call("author", path=team.base + "/" + other["id"] + suffix)).status_code == 404
    pdf = await team.call("author", suffix="/attachments/" + doc["attachment_id"])
    assert pdf.content == blank_pdf() and pdf.headers["content-disposition"].startswith("attachment")
    assert (await team.call("author", "DELETE")).is_success
    assert (await team.call("peer", suffix=suffix)).status_code == 404
    assert (await team.call("author", "DELETE", "?hard=true")).is_success


async def test_additive_migration_preserves_legacy_work_and_roundtrips(engine):
    import runpy
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect, text

    path = Path(__file__).parents[2] / "alembic/versions/71c0a1100001_studio_work.py"
    assert path.is_file()
    revision = runpy.run_path(str(path))
    assert (revision["revision"], revision["down_revision"]) == ("71c0a1100001", "5489d898de06")

    def check(conn):
        schema = "migration_" + uuid4().hex
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        conn.execute(text(f"SET LOCAL search_path = {schema}"))
        conn.execute(text("CREATE TABLE works (id uuid PRIMARY KEY, project_id uuid, author_id uuid)"))
        conn.execute(text("CREATE TABLE work_assignees (member_id uuid, work_id uuid)"))
        conn.execute(text("INSERT INTO works(id) VALUES (:id)"), {"id": uuid4()})
        with Operations.context(MigrationContext.configure(conn)):
            revision["upgrade"]()
            assert conn.execute(text("SELECT all_day, review_status, attachment_count FROM works")).one() == (
                False, "none", 0)
            for table in ("work_events", "work_checklists", "work_attachments"):
                assert inspect(conn).has_table(table, schema=schema)
            revision["downgrade"]()
            assert conn.scalar(text("SELECT count(*) FROM works")) == 1

    async with engine.connect() as conn:
        await conn.run_sync(check)
        await conn.rollback()


async def test_inactive_assignments_have_no_write_permission(team, session):
    assignment = await session.get(WorkAssignee, (team.task.id, team.members["worker"].id))
    assignment.is_deleted = True
    await session.commit()
    assert (await team.call("worker", "PATCH", json={"title": "changed"})).status_code == 403
    assert (await team.call("worker", "PUT", "/checklist", json={"items": []})).status_code == 403
    assert (await team.call("worker", "PATCH", json={"state": "done"})).status_code == 403
    assert (await event(team, "worker", "result")).status_code == 403
    assert (await team.call("author")).json()["data"]["assignee_ids"] == []
    assert (await team.call("author", "DELETE")).is_success
    assert (await team.call("author", "DELETE", "?hard=true")).is_success


async def test_status_notification_does_not_expose_work_to_departed_author(team, session):
    await session.delete(await session.get(ProjectMember, (team.p.id, team.task.author_id)))
    await session.commit()
    assert (await team.call("worker", "PATCH", json={"state": "doing"})).is_success
    notice = await session.scalar(select(OutboxEvent).where(
        OutboxEvent.payload["target_id"].astext == str(team.task.id)))
    assert notice is None


async def test_assignment_and_status_notifications_exclude_the_actor(team, session):
    author, worker, peer = (team.ids[role] for role in ("author", "worker", "peer"))
    created = await team.call("author", "POST", path=team.base, json=new_work(
        team, assignee_ids=[author, worker]))
    assert created.status_code == 201, created.text
    work_id = created.json()["data"]["id"]
    path = f"{team.base}/{work_id}"
    assert (await team.call("worker", "PATCH", path=path, json={"state": "doing"})).is_success
    assert (await team.call("author", "PATCH", path=path, json={"assignee_ids": [worker]})).is_success
    assigned = await team.call("author", "PATCH", path=path, json={"assignee_ids": [author, worker, peer]})
    assert set(assigned.json()["data"]["assignee_ids"]) == {author, worker, peer}
    payloads = (await session.scalars(select(OutboxEvent.payload).where(
        OutboxEvent.payload["target_id"].astext == work_id
    ).order_by(OutboxEvent.created_at))).all()
    assert [(p["event_type"], p["recipient_ids"]) for p in payloads] == [
        ("work_assigned", [worker]), ("work_status_changed", [author]), ("work_assigned", [peer]),
    ]


async def test_explicit_timed_fields_without_offset_use_kst(team):
    response = await team.call("author", "POST", path=team.base, json=new_work(
        team, all_day=False, start_date="2026-12-13T09:00:00", end_date="2026-12-13T18:00:00"))
    created = response.json()["data"]
    assert created["start_date"].startswith("2026-12-13T00:00:00")
    path = team.base + "/" + created["id"]
    edited = await team.call("author", "PATCH", path=path, json={"all_day": False, "end_date": "2026-12-13T19:00:00"})
    assert edited.json()["data"]["end_date"].startswith("2026-12-13T10:00:00")
    assert (await team.call("author", "PATCH", path=path, json={"all_day": True})).is_success
    late = await team.call("author", "PATCH", path=path, json={"end_date": "2026-12-13T23:00:00"})
    assert late.json()["data"]["end_date"].startswith("2026-12-13T14:59:59")


async def test_invalid_calendar_extremes_and_keyword_cannot_break_work_queries(team):
    invalid = new_work(team, all_day=True, start_date="0001-01-01")
    assert (await team.call("author", "POST", path=team.base, json=invalid)).status_code == 422
    for query in ("due_after=0001-01-01", "keyword=%00"):
        assert (await team.call("author", path="/work/me?" + query)).status_code == 422


async def test_personal_all_includes_pending_reviews_only_for_current_members(team, session):
    async def inbox(query="?relation=all"):
        return (await team.call("peer", path="/work/me" + query)).json()["data"]

    peer = team.ids["peer"]
    assert (await inbox())["total"] == 0
    assert (await event(team, "worker", "result", "검토할 결과")).is_success
    request = (await event(team, "author", "request", reviewer_id=peer)).json()["data"]
    pending = await inbox("?relation=all&states=planned&size=1")
    assert pending["total"] == 1
    assert pending["items"][0]["id"] == str(team.task.id)
    assert pending["items"][0]["review_status"] == "requested"
    assert (await inbox(""))["total"] == 0
    assert (await inbox("?relation=assigned"))["total"] == 0
    assert (await event(team, "peer", "changes", review_request_id=request["id"])).is_success
    assert (await inbox())["total"] == 0
    request = (await event(team, "worker", "request", reviewer_id=peer)).json()["data"]
    assert (await event(team, "peer", "approve", review_request_id=request["id"])).is_success
    assert (await inbox())["total"] == 0
    assert (await event(team, "worker", "request", reviewer_id=peer)).is_success
    await session.delete(await session.get(ProjectMember, (team.p.id, team.members["peer"].id)))
    await session.commit()
    assert (await inbox())["total"] == 0
