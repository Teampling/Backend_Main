import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.shared.schemas import ApiResponse

logger = logging.getLogger(__name__)

# 상태 코드별 기본 안내 문구. 내부 오류 원문은 사용자에게 노출하지 않아요.
_DEFAULT_MESSAGES = {
    400: "요청을 처리할 수 없어요. 입력 내용을 확인해 주세요.",
    401: "로그인이 필요해요. 다시 로그인해 주세요.",
    403: "이 작업을 할 권한이 없어요.",
    404: "요청한 정보를 찾을 수 없어요.",
    405: "지원하지 않는 요청 방식이에요.",
    409: "다른 변경과 겹쳐서 처리하지 못했어요. 새로고침 후 다시 시도해 주세요.",
    413: "파일이 너무 커요. 더 작은 파일로 다시 시도해 주세요.",
    422: "입력 내용을 확인해 주세요.",
    429: "요청이 너무 많아요. 잠시 후 다시 시도해 주세요.",
}

# pydantic 검증 오류 type -> 사용자 안내 문구
_VALIDATION_MESSAGES = {
    "missing": "필수 입력 항목이에요.",
    "string_too_short": "입력이 너무 짧아요.",
    "string_too_long": "입력이 너무 길어요.",
    "string_pattern_mismatch": "입력 형식이 올바르지 않아요.",
    "value_error": "입력값이 올바르지 않아요.",
    "int_parsing": "숫자로 입력해 주세요.",
    "float_parsing": "숫자로 입력해 주세요.",
    "bool_parsing": "입력값이 올바르지 않아요.",
    "datetime_parsing": "날짜와 시간 형식이 올바르지 않아요.",
    "date_parsing": "날짜 형식이 올바르지 않아요.",
    "uuid_parsing": "입력값이 올바르지 않아요.",
    "list_type": "입력값이 올바르지 않아요.",
    "dict_type": "입력값이 올바르지 않아요.",
    "greater_than": "입력값이 너무 작아요.",
    "greater_than_equal": "입력값이 너무 작아요.",
    "less_than": "입력값이 너무 커요.",
    "less_than_equal": "입력값이 너무 커요.",
    "enum": "선택할 수 없는 값이에요.",
    "extra_forbidden": "허용되지 않은 항목이 포함되어 있어요.",
    "json_invalid": "요청 형식이 올바르지 않아요.",
}


def _is_korean(text: str) -> bool:
    return any("가" <= ch <= "힣" for ch in text)


def _validation_errors(exc: RequestValidationError) -> list[dict]:
    errors = []
    for error in exc.errors():
        loc = [str(part) for part in error.get("loc", ()) if part not in ("body", "query", "path")]
        message = _VALIDATION_MESSAGES.get(error.get("type", ""))
        if message is None:
            raw = str(error.get("msg", ""))
            # 스키마에서 직접 지정한 한국어 메시지는 그대로 보여줍니다.
            message = raw if _is_korean(raw) else "입력값이 올바르지 않아요."
        errors.append({"field": ".".join(loc), "message": message})
    return errors


# 오류가 터졌을 때 자동으로 API 응답 형태에 맞춰서 응답할 수 있게 해주는 handler
def register_exception_handlers(app: FastAPI):

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        if isinstance(exc.detail, dict):
            code = exc.detail.get("code", "HTTP_ERROR")
            message = exc.detail.get("message") or _DEFAULT_MESSAGES.get(
                exc.status_code, "요청을 처리하지 못했어요. 잠시 후 다시 시도해 주세요."
            )
            data = exc.detail.get("data")
        else:
            code = {
                401: "UNAUTHORIZED",
                403: "FORBIDDEN",
                404: "NOT_FOUND",
            }.get(exc.status_code, "HTTP_ERROR")
            detail = str(exc.detail or "")
            # 프레임워크가 만든 영문 기본 문구는 한국어 안내로 바꿉니다.
            message = detail if _is_korean(detail) else _DEFAULT_MESSAGES.get(
                exc.status_code, "요청을 처리하지 못했어요. 잠시 후 다시 시도해 주세요."
            )
            data = None

        body = ApiResponse(code=code, message=message, data=data)
        return JSONResponse(status_code=exc.status_code, content=body.model_dump())

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        errors = _validation_errors(exc)
        first = errors[0]["message"] if errors else "입력 내용을 확인해 주세요."
        body = ApiResponse(
            code="VALIDATION_ERROR",
            message=f"입력 내용을 확인해 주세요. {first}",
            data=errors,
        )
        return JSONResponse(status_code=422, content=body.model_dump())

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        logger.exception("처리되지 않은 서버 오류: %s %s", request.method, request.url.path)
        body = ApiResponse(
            code="INTERNAL_SERVER_ERROR",
            message="서버에서 문제가 생겼어요. 잠시 후 다시 시도해 주세요.",
            data=None,
        )
        return JSONResponse(status_code=500, content=body.model_dump())
