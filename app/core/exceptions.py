from fastapi import HTTPException

from starlette import status


def _object_particle(word: str) -> str:
    """받침 유무에 따라 목적격 조사 을/를을 고릅니다."""
    if not word:
        return "을"
    last = word[-1]
    if "가" <= last <= "힣":
        return "을" if (ord(last) - 0xAC00) % 28 else "를"
    return "을"


class AppError(HTTPException):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(status_code=status_code, detail={"code": code, "message": message, "data": None})

    @staticmethod
    def bad_request(message="요청을 처리할 수 없어요. 입력 내용을 확인해 주세요."):
        return AppError(status.HTTP_400_BAD_REQUEST, "BAD_REQUEST", message)

    @staticmethod
    def unauthorized(message="로그인이 필요해요. 다시 로그인해 주세요."):
        return AppError(status.HTTP_401_UNAUTHORIZED, "UNAUTHORIZED", message)

    @staticmethod
    def forbidden(message="이 작업을 할 권한이 없어요."):
        return AppError(status.HTTP_403_FORBIDDEN, "FORBIDDEN", message)

    @staticmethod
    def not_found(entity="요청한 정보"):
        return AppError(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            f"{entity}{_object_particle(entity)} 찾을 수 없어요.",
        )

    @staticmethod
    def internal_server_error(message="서버에서 문제가 생겼어요. 잠시 후 다시 시도해 주세요."):
        return AppError(status.HTTP_500_INTERNAL_SERVER_ERROR, "INTERNAL_SERVER_ERROR", message)
