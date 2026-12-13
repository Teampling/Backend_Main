import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import select

from app.core.database import get_session
from app.modules.member.dependencies import get_current_member, get_optional_current_member
from app.modules.member.models import Member
from app.modules.notice.models import Notice  # noqa: F401 - SQLModel relationships
from app.modules.project.models import ProjectInvitation, ProjectMember
from app.modules.project.router import router
from app.modules.resource.models import Resource  # noqa: F401
from app.modules.favorite.models import Favorite  # noqa: F401
from app.modules.work.models import Work
from app.shared.enums import InvitationStatus, WorkState

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def team(engine, session, monkeypatch):
    app = FastAPI()
    app.include_router(router)
    leader, peer, outsider = [Member(username=name, email=f"{uuid4()}@example.com")
                              for name in ("Team lead", "Guest", "Other")]
    session.add_all([leader, peer, outsider])
    await session.commit()
    mail = AsyncMock()
    monkeypatch.setattr("app.modules.project.service.send_email", mail)
    state = SimpleNamespace(leader=leader, peer=peer, outsider=outsider, actor=leader, mail=mail)

    async def database():
        async with async_sessionmaker(engine, autoflush=False)() as connection:
            yield connection

    app.dependency_overrides[get_session] = database
    app.dependency_overrides[get_current_member] = lambda: state.actor
    app.dependency_overrides[get_optional_current_member] = lambda: state.actor
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        state.client = client
        response = await client.post("/project", json={
            "name": "Studio", "start_date": "2026-01-01", "end_date": "2026-12-31", "banner": "fold",
        })
        assert response.status_code == 201, response.text
        state.created = response.json()["data"]
        state.id = UUID(state.created["id"])
        state.path = f"/project/{state.id}"
        yield state


async def test_shared_banner_and_current_member_favorite(team, session):
    client = team.client
    assert team.created["banner"] == "fold" and not team.created["favorite"]
    assert team.created["is_member"] and team.created["is_leader"]
    assert (await client.patch(team.path, json={"name": "Studio", "banner": "bad"})).status_code == 422
    url = team.path + "/favorite"
    for _ in range(2):
        result = await client.put(url, json={"favorite": True})
        assert result.json()["data"]["is_favorite"] is True
    updated = (await client.patch(team.path, json={"name": "Studio", "banner": "wave"})).json()["data"]
    assert updated["banner"] == "wave" and updated["favorite"]
    assert (await client.get("/project/me")).json()["data"]["items"][0]["favorite"]
    team.actor = team.outsider
    assert (await client.put(url, json={"favorite": True})).status_code == 403
    session.add(ProjectMember(project_id=team.id, member_id=team.peer.id))
    await session.commit()
    team.actor = team.peer
    project = (await client.get(team.path)).json()["data"]
    assert not project["favorite"] and project["banner"] == "wave"
    team.actor = team.leader
    assert (await client.get(team.path)).json()["data"]["favorite"]
    for _ in range(2):
        assert (await client.put(url, json={"favorite": False})).status_code == 200
    assert not (await client.get(team.path)).json()["data"]["favorite"]


async def invite(team, session):
    response = await team.client.post(team.path + "/invite", json={"member_id": str(team.peer.id)})
    assert response.status_code == 200, response.text
    assert "token" not in response.json()["data"]
    return await session.get(ProjectInvitation, UUID(response.json()["data"]["id"]))


async def test_preview_is_recipient_only_even_after_transfer(team, session):
    invitation = await invite(team, session)
    url = "/project/invite/preview"
    params = {"token": invitation.token}
    team.actor = team.outsider
    wrong = await team.client.post(url, json=params)
    assert wrong.status_code == 404 and "Studio" not in wrong.text
    assert wrong.json() == (await team.client.post(url, json={"token": "unknown"})).json()
    session.add(ProjectMember(project_id=team.id, member_id=team.outsider.id))
    await session.commit()
    team.actor = team.leader
    result = await team.client.patch(team.path + "/leader", json={"member_id": str(team.outsider.id)})
    assert result.status_code == 200
    team.actor = team.peer
    result = await team.client.post(url, json=params)
    assert result.headers["cache-control"] == "private, no-store"
    assert (await team.client.get(url)).status_code == 405
    preview = result.json()["data"]
    assert preview["project_name"] == "Studio" and preview["inviter_name"] == "Team lead"
    assert preview["is_member"] is False and preview["expires_at"]
    assert not {"token", "email", "member_id"}.intersection(preview)
    assert (await team.client.post("/project/invite/accept", params=params)).status_code == 200
    assert (await team.client.post(url, json=params)).json()["data"]["is_member"]
    assert (await team.client.post("/project/invite/decline", params=params)).status_code == 404
    assert (await team.client.delete(team.path + "/leave")).status_code == 200
    assert (await team.client.post(url, json=params)).status_code == 404


async def test_expired_invitation_never_discloses_or_changes_membership(team, session):
    invitation = await invite(team, session)
    invitation.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    await session.commit()
    team.actor = team.peer
    for action in ("preview", "accept", "decline"):
        request = {"json" if action == "preview" else "params": {"token": invitation.token}}
        response = await team.client.post("/project/invite/" + action, **request)
        assert response.status_code == 410 and str(team.id) not in response.text and "Studio" not in response.text
    team.actor = team.outsider
    assert (await team.client.post("/project/invite/preview", json={"token": invitation.token})).status_code == 404


async def test_leader_history_resend_rotation_cancel_and_throttle(team, session):
    invitee = {"member_id": str(team.peer.id)}
    send = team.path + "/invite"
    history = team.path + "/invitations"
    client = team.client
    results = await asyncio.gather(client.post(send, json=invitee), client.post(send, json=invitee))
    assert sorted(r.status_code for r in results) == [200, 409]
    assert team.mail.await_count == 1
    invitation = (await session.scalars(select(ProjectInvitation).where(ProjectInvitation.project_id == team.id))).one()
    old_token = invitation.token
    row = history + f"/{invitation.id}"
    team.actor = team.peer
    assert (await client.get(history)).status_code == 403
    assert (await client.delete(row)).status_code == 403
    assert (await client.post(row + "/resend")).status_code == 403
    team.actor = team.leader
    [record] = (await client.get(history)).json()["data"]
    assert record["email"] == team.peer.email and record["status"] == "pending"
    assert record["resend_at"] and "token" not in record
    assert (await client.post(row + "/resend")).status_code == 429
    invitation.sent_at = datetime.now(timezone.utc) - timedelta(seconds=61)
    await session.commit()
    assert (await client.post(row + "/resend")).status_code == 200
    await session.refresh(invitation)
    assert invitation.token != old_token and team.mail.await_count == 2
    team.actor = team.peer
    assert (await client.post("/project/invite/accept", params={"token": old_token})).status_code == 404
    team.actor = team.leader
    assert (await client.delete(row)).status_code == 200
    assert (await client.get(history)).json()["data"][0]["status"] == "cancelled"
    assert (await client.post(send, json=invitee)).status_code == 429
    assert (await client.post(row + "/resend")).status_code == 409
    team.actor = team.peer
    assert (await client.post("/project/invite/accept", params={"token": invitation.token})).status_code == 404


async def test_history_expiry_and_acceptance(team, session):
    invitation = await invite(team, session)
    invitation.expires_at = invitation.sent_at = datetime.now(timezone.utc) - timedelta(days=1)
    await session.commit()
    history = team.path + "/invitations"
    assert (await team.client.get(history)).json()["data"][0]["status"] == "expired"
    assert (await team.client.post(history + f"/{invitation.id}/resend")).status_code == 200
    await session.refresh(invitation)
    team.actor = team.peer
    assert (await team.client.post("/project/invite/accept", params={"token": invitation.token})).status_code == 200
    team.actor = team.leader
    assert (await team.client.get(history)).json()["data"][0]["status"] == "accepted"
    assert (await team.client.delete(history + f"/{invitation.id}")).status_code == 409


async def test_resend_recovers_legacy_duplicate_pending_invitations(team, session):
    invitation = await invite(team, session)
    old_token = invitation.token
    duplicate_token = uuid4().hex
    duplicate = ProjectInvitation(
        project_id=team.id, member_id=team.peer.id, token=duplicate_token,
        expires_at=invitation.expires_at,
    )
    session.add(duplicate)
    await session.commit()
    history = team.path + "/invitations"
    resend = f"{history}/{invitation.id}/resend"

    assert (await team.client.post(resend)).status_code == 429
    await session.refresh(duplicate)
    assert duplicate.status == InvitationStatus.PENDING

    invitation.sent_at = duplicate.created_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    await session.commit()
    results = await asyncio.gather(team.client.post(resend), team.client.post(resend))
    assert sorted(response.status_code for response in results) == [200, 429]
    assert team.mail.await_count == 2
    await session.refresh(invitation)
    await session.refresh(duplicate)
    assert invitation.status == InvitationStatus.PENDING and invitation.token != old_token
    assert duplicate.status == InvitationStatus.CANCELLED

    team.actor = team.peer
    for token in (old_token, duplicate_token):
        assert (await team.client.post("/project/invite/accept", params={"token": token})).status_code == 404


async def test_accept_removal_and_restore_close_outstanding_legacy_tokens(team, session):
    chosen = await invite(team, session)
    async def legacy():
        token = uuid4().hex
        session.add(ProjectInvitation(project_id=team.id, member_id=team.peer.id,
                                      token=token, expires_at=chosen.expires_at))
        await session.commit()
        return token

    duplicate = await legacy()
    team.actor = team.peer
    accept = "/project/invite/accept"
    assert (await team.client.post(accept, json={"token": chosen.token})).status_code == 200
    assert (await team.client.post(accept, json={"token": duplicate})).status_code == 404
    stale = await legacy()
    team.actor = team.leader
    assert (await team.client.delete(f"{team.path}/members/{team.peer.id}")).is_success
    team.actor = team.peer
    assert (await team.client.post(accept, json={"token": stale})).status_code == 404


async def test_only_solo_leader_can_delete_and_restore_does_not_reactivate_invitations(team, session):
    invite_record = await invite(team, session)
    session.add(ProjectMember(project_id=team.id, member_id=team.outsider.id))
    await session.commit()
    client = team.client
    team.actor = team.peer
    assert (await client.delete(team.path)).status_code == 403
    team.actor = team.leader
    assert (await client.delete(team.path)).status_code == 400
    assert (await client.delete(team.path + f"/members/{team.outsider.id}")).status_code == 200
    assert (await client.delete(team.path)).status_code == 200
    assert (await client.get("/project/me")).json()["data"]["items"] == []
    assert (await client.post(team.path + "/restore")).status_code == 200
    team.actor = team.peer
    response = await client.post("/project/invite/preview", json={"token": invite_record.token})
    assert response.status_code == 404


async def test_next_due_is_earliest_open_work_for_members_only(team, session):
    now = datetime.now(timezone.utc)
    for days, state in [(1, WorkState.DONE), (3, WorkState.DOING), (2, WorkState.PLANNED)]:
        session.add(Work(title="task", detail="", project_id=team.id, author_id=team.actor.id,
                         start_date=now, end_date=now + timedelta(days=days), state=state))
    await session.commit()
    row = (await team.client.get("/project/me")).json()["data"]["items"][0]
    assert datetime.fromisoformat(row["next_due"]) == now + timedelta(days=2)
    team.actor = team.outsider
    assert (await team.client.get(team.path)).json()["data"]["next_due"] is None


async def test_additive_upgrade_preserves_legacy_rows(session):
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = Path(__file__).resolve().parents[2] / "alembic/versions/71c0a1100002_studio_project.py"
    spec = spec_from_file_location("studio_project", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.down_revision == "71c0a1100001" and migration.revision == "71c0a1100002"

    def upgrade(connection):
        sql = connection.exec_driver_sql
        sql("SET LOCAL search_path = pg_temp")
        sql("CREATE TEMP TABLE members (id uuid PRIMARY KEY)")
        sql("CREATE TEMP TABLE projects (name text)")
        sql("CREATE TEMP TABLE favorites (project_id uuid, member_id uuid)")
        sql("CREATE TEMP TABLE project_invitations (project_id uuid, member_id uuid, token text)")
        sql("INSERT INTO projects VALUES ('Legacy')")
        sql("INSERT INTO project_invitations (token) VALUES ('legacy')")
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        assert sql("SELECT name, banner FROM projects").one() == ("Legacy", None)
        assert sql("SELECT token, inviter_id, sent_at FROM project_invitations").one() == ("legacy", None, None)

    await (await session.connection()).run_sync(upgrade)
