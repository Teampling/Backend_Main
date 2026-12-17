import asyncio
import runpy
import zlib
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import event
from sqlmodel import select

from app.modules.member.dependencies import get_member_service
from app.modules.project.models import ProjectCover, ProjectMember
from app.modules.project.router import router
from app.modules.work.models import Work
from tests.project.test_studio_project import team

pytestmark = pytest.mark.asyncio


async def test_cover_migration_preserves_themes_and_cascades_on_project_delete(session):
    path = Path(__file__).parents[2] / "alembic/versions/71c0a1100012_project_covers.py"
    assert path.exists()
    migration = runpy.run_path(str(path))
    assert migration["down_revision"] == "71c0a1100011" and migration["revision"] == "71c0a1100012"

    def migrate(conn):
        schema = "cover_migration_" + uuid4().hex
        sql = conn.exec_driver_sql
        sql(f"CREATE SCHEMA {schema}")
        sql(f"SET LOCAL search_path = {schema}")
        sql("CREATE TABLE projects (id uuid PRIMARY KEY, banner text)")
        sql("INSERT INTO projects VALUES (gen_random_uuid(), 'fold')")
        with Operations.context(MigrationContext.configure(conn)):
            migration["upgrade"]()
            legacy = sql("SELECT banner, c.id FROM projects p LEFT JOIN project_covers c ON p.id=c.project_id")
            assert legacy.one() == ("fold", None)
            sql("INSERT INTO projects VALUES (gen_random_uuid(), 'wave')")
            sql("INSERT INTO project_covers (project_id, id, data) SELECT id, gen_random_uuid(), 'jpeg' FROM projects")
            sql("DELETE FROM projects WHERE banner = 'wave'")
            assert sql("SELECT data FROM project_covers").one() == (b"jpeg",)
            migration["downgrade"]()
            assert sql("SELECT banner FROM projects").one() == ("fold",)

    await (await session.connection()).run_sync(migrate)


def upload(fmt="PNG", color="red", size=(40, 20)):
    stream = BytesIO()
    Image.new("RGB", size, color).save(stream, format=fmt)
    return {"file": (f"cover.{fmt.lower()}", stream.getvalue(), f"image/{fmt.lower()}")}


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
async def test_leader_upload_serves_a_private_bounded_render(team, fmt):
    url = team.path + "/cover"
    files = upload(fmt, size=(3200, 800))
    response = await team.client.put(url, files=files)
    assert response.status_code == 200, response.text
    assert UUID(response.json()["data"]["cover_id"])
    image = await team.client.get(url)
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/jpeg"
    assert image.headers["cache-control"] == "private, no-store"
    assert image.headers["x-content-type-options"] == "nosniff"
    assert image.content != files["file"][1] and len(image.content) <= 1024 * 1024
    with Image.open(BytesIO(image.content)) as rendered:
        assert rendered.format == "JPEG" and rendered.size == (1600, 400)
        pixel = rendered.getpixel((0, 0))
        assert isinstance(pixel, tuple) and pixel[0] > 245


async def test_only_members_see_cover_id_and_project_queries_never_load_bytes(team, session, engine):
    assert team.created["cover_id"] is None and team.created["banner"] == "fold"
    session.add(ProjectMember(project_id=team.id, member_id=team.peer.id))
    await session.commit()
    saved = await team.client.put(team.path + "/cover", files=upload())
    cover_id = saved.json()["data"]["cover_id"]
    assert await session.scalar(select(Work.id).where(Work.project_id == team.id)) is None
    queries = []

    def capture(conn, cursor, statement, *args):
        if "project_covers" in statement:
            queries.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        for actor in (team.leader, team.peer):
            team.actor = actor
            for url in ("/project/me", "/project", team.path):
                data = (await team.client.get(url)).json()["data"]
                item = data if url == team.path else next(p for p in data["items"] if p["id"] == str(team.id))
                assert item["cover_id"] == cover_id and item["banner"] == "fold"
        for actor in (team.outsider, None):
            team.actor = actor
            assert (await team.client.get(team.path)).json()["data"]["cover_id"] is None
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert queries and all("project_covers.data" not in query for query in queries)


async def test_replacements_are_serialized_and_rotate_a_single_cover(team, session):
    url = team.path + "/cover"
    original = (await team.client.put(url, files=upload())).json()["data"]["cover_id"]
    first = (await team.client.get(url)).content
    results = await asyncio.gather(*(
        team.client.put(url, files=upload(color=color)) for color in ("blue", "green")
    ))
    assert all(response.status_code == 200 for response in results)
    ids = {response.json()["data"]["cover_id"] for response in results}
    assert len(ids) == 2 and original not in ids
    [saved] = (await session.scalars(select(ProjectCover).where(ProjectCover.project_id == team.id))).all()
    assert str(saved.id) in ids
    assert (await team.client.get(url)).content == saved.data != first
    assert (await team.client.get(team.path)).json()["data"]["cover_id"] == str(saved.id)


async def test_only_leader_can_reset_to_the_saved_theme(team, session):
    url = team.path + "/cover"
    assert (await team.client.get(url)).status_code == 404
    assert (await team.client.put(url, files=upload())).status_code == 200
    session.add(ProjectMember(project_id=team.id, member_id=team.peer.id))
    await session.commit()
    for actor, readable in ((team.outsider, 403), (team.peer, 200)):
        team.actor = actor
        assert (await team.client.get(url)).status_code == readable
        assert (await team.client.put(url, files=upload())).status_code == 403
        assert (await team.client.delete(url)).status_code == 403
    assert (await team.client.delete(team.path + "/leave")).status_code == 200
    assert (await team.client.get(url)).status_code == 403
    team.actor = team.leader
    assert (await team.client.get(url)).status_code == 200
    for _ in range(2):
        result = await team.client.delete(url)
        assert result.status_code == 200 and result.json()["data"]["cover_id"] is None
    assert (await team.client.get(url)).status_code == 404
    assert await session.get(ProjectCover, team.id) is None
    project = (await team.client.get(team.path)).json()["data"]
    assert project["banner"] == "fold" and project["cover_id"] is None


async def test_invalid_uploads_never_replace_the_previous_cover(team):
    url = team.path + "/cover"
    png = upload()["file"][1]
    # An ancillary chunk brings the file exactly to the limit; never serve it back.
    padding = b"a" * (10 * 1024 * 1024 - len(png) - 12)
    extra = b"paDd" + padding
    full = png[:-12] + len(padding).to_bytes(4) + extra + zlib.crc32(extra).to_bytes(4) + png[-12:]
    response = await team.client.put(url, files={"file": ("full.png", full, "image/png")})
    assert response.status_code == 200
    saved = response.json()["data"]["cover_id"]
    original = (await team.client.get(url)).content
    assert b"paDd" not in original
    # Keep the chunk checksum valid, but corrupt the compressed pixels.
    start = png.index(b"IDAT")
    end = start + 4 + int.from_bytes(png[start - 4:start])
    chunk = b"IDAT" + b"!" * (end - start - 4)
    corrupt = png[:start] + chunk + zlib.crc32(chunk).to_bytes(4) + png[end + 4:]
    for filename, data, mime in (
        ("cover.png", corrupt, "image/png"),
        ("cover.png", b"not an image", "image/png"),
        ("cover.jpg", png, "image/jpeg"),
        ("cover.jpg", png, "image/png"),
        ("cover.svg", b"<svg/>", "image/svg+xml"),
        ("cover.pdf", b"%PDF-1.4\n/Catalog /Page endobj startxref %%EOF", "application/pdf"),
        upload(size=(16385, 1))["file"],
    ):
        response = await team.client.put(url, files={"file": (filename, data, mime)})
        assert response.status_code == 415 and "PDF" not in response.text
    too_large = ("cover.png", full + b"x", "image/png")
    assert (await team.client.put(url, files={"file": too_large})).status_code == 413
    assert (await team.client.put(url, files={"other": upload()["file"]})).status_code == 400
    assert (await team.client.get(url)).content == original
    assert (await team.client.get(team.path)).json()["data"]["cover_id"] == saved


async def test_deleted_project_hides_cover_until_restored(team):
    url = team.path + "/cover"
    saved = (await team.client.put(url, files=upload())).json()["data"]["cover_id"]
    assert (await team.client.delete(team.path)).status_code == 200
    assert (await team.client.get(url)).status_code == 404
    assert (await team.client.put(url, files=upload())).status_code == 404
    assert (await team.client.delete(url)).status_code == 404
    deleted = await team.client.get(team.path, params={"include_deleted": True})
    assert deleted.json()["data"]["cover_id"] is None
    restored = await team.client.post(team.path + "/restore")
    assert restored.json()["data"]["cover_id"] == saved
    assert (await team.client.get(url)).status_code == 200


async def test_cover_routes_require_authentication():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_member_service] = lambda: None  # No storage client needed for missing bearer token.
    url = f"/project/{uuid4()}/cover"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for method in ("GET", "PUT", "DELETE"):
            assert (await client.request(method, url)).status_code == 401


async def test_leadership_transfer_during_upload_revokes_the_write(team, session):
    session.add(ProjectMember(project_id=team.id, member_id=team.peer.id))
    await session.commit()
    url = team.path + "/cover"
    original = (await team.client.put(url, files=upload())).json()["data"]["cover_id"]
    request = team.client.build_request("PUT", url, files=upload(color="blue"))
    body = await request.aread()

    async def streaming_upload():
        yield body[:32]
        transfer = await asyncio.wait_for(team.client.patch(
            team.path + "/leader", json={"member_id": str(team.peer.id)},
        ), timeout=5)
        assert transfer.status_code == 200
        yield body[32:]

    response = await team.client.put(url, content=streaming_upload(), headers=request.headers)
    assert response.status_code == 403
    assert (await team.client.delete(url)).status_code == 403
    team.actor = team.peer
    assert (await team.client.get(team.path)).json()["data"]["cover_id"] == original
    assert (await team.client.delete(url)).status_code == 200
