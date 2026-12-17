"""오류 응답이 사용자용 한국어 문구로 나가는지 검증합니다. DB가 필요 없는 단위 테스트입니다."""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from app.core.exception_handler import register_exception_handlers
from app.core.exceptions import AppError


class _Payload(BaseModel):
    name: str = Field(min_length=2)
    count: int


def _client() -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)

    @app.post("/items")
    def create_item(payload: _Payload):
        return {"ok": True}

    @app.get("/missing-thing")
    def missing_thing():
        raise AppError.not_found("프로젝트")

    @app.get("/boom")
    def boom():
        raise RuntimeError("internal detail that must not leak")

    return TestClient(app, raise_server_exceptions=False)


def test_validation_error_is_korean_and_sanitized():
    response = _client().post("/items", json={})
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "VALIDATION_ERROR"
    assert "Invalid request" not in body["message"]
    assert "입력" in body["message"]
    assert body["data"]
    for error in body["data"]:
        assert set(error) == {"field", "message"}
        assert "Field required" not in error["message"]


def test_not_found_message_uses_natural_particle():
    response = _client().get("/missing-thing")
    assert response.status_code == 404
    assert response.json()["message"] == "프로젝트를 찾을 수 없어요."


def test_unknown_route_message_is_korean():
    response = _client().get("/no-such-route")
    assert response.status_code == 404
    assert response.json()["message"] == "요청한 정보를 찾을 수 없어요."


def test_unhandled_error_does_not_leak_internal_detail():
    response = _client().get("/boom")
    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "INTERNAL_SERVER_ERROR"
    assert "internal detail" not in body["message"]
    assert "다시 시도" in body["message"]
