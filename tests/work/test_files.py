import pytest
from fastapi import FastAPI
from sqlmodel import col, select

from app.modules.notification.models import OutboxEvent
from app.modules.work.models import WorkAttachment, WorkEvent
from app.modules.work.router import project_work_files_router, project_work_router
from tests.work.test_collaboration import event, new_work, team, tiny_png

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def mount_file_routes(monkeypatch):
    include = FastAPI.include_router

    def include_with_files(app, router, *args, **kwargs):
        include(app, router, *args, **kwargs)
        if router is project_work_router:
            include(app, project_work_files_router)

    monkeypatch.setattr(FastAPI, "include_router", include_with_files)


async def test_legacy_files_are_private_and_have_bounded_thumbnails(team, session):
    legacy = WorkAttachment(work_id=team.task.id, data=tiny_png())
    session.add(legacy)
    session.add(WorkEvent(work_id=team.task.id, actor_id=team.task.author_id, kind="attachment", body="",
                          attachment_id=legacy.id, filename="기존.png", content_type="image/png"))
    await session.commit()

    path = f"/project/{team.p.id}/work-files"
    suffix = f"/attachments/{legacy.id}/thumbnail"
    assert (await team.call("outsider", path=path)).status_code == 403
    assert (await team.call("outsider", suffix=suffix)).status_code == 403
    assert (await team.call("peer", path=f"/project/{team.other.id}/work-files")).status_code == 403
    files = await team.call("peer", path=path)
    assert files.status_code == 200
    assert files.json()["data"] == [{
        "work_id": str(team.task.id), "attachment_id": str(legacy.id), "filename": "기존.png",
        "content_type": "image/png", "size_bytes": len(tiny_png()), "version": None,
        "created_at": files.json()["data"][0]["created_at"], "approved": False, "latest": True,
    }]
    response = await team.call("peer", suffix=suffix)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content.startswith(b"\xff\xd8") and len(response.content) <= 120_000
    other = (await team.call("author", "POST", path=team.base, json=new_work(team))).json()["data"]
    assert (await team.call("peer", path=f"{team.base}/{other['id']}", suffix=suffix)).status_code == 404
    assert (await team.call("author", "DELETE")).is_success
    assert (await team.call("peer", suffix=suffix)).status_code == 404
    assert (await team.call("peer", path=path)).json()["data"] == []


async def test_file_library_tracks_the_approved_binding_and_review_notifications(team, session):
    async def upload(name):
        response = await team.call("worker", "POST", "/attachments",
                                   files={"file": (name, tiny_png(), "image/png")})
        assert response.is_success, response.text
        return response.json()["data"]["attachment_id"]

    async def files():
        response = await team.call("peer", path=f"/project/{team.p.id}/work-files")
        assert response.is_success, response.text
        return [(row["attachment_id"], row["version"], row["latest"], row["approved"])
                for row in response.json()["data"]]

    first = await upload("first.png")
    assert (await event(team, "worker", "result")).is_success
    reviewer = team.ids["peer"]
    old = (await event(team, "worker", "request", reviewer_id=reviewer)).json()["data"]
    assert old["version"] == 1
    assert (await event(team, "peer", "approve", review_request_id=old["id"])).is_success
    assert await files() == [(first, 1, True, True)]
    second = await upload("second.png")
    assert await files() == [(second, 1, True, False), (first, 1, False, False)]
    assert (await event(team, "worker", "result")).is_success
    current = (await event(team, "worker", "request", reviewer_id=reviewer)).json()["data"]
    assert current["version"] == 2
    assert (await event(team, "peer", "approve", review_request_id=old["id"])).status_code == 409
    assert (await event(team, "peer", "approve", review_request_id=current["id"])).is_success
    assert await files() == [(second, 2, True, True), (first, 1, False, False)]
    payload = col(OutboxEvent.payload)
    requests = await session.scalars(select(payload).where(
        payload["target_id"].astext == str(team.task.id),
        payload["action_type"].astext == "review_requested",
    ).order_by(col(OutboxEvent.created_at)))
    assert [(p["title"], p["detail"], p["recipient_ids"]) for p in requests] == [
        ("draft", "작업 결과를 검토해 주세요.", [reviewer]),
        ("draft", "작업 결과를 다시 검토해 주세요.", [reviewer]),
    ]


async def test_work_numbers_are_unique_and_stable(team):
    first = (await team.call("peer")).json()["data"]
    second = (await team.call("author", "POST", path=team.base, json=new_work(team))).json()["data"]
    assert first["work_number"] > 0
    assert second["work_number"] > first["work_number"]
    changed = (await team.call("author", "PATCH", json={"title": "new"})).json()["data"]
    assert changed["work_number"] == first["work_number"]


async def test_upload_accepts_valid_image_up_to_ten_mib(team):
    import struct
    import zlib

    image = tiny_png()
    padding = b"a" * (10 * 1024 * 1024 - len(image) - 12)
    chunk = b"paDd" + padding
    image = image[:-12] + struct.pack(">I", len(padding)) + chunk + struct.pack(">I", zlib.crc32(chunk)) + image[-12:]

    uploaded = await team.call("worker", "POST", "/attachments", files={"file": ("large.png", image, "image/png")})
    assert uploaded.is_success, uploaded.text
    attachment_id = uploaded.json()["data"]["attachment_id"]
    preview = await team.call("peer", suffix=f"/attachments/{attachment_id}/thumbnail")
    assert preview.status_code == 200 and len(preview.content) <= 120_000
    over_limit = await team.call(
        "worker", "POST", "/attachments", files={"file": ("large.png", image + b"x", "image/png")},
    )
    assert over_limit.status_code == 413


async def test_files_migration_assigns_numbers_to_existing_rows(engine):
    import runpy
    from pathlib import Path
    from uuid import uuid4

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    revision = runpy.run_path(str(Path(__file__).parents[2] / "alembic/versions/71c0a1100008_files.py"))

    def migrate(conn):
        schema = "files_migration_" + uuid4().hex
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        conn.execute(text(f"SET LOCAL search_path = {schema}"))
        conn.execute(text("CREATE TABLE works (id integer PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE work_attachments (id integer PRIMARY KEY, data bytea NOT NULL)"))
        conn.execute(text("INSERT INTO works (id) VALUES (1), (2)"))
        conn.execute(text("INSERT INTO work_attachments VALUES (1, decode('8950', 'hex'))"))
        with Operations.context(MigrationContext.configure(conn)):
            revision["upgrade"]()
            existing = conn.scalars(text("SELECT work_number FROM works")).all()
            inserted = conn.scalar(text("INSERT INTO works (id) VALUES (3) RETURNING work_number"))
            assert len({*existing, inserted}) == 3 and min(*existing, inserted) > 0
            assert conn.execute(text("SELECT data, thumbnail FROM work_attachments")).one() == (b"\x89P", None)
            revision["downgrade"]()
            assert conn.scalar(text("SELECT count(*) FROM works")) == 3

    async with engine.connect() as connection:
        await connection.run_sync(migrate)
        await connection.rollback()
