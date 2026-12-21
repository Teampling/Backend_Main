"""메일 발송 실패가 조용히 성공으로 바뀌지 않는지 확인해요. DB 없이 도는 테스트예요."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.exception_handler import register_exception_handlers
from app.core.exceptions import AppError
from app.modules.member.dependencies import get_member_service
from app.modules.member.router import router
from app.modules.member.service import MemberService
from app.shared.utils import email


def _service(repository: AsyncMock) -> MemberService:
    return MemberService(AsyncMock(), repository, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [False, True])
async def test_email_failure_raises_generic_error_without_leaking_content(monkeypatch, caplog, configured):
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
async def test_send_email_succeeds_when_smtp_accepts(monkeypatch):
    monkeypatch.setattr(email.settings, "SMTP_USER", "test-user")
    monkeypatch.setattr(email.settings, "SMTP_PASSWORD", "test-password")
    send = AsyncMock()
    monkeypatch.setattr(email.aiosmtplib, "send", send)

    await email.send_email("subject", "recipient@example.test", "body")

    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_verification_email_stores_code_only_while_sending_succeeds(monkeypatch):
    redis = AsyncMock()
    send = AsyncMock()
    monkeypatch.setattr(email, "redis_client", redis)
    monkeypatch.setattr(email, "send_email", send)

    await email.send_verification_email("user@example.test", "123456", purpose="signup")

    redis.setex.assert_awaited_once_with("verify:signup:user@example.test", 300, "123456")
    redis.delete.assert_not_awaited()
    send.assert_awaited_once()

    redis.reset_mock()
    send.side_effect = email.EmailDeliveryError("이메일 발송에 실패했어요.")
    with pytest.raises(email.EmailDeliveryError):
        await email.send_verification_email("user@example.test", "654321", purpose="reset_password")

    redis.setex.assert_awaited_once_with("verify:reset_password:user@example.test", 300, "654321")
    redis.delete.assert_awaited_once_with("verify:reset_password:user@example.test")


@pytest.mark.asyncio
async def test_verification_email_keeps_original_error_when_cleanup_fails(monkeypatch):
    redis = AsyncMock()
    redis.delete.side_effect = RuntimeError("redis down")
    send = AsyncMock(side_effect=email.EmailDeliveryError("이메일 발송에 실패했어요."))
    monkeypatch.setattr(email, "redis_client", redis)
    monkeypatch.setattr(email, "send_email", send)

    with pytest.raises(email.EmailDeliveryError):
        await email.send_verification_email("user@example.test", "123456", purpose="signup")

    redis.delete.assert_awaited_once_with("verify:signup:user@example.test")


@pytest.mark.asyncio
async def test_signup_verification_request_maps_mail_failure_to_502(monkeypatch):
    repository = AsyncMock()
    repository.get_by_email = AsyncMock(return_value=None)
    send = AsyncMock(side_effect=email.EmailDeliveryError("이메일 발송에 실패했어요."))
    monkeypatch.setattr("app.modules.member.service.send_verification_email", send)

    with pytest.raises(AppError) as failure:
        await _service(repository).request_signup_verification("new@example.test")

    assert failure.value.status_code == 502
    assert failure.value.detail["code"] == "EMAIL_SEND_FAILED"
    assert "인증 메일을 보내지 못했어요" in failure.value.detail["message"]
    send.assert_awaited_once()
    assert send.await_args is not None
    assert send.await_args.kwargs["purpose"] == "signup"
    assert send.await_args.kwargs["custom_message"] == "팀플링 회원가입을 위한 인증 코드예요."


@pytest.mark.asyncio
async def test_password_reset_request_maps_mail_failure_to_502(monkeypatch):
    repository = AsyncMock()
    repository.get_by_email = AsyncMock(return_value=SimpleNamespace(email="member@example.com"))
    send = AsyncMock(side_effect=email.EmailDeliveryError("이메일 발송에 실패했어요."))
    monkeypatch.setattr("app.modules.member.service.send_verification_email", send)

    with pytest.raises(AppError) as failure:
        await _service(repository).request_password_reset("member@example.test")

    assert failure.value.status_code == 502
    assert failure.value.detail["code"] == "EMAIL_SEND_FAILED"
    send.assert_awaited_once()
    assert send.await_args is not None
    assert send.await_args.kwargs["purpose"] == "reset_password"
    assert send.await_args.kwargs["custom_message"] == "비밀번호 재설정 인증 코드예요."


@pytest.mark.asyncio
async def test_password_reset_for_unknown_email_still_hides_account(monkeypatch):
    repository = AsyncMock()
    repository.get_by_email = AsyncMock(return_value=None)
    send = AsyncMock()
    monkeypatch.setattr("app.modules.member.service.send_verification_email", send)

    assert await _service(repository).request_password_reset("unknown@example.test") is None
    send.assert_not_awaited()


def test_signup_code_endpoint_returns_502_json_when_mail_fails(monkeypatch):
    repository = AsyncMock()
    repository.get_by_email = AsyncMock(return_value=None)
    send = AsyncMock(side_effect=email.EmailDeliveryError("이메일 발송에 실패했어요."))
    monkeypatch.setattr("app.modules.member.service.send_verification_email", send)
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_member_service] = lambda: _service(repository)

    with TestClient(app) as client:
        response = client.post("/api/members/signup/verify/request", json={"email": "new@example.com"})

    assert response.status_code == 502
    body = response.json()
    assert body["code"] == "EMAIL_SEND_FAILED"
    assert body["message"] == "인증 메일을 보내지 못했어요. 잠시 후 다시 시도해 주세요."
    assert body["data"] is None
