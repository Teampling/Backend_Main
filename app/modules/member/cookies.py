"""refresh_token HttpOnly 쿠키 설정 도우미.

브라우저는 외부 주소(`/api/members/...`) 기준으로 쿠키 경로를 판단한다.
운영 nginx와 Vite 개발 프록시 모두 `/api`를 떼고 백엔드로 넘기므로,
외부에서 보이는 인증 경로에 맞춰 `path="/api/members"`로 제한한다.
"""

from fastapi import Response

from app.core.config import settings

REFRESH_TOKEN_COOKIE = "refresh_token"
REFRESH_TOKEN_COOKIE_PATH = "/api/members"


def _secure() -> bool:
    """HTTPS 운영 환경에서만 Secure 속성을 붙인다. (로컬·테스트는 HTTP 허용)"""
    return settings.APP_ENV == "production"


def _max_age() -> int:
    return settings.REFRESH_TOKEN_DAYS * 24 * 60 * 60


def set_refresh_token_cookie(response: Response, refresh_token: str) -> None:
    response.set_cookie(
        key=REFRESH_TOKEN_COOKIE,
        value=refresh_token,
        max_age=_max_age(),
        path=REFRESH_TOKEN_COOKIE_PATH,
        secure=_secure(),
        httponly=True,
        samesite="lax",
    )


def clear_refresh_token_cookie(response: Response) -> None:
    response.delete_cookie(
        key=REFRESH_TOKEN_COOKIE,
        path=REFRESH_TOKEN_COOKIE_PATH,
        secure=_secure(),
        httponly=True,
        samesite="lax",
    )
