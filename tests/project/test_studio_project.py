import asyncio
import json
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
from app.modules.notification import consumer
from app.modules.notification.models import Notification, OutboxEvent
from app.modules.notification.repository import NotificationRepository
from app.modules.notification.router import router as notification_router
from app.modules.notice.models import Notice  # noqa: F401 - SQLModel relationships
from app.modules.project.models import ProjectInvitation, ProjectMember
from app.modules.project.repository import ProjectRepository
from app.modules.project.router import router
from app.modules.resource.models import Resource  # noqa: F401
from app.modules.favorite.models import Favorite  # noqa: F401
from app.modules.work.models import Work
from app.shared.enums import InvitationStatus, NotificationEventType, NotificationTargetType, WorkState
from app.shared.utils.email import EmailDeliveryError

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def team(engine, session, monkeypatch):
    app = FastAPI()
    app.include_router(router)
    app.include_router(notification_router)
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


async def test_resend_keeps_old_invitation_snapshots_unavailable(team, session, engine, monkeypatch):
    monkeypatch.setattr(consumer, "AsyncSessionDocker", async_sessionmaker(engine))
    monkeypatch.setattr(consumer.redis_client, "xack", AsyncMock())
    publish = AsyncMock()
    monkeypatch.setattr(consumer.notification_manager, "publish", publish)
    monkeypatch.setattr("app.modules.project.service.RESEND_INTERVAL", timedelta(0))

    invitation = await invite(team, session)
    original_time, original_token = invitation.sent_at, invitation.token
    events = select(OutboxEvent.payload).where(
        OutboxEvent.payload["project_id"].astext == str(team.id)
    )
    original = await session.scalar(events)

    async def deliver(payload):
        publish.reset_mock()
        await consumer._handle_message(uuid4().hex, {"data": json.dumps(payload)})
        if publish.await_args is None:
            return payload["delivery_id"]  # Replay of an already delivered invitation.
        member_id, message = publish.await_args.args
        assert member_id == team.peer.id
        assert message["target_type"] == NotificationTargetType.PROJECT
        assert message["target_id"] == str(team.id)
        assert "invitation_token" not in message
        return message["notification_id"]

    async def list_items():
        team.actor = team.peer
        response = await team.client.get("/notifications")
        assert response.status_code == 200, response.text
        items = response.json()["data"]["items"]
        assert all(item["target_type"] == NotificationTargetType.PROJECT
                   and item["target_id"] == str(team.id) for item in items)
        return {item["notification_id"]: item for item in items}

    first = await deliver(original)
    unstamped = {key: value for key, value in original.items() if key not in {"invitation_sent_at", "delivery_id"}}
    legacy_payload = {**unstamped, "target_type": NotificationTargetType.PROJECT, "target_id": str(team.id)}
    legacy = await deliver(legacy_payload)
    assert (await list_items())[first]["invitation_token"] == original_token
    assert (await list_items())[legacy]["invitation_token"] == original_token

    team.actor = team.leader
    response = await team.client.post(f"{team.path}/invitations/{invitation.id}/resend")
    assert response.status_code == 200, response.text
    await session.refresh(invitation)
    assert invitation.sent_at > original_time and invitation.token != original_token
    latest = await session.scalar(events.order_by(OutboxEvent.created_at.desc()))
    assert original["invitation_sent_at"] == original_time.isoformat()
    assert latest["invitation_sent_at"] == invitation.sent_at.isoformat()
    assert original["target_id"] == latest["target_id"] == str(invitation.id)

    newest = await deliver(latest)
    delayed = await deliver(original)
    assert delayed == first
    delayed_legacy = await deliver(legacy_payload)
    delayed_unstamped = await deliver(unstamped)
    items = await list_items()
    for key in (first, delayed, legacy, delayed_legacy, delayed_unstamped):
        assert items[key]["invitation_status"] == "unavailable"
        assert items[key]["invitation_token"] is None
    assert items[newest]["invitation_status"] == "pending"
    assert items[newest]["invitation_token"] == invitation.token
    assert datetime.fromisoformat(items[delayed]["created_at"]) == original_time
    assert datetime.fromisoformat(items[newest]["created_at"]) == invitation.sent_at


@pytest.mark.parametrize("status", ["accepted", "declined", "expired", "cancelled", "unavailable"])
async def test_invitation_notification_state_is_recipient_scoped(team, session, status):
    invitation = await invite(team, session)
    event = await session.scalar(select(OutboxEvent).where(
        OutboxEvent.payload["project_id"].astext == str(team.id)))
    assert event.payload["target_id"] == str(invitation.id)
    assert event.payload["project_id"] == str(team.id)

    repo = NotificationRepository(session)
    exact = await repo.create(
        event_type=NotificationEventType.PROJECT_INVITED, title="Studio", detail=None,
        target_type=NotificationTargetType.INVITATION, target_id=invitation.id,
        project_id=team.id, recipient_ids=[team.peer.id, team.outsider.id],
        created_at=invitation.sent_at,
    )
    legacy = await repo.create(
        event_type=NotificationEventType.PROJECT_INVITED, title="Studio", detail=None,
        target_type=NotificationTargetType.PROJECT, target_id=team.id,
        project_id=team.id, recipient_ids=[team.peer.id],
    )
    ids = {str(exact.id), str(legacy.id)}
    await session.commit()

    async def list_items():
        result = await team.client.get("/notifications")
        assert result.status_code == 200, result.text
        return result.json()["data"]["items"]

    team.actor = team.outsider
    outsider, = await list_items()
    assert outsider["invitation_status"] == "unavailable"
    assert outsider["invitation_token"] is None

    team.actor = team.peer
    pending = await list_items()
    assert {item["notification_id"] for item in pending} == ids
    assert all(item["invitation_status"] == "pending" and item["invitation_token"] == invitation.token
               and item["project_id"] == str(team.id) for item in pending)

    if status == "expired":
        invitation.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    elif status == "unavailable":
        invitation.is_deleted = True
    else:
        invitation.status = InvitationStatus(status)
    later = ProjectInvitation(project_id=team.id, member_id=team.peer.id, token=uuid4().hex,
                              sent_at=datetime.now(timezone.utc),
                              expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    session.add(later)
    await session.commit()
    async def deliver(target_type, target_id, created_at=None):
        return await repo.create(
            event_type=NotificationEventType.PROJECT_INVITED, title="Studio", detail=None,
            target_type=target_type, target_id=target_id, project_id=team.id, recipient_ids=[team.peer.id],
            created_at=created_at,
        )

    newest = await deliver(NotificationTargetType.INVITATION, later.id, later.sent_at)
    delayed = await deliver(NotificationTargetType.INVITATION, invitation.id, invitation.sent_at)
    ambiguous = await deliver(NotificationTargetType.PROJECT, team.id)
    await session.commit()

    items = {item["notification_id"]: item for item in await list_items()}
    for key in ids | {str(delayed.id)}:
        assert items[key]["invitation_status"] == status
        assert items[key]["invitation_token"] is None
    assert items[str(newest.id)]["invitation_status"] == "pending"
    assert items[str(newest.id)]["invitation_token"] == later.token
    assert items[str(ambiguous.id)]["invitation_status"] == "unavailable"
    assert items[str(ambiguous.id)]["invitation_token"] is None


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


async def test_invite_mail_failure_rolls_back_and_allows_retry(team, session):
    team.mail.side_effect = EmailDeliveryError("이메일 발송에 실패했어요.")
    failed = await team.client.post(team.path + "/invite", json={"member_id": str(team.peer.id)})
    assert failed.status_code == 502
    detail = failed.json()["detail"]
    assert detail["code"] == "INVITATION_EMAIL_FAILED"
    assert "초대 메일을 보내지 못했어요" in detail["message"]
    assert (await session.scalars(
        select(ProjectInvitation).where(ProjectInvitation.project_id == team.id)
    )).all() == []

    team.mail.side_effect = None
    retried = await team.client.post(team.path + "/invite", json={"member_id": str(team.peer.id)})
    assert retried.status_code == 200, retried.text
    assert (await session.scalars(
        select(ProjectInvitation).where(ProjectInvitation.project_id == team.id)
    )).one()


async def test_withdrawn_member_is_hidden_from_team_and_does_not_block_project_deletion(team, session):
    session.add(ProjectMember(project_id=team.id, member_id=team.peer.id))
    await session.commit()
    listing = (await team.client.get(team.path + "/members")).json()["data"]
    assert {item["member"]["id"] for item in listing} == {str(team.leader.id), str(team.peer.id)}

    team.peer.is_deleted = True
    team.peer.deleted_at = datetime.now(timezone.utc)
    await session.commit()

    listing = (await team.client.get(team.path + "/members")).json()["data"]
    assert [item["member"]["id"] for item in listing] == [str(team.leader.id)]
    repository = ProjectRepository(session)
    assert await repository.get_member_ids(team.id, include_leader=True) == [team.leader.id]
    assert await repository.get_member_count(team.id) == 0
    assert (await team.client.delete(team.path)).status_code == 200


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

async def test_solo_leave_never_implies_project_deletion(team):
    response = await team.client.delete(team.path + "/leave")
    assert response.status_code == 409
    assert (await team.client.get(team.path)).status_code == 200
    assert (await team.client.delete(team.path)).status_code == 200
