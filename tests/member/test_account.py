import asyncio
import runpy
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.database import get_session
from app.core.exception_handler import register_exception_handlers
from app.core.security import create_access_token, password_hash
from app.modules.favorite.models import Favorite  # noqa: F401 - SQLModel relationships
from app.modules.member.models import Member
from app.modules.member.router import router
from app.modules.notice.models import Notice  # noqa: F401
from app.modules.resource.models import Resource  # noqa: F401
from app.modules.work.models import Work  # noqa: F401
from app.shared.enums import MemberRole

pytestmark = pytest.mark.asyncio
SETTINGS = "/api/members/me/settings"
DEFAULTS = {"hidden_categories": [], "unread_only": False, "version": 0}


def auth(member):
    return {"Authorization": "Bearer " + create_access_token(str(member.id))}


@pytest_asyncio.fixture
async def member(session):
    member = Member(email=f"{uuid4()}@example.org")
    session.add(member)
    await session.commit()
    return member


@pytest_asyncio.fixture
async def admin(session):
    admin = Member(email=f"{uuid4()}@example.org", role=MemberRole.ADMIN)
    session.add(admin)
    await session.commit()
    return admin


@pytest_asyncio.fixture
async def client(engine):
    sessions = async_sessionmaker(engine, autoflush=False)

    async def database():
        async with sessions() as session:
            yield session

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_session] = database
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver") as client:
        yield client


async def test_settings_are_private_and_default_to_all_visible(member, client):
    assert (await client.get(SETTINGS)).status_code == 401
    response = await client.get(SETTINGS, headers=auth(member))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json()["data"] == DEFAULTS
    profile = await client.get(f"/api/members/{member.id}")
    assert profile.status_code == 200
    assert not {"hidden_categories", "unread_only", "settings_version", "session_version"} & profile.json()["data"].keys()


@pytest.mark.parametrize("env", ["test", "production"])
async def test_withdraw_only_expires_cookie_after_success(member, client, monkeypatch, env):
    monkeypatch.setattr(settings, "APP_ENV", env)
    client.cookies.set("refresh_token", "old", domain="testserver.local", path="/api/members")
    for path, status in [(str(uuid4()), 403), (f"{member.id}?hard=true", 400)]:
        denied = await client.delete(f"/api/members/{path}", headers=auth(member))
        assert denied.status_code == status
        assert "set-cookie" not in denied.headers
        assert client.cookies.get("refresh_token") == "old"

    response = await client.delete(f"/api/members/{member.id}", headers=auth(member))
    assert response.status_code == 200
    assert response.json()["code"] == "MEMBER_DELETED"
    assert response.json()["data"] is None
    cookie = response.headers.get("set-cookie", "")
    assert cookie.startswith('refresh_token=""')
    assert "Path=/api/members" in cookie and "Max-Age=0" in cookie
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert ("Secure" in cookie) == (env == "production")
    assert client.cookies.get("refresh_token") is None


async def test_withdraw_revokes_access_and_refresh_even_after_restore(member, admin, client, session):
    credentials = {"username": member.email, "password": "local-test-password"}
    member.hashed_password = password_hash(credentials["password"])
    await session.commit()

    async def login():
        result = await client.post("/api/members/login", data=credentials)
        assert result.status_code == 200
        tokens = result.json()
        return {"Authorization": "Bearer " + tokens["access_token"]}, {"refresh_token": tokens["refresh_token"]}

    path = f"/api/members/{member.id}"
    access, refresh = await login()
    assert (await client.delete(path, headers=access)).status_code == 200
    assert (await client.get("/api/members/me", headers=access)).status_code == 401
    assert (await client.post("/api/members/reissue", json=refresh)).status_code == 401

    assert (await client.patch(path + "/restore", headers=auth(admin))).status_code == 200
    assert (await client.get("/api/members/me", headers=access)).status_code == 401
    assert (await client.post("/api/members/reissue", json=refresh)).status_code == 401
    fresh, _ = await login()
    assert (await client.get("/api/members/me", headers=fresh)).status_code == 200
    rotated = await client.post("/api/members/reissue")
    assert rotated.status_code == 200
    renewed = {"Authorization": "Bearer " + rotated.json()["access_token"]}
    assert (await client.get("/api/members/me", headers=renewed)).status_code == 200


async def test_only_admin_may_restore_and_deleting_others_keeps_admin_session(member, admin, client, session):
    peer = Member(email=f"{uuid4()}@example.org")
    session.add(peer)
    await session.commit()
    path = f"/api/members/{member.id}"
    deleted = await client.delete(path, headers=auth(admin))
    assert deleted.status_code == 200
    assert "set-cookie" not in deleted.headers
    assert (await client.patch(path + "/restore")).status_code == 401
    assert (await client.patch(path + "/restore", headers=auth(peer))).status_code == 403
    assert (await client.patch(path + "/restore", headers=auth(member))).status_code == 401
    assert (await client.patch(path + "/restore", headers=auth(admin))).status_code == 200


async def test_settings_compare_and_swap_is_private_and_atomic(client, member, admin):
    first = dict(DEFAULTS, hidden_categories=["review", "notice"], unread_only=True)
    other = dict(DEFAULTS, hidden_categories=["other"])
    assert (await client.put(SETTINGS, json=first)).status_code == 401
    choices = [first, other]
    for version in (0, 1):
        responses = await asyncio.gather(*(
            client.put(SETTINGS, headers=auth(member), json=dict(item, version=version))
            for item in choices
        ))
        codes = [r.status_code for r in responses]
        assert sorted(codes) == [200, 409]
        winner = codes.index(200)
        saved = dict(choices[winner], version=version + 1)
        assert responses[winner].json()["data"] == saved
        assert responses[1 - winner].json()["code"] == "MEMBER_SETTINGS_CHANGED"
        assert (await client.get(SETTINGS, headers=auth(member))).json()["data"] == saved
        assert (await client.get(SETTINGS, headers=auth(admin))).json()["data"] == DEFAULTS


@pytest.mark.parametrize("change", [
    {"hidden_categories": ["unknown"]}, {"hidden_categories": ["work", "work"]},
    {"unread_only": "false"}, {"version": True}, {"version": -1}, {"version": 2**63},
    {"member_id": str(uuid4())}, {"session_version": 0},
])
async def test_settings_reject_invalid_writes(client, member, change):
    response = await client.put(SETTINGS, headers=auth(member), json={**DEFAULTS, **change})
    assert response.status_code == 422
    assert (await client.get(SETTINGS, headers=auth(member))).json()["data"] == DEFAULTS


async def test_delayed_withdrawal_cannot_delete_a_restored_account(client, member, admin, session):
    from app.core.exceptions import AppError
    from app.modules.member.repository import MemberRepository
    from app.modules.member.service import MemberService

    # An already authenticated request still has the original identity in its session.
    service = MemberService(session, MemberRepository(session), None)
    path = f"/api/members/{member.id}"
    assert (await client.delete(path, headers=auth(admin))).status_code == 200
    assert (await client.patch(path + "/restore", headers=auth(admin))).status_code == 200
    with pytest.raises(AppError) as denied:
        await service.delete(member.id, member)
    assert denied.value.status_code == 401
    await session.refresh(member)
    assert not member.is_deleted and member.session_version == 1


async def test_account_migration_keeps_existing_members(session):
    path = Path(__file__).parents[2] / "alembic/versions/71c0a1100013_member_settings.py"
    assert path.is_file()
    revision = runpy.run_path(str(path))
    assert revision["down_revision"] == "71c0a1100012"

    def upgrade(conn):
        sql = conn.exec_driver_sql
        sql("SET LOCAL search_path = pg_temp")
        sql("CREATE TEMP TABLE members (id int PRIMARY KEY, is_deleted boolean DEFAULT false)")
        sql("INSERT INTO members VALUES (1, false), (3, true)")
        with Operations.context(MigrationContext.configure(conn)):
            revision["upgrade"]()
            sql("INSERT INTO members (id) VALUES (2)")
            assert sql("SELECT id, hidden_categories, unread_only, settings_version, session_version "
                       "FROM members ORDER BY id").all() == [
                           (1, [], False, 0, 0), (2, [], False, 0, 0), (3, [], False, 0, 1)
                       ]
            revision["downgrade"]()
            assert sql("SELECT * FROM members ORDER BY id").all() == [(1, False), (2, False), (3, True)]

    await (await session.connection()).run_sync(upgrade)
