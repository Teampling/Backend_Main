"""refresh_token HttpOnly 쿠키 동작 검증 (DB 없이 라우터 + 가짜 서비스).

운영 nginx와 Vite 개발 프록시는 외부 `/api/...` 요청에서 `/api`를 떼고 백엔드로 넘긴다.
브라우저가 보는 외부 경로와 같은 조건으로 확인하려고 테스트 앱에도 라우터를 `/api` 밑에 붙인다.
"""

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.core.config import settings
from app.core.exception_handler import register_exception_handlers
from app.core.exceptions import AppError
from app.modules.member.cookies import REFRESH_TOKEN_COOKIE, REFRESH_TOKEN_COOKIE_PATH
from app.modules.member.dependencies import get_member_service
from app.modules.member.router import router

EMAIL = "member@example.com"
PASSWORD = "correct-password"
LOGIN_PATH = "/api/members/login"
REISSUE_PATH = "/api/members/reissue"
LOGOUT_PATH = "/api/members/logout"


class FakeMemberService:
    def __init__(self):
        self.reissued_tokens: list[str] = []

    async def login(self, email: str, password: str) -> dict[str, str]:
        if email != EMAIL or password != PASSWORD:
            raise AppError.unauthorized("이메일 또는 비밀번호가 일치하지 않아요.")
        return {"access_token": "access-login", "refresh_token": "refresh-login"}

    async def reissue(self, refresh_token: str) -> dict[str, str]:
        if not refresh_token.startswith("refresh-"):
            raise AppError.unauthorized("유효하지 않은 refresh 토큰이에요.")
        self.reissued_tokens.append(refresh_token)
        count = len(self.reissued_tokens)
        return {"access_token": f"access-{count}", "refresh_token": f"refresh-rotated-{count}"}


@pytest.fixture
def service():
    return FakeMemberService()


@pytest.fixture
def client(service):
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_member_service] = lambda: service
    return TestClient(app)


def login(client: TestClient):
    response = client.post(LOGIN_PATH, data={"username": EMAIL, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return response


def test_login_sets_httponly_refresh_cookie_and_keeps_token_body(client):
    response = login(client)

    cookie = response.headers["set-cookie"]
    assert f"{REFRESH_TOKEN_COOKIE}=refresh-login" in cookie
    assert "HttpOnly" in cookie
    assert f"Path={REFRESH_TOKEN_COOKIE_PATH}" in cookie
    assert f"Max-Age={settings.REFRESH_TOKEN_DAYS * 24 * 60 * 60}" in cookie
    assert "SameSite=lax" in cookie
    # 로컬·테스트(HTTP)에서는 Secure를 붙이지 않아요.
    assert "Secure" not in cookie

    # 기존 클라이언트 호환을 위해 본문 응답은 그대로 유지해요.
    assert response.json() == {
        "access_token": "access-login",
        "refresh_token": "refresh-login",
        "token_type": "Bearer",
    }


def test_login_cookie_is_secure_in_production(client, monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")

    cookie = login(client).headers["set-cookie"]

    assert "Secure" in cookie
    assert "HttpOnly" in cookie
    assert f"Path={REFRESH_TOKEN_COOKIE_PATH}" in cookie


def test_cookie_path_is_scoped_to_external_member_api_prefix():
    assert REFRESH_TOKEN_COOKIE_PATH == "/api/members"


def test_reissue_uses_cookie_without_body_and_rotates_cookie(client, service):
    login(client)

    response = client.post(REISSUE_PATH)

    assert response.status_code == 200, response.text
    assert service.reissued_tokens == ["refresh-login"]
    assert response.json() == {
        "access_token": "access-1",
        "refresh_token": "refresh-rotated-1",
        "token_type": "Bearer",
    }
    cookie = response.headers["set-cookie"]
    assert f"{REFRESH_TOKEN_COOKIE}=refresh-rotated-1" in cookie
    assert "HttpOnly" in cookie
    assert f"Path={REFRESH_TOKEN_COOKIE_PATH}" in cookie

    # 회전된 쿠키가 다음 재발급에도 쓰여요.
    second = client.post(REISSUE_PATH)
    assert second.status_code == 200, second.text
    assert service.reissued_tokens == ["refresh-login", "refresh-rotated-1"]
    assert second.json()["refresh_token"] == "refresh-rotated-2"


def test_reissue_accepts_json_body_when_cookie_is_absent(client, service):
    response = client.post(REISSUE_PATH, json={"refresh_token": "refresh-body"})

    assert response.status_code == 200, response.text
    assert service.reissued_tokens == ["refresh-body"]
    cookie = response.headers["set-cookie"]
    assert f"{REFRESH_TOKEN_COOKIE}=refresh-rotated-1" in cookie
    assert "HttpOnly" in cookie


def test_reissue_prefers_explicit_json_body_over_cookie(client, service):
    login(client)

    response = client.post(REISSUE_PATH, json={"refresh_token": "refresh-body"})

    assert response.status_code == 200, response.text
    assert service.reissued_tokens == ["refresh-body"]
    # 회전된 토큰은 어느 경로로 왔든 쿠키에도 다시 내려줘요.
    assert "refresh_token=refresh-rotated-1" in response.headers["set-cookie"]


@pytest.mark.parametrize("kwargs", [{}, {"json": {}}])
def test_reissue_without_token_returns_401(client, service, kwargs):
    response = client.post(REISSUE_PATH, **kwargs)

    assert response.status_code == 401, response.text
    assert response.json()["code"] == "UNAUTHORIZED"
    assert "set-cookie" not in response.headers
    assert service.reissued_tokens == []


def test_reissue_rejects_invalid_cookie_token(client, service):
    response = client.post(REISSUE_PATH, headers={"Cookie": f"{REFRESH_TOKEN_COOKIE}=not-a-jwt"})

    assert response.status_code == 401, response.text
    assert service.reissued_tokens == []


def test_logout_clears_refresh_cookie(client):
    login(client)
    assert client.cookies.get(REFRESH_TOKEN_COOKIE) == "refresh-login"

    response = client.post(LOGOUT_PATH)

    assert response.status_code == 204
    assert response.content == b""
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f'{REFRESH_TOKEN_COOKIE}=""')
    assert "Max-Age=0" in cookie
    assert f"Path={REFRESH_TOKEN_COOKIE_PATH}" in cookie
    assert "HttpOnly" in cookie
    assert client.cookies.get(REFRESH_TOKEN_COOKIE) is None

    # 쿠키가 지워졌으니 재발급은 401로 끝나요.
    assert client.post(REISSUE_PATH).status_code == 401


def test_logout_without_cookie_still_clears_cookie(client):
    response = client.post(LOGOUT_PATH)

    assert response.status_code == 204
    assert "Max-Age=0" in response.headers["set-cookie"]
