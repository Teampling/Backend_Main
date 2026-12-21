from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules.member.dependencies import get_current_member
from app.modules.favorite.models import Favorite  # noqa: F401 - SQLModel relationships
from app.modules.notice.models import Notice  # noqa: F401 - SQLModel relationships
from app.modules.notification.dependencies import get_notification_service
from app.modules.notification.router import router as notification_router
from app.modules.project.dependencies import get_project_service
from app.modules.project.models import ProjectInvitation
from app.modules.project.router import router as project_router
from app.modules.project.service import ProjectService
from app.modules.resource.models import Resource  # noqa: F401 - SQLModel relationships
from app.modules.work.models import Work  # noqa: F401 - SQLModel relationships
from app.shared.enums import InvitationStatus
from app.shared.utils import email


@pytest.mark.asyncio
async def test_resend_retires_duplicate_pending_rows(monkeypatch):
    project_id, member_id = uuid4(), uuid4()
    sent_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    selected, duplicate = [
        ProjectInvitation(
            project_id=project_id, member_id=member_id, token=token,
            sent_at=sent_at, expires_at=sent_at + timedelta(days=7),
        )
        for token in ("selected", "duplicate")
    ]
    session, repository, members = AsyncMock(), AsyncMock(), AsyncMock()
    service = ProjectService(session, repository, members)
    service.get = AsyncMock(return_value=Mock(name="project"))
    service.is_member = AsyncMock(return_value=False)
    repository.invitation_history.return_value = [(selected, "", ""), (duplicate, "", "")]
    monkeypatch.setattr("app.modules.project.service.NotificationEvents.project_invited", Mock())
    monkeypatch.setattr("app.modules.project.service.send_email", AsyncMock())

    result = await service.invite_member(project_id, member_id, previous=selected)

    assert result is selected and selected.token != "selected"
    assert selected.status == InvitationStatus.PENDING
    assert duplicate.status == InvitationStatus.CANCELLED
    session.commit.assert_awaited_once()


def test_preview_requires_post_json_and_disables_caching():
    member_id = uuid4()
    service = SimpleNamespace(preview_invitation=AsyncMock(return_value={
        "project_id": uuid4(), "project_name": "Studio", "inviter_name": None,
        "is_member": False, "expires_at": datetime.now(timezone.utc),
    }))
    app = FastAPI()
    app.include_router(project_router)
    app.dependency_overrides[get_project_service] = lambda: service
    app.dependency_overrides[get_current_member] = lambda: SimpleNamespace(id=member_id)
    url = "/project/invite/preview"
    with TestClient(app) as client:
        assert client.get(url).status_code == 405
        assert client.post(url, params={"token": "sample"}).status_code == 422
        response = client.post(url, json={"token": "sample"})

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert "token" not in response.json()["data"]
    service.preview_invitation.assert_awaited_once_with("sample", member_id)


def test_notification_list_disables_caching():
    service = SimpleNamespace(list_by_member=AsyncMock(return_value={
        "items": [], "invites": {}, "page": 1, "size": 50, "total": 0,
    }))
    app = FastAPI()
    app.include_router(notification_router)
    app.dependency_overrides[get_notification_service] = lambda: service
    app.dependency_overrides[get_current_member] = lambda: SimpleNamespace(id=uuid4())
    with TestClient(app) as client:
        response = client.get("/notifications")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [False, True])
async def test_email_logs_omit_message_and_smtp_failure_details(monkeypatch, caplog, configured):
    subject, recipient, body = "private-subject", "recipient@example.test", "private-body"
    monkeypatch.setattr(email.settings, "SMTP_USER", "test-user" if configured else "")
    monkeypatch.setattr(email.settings, "SMTP_PASSWORD", "test-password" if configured else "")
    send = AsyncMock(side_effect=RuntimeError(f"{subject} {recipient} {body}"))
    monkeypatch.setattr(email.aiosmtplib, "send", send)

    with pytest.raises(email.EmailDeliveryError) as failure:
        await email.send_email(subject, recipient, body)

    assert send.await_count == int(configured)
    assert all(value not in str(failure.value) for value in (subject, recipient, body))
    assert caplog.records
    assert all(value not in caplog.text for value in (subject, recipient, body))


@pytest.mark.asyncio
async def test_invite_mail_failure_rolls_back_and_reports_502(monkeypatch):
    from app.core.exceptions import AppError

    project_id, member_id, leader_id = uuid4(), uuid4(), uuid4()
    project = SimpleNamespace(id=project_id, leader_id=leader_id, name="Studio")
    invitee = SimpleNamespace(email="invitee@example.test")
    session, repository, members = AsyncMock(), AsyncMock(), AsyncMock()
    service = ProjectService(session, repository, members)
    service.get = AsyncMock(return_value=project)
    service.is_member = AsyncMock(return_value=False)
    repository.invitation_history.return_value = []
    members.get_by_id = AsyncMock(return_value=invitee)
    monkeypatch.setattr("app.modules.project.service.NotificationEvents.project_invited", Mock())
    monkeypatch.setattr(
        "app.modules.project.service.send_email",
        AsyncMock(side_effect=email.EmailDeliveryError("이메일 발송에 실패했어요.")),
    )

    with pytest.raises(AppError) as failure:
        await service.invite_member(project_id, member_id)

    assert failure.value.status_code == 502
    assert failure.value.detail["code"] == "INVITATION_EMAIL_FAILED"
    session.commit.assert_not_awaited()
    session.rollback.assert_awaited_once()
