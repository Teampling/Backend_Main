from typing import Annotated
from uuid import UUID

from fastapi import Depends
from fastapi.security import OAuth2PasswordBearer

from app.core.database import DbSessionDep
from app.core.exceptions import AppError
from app.core.security import decode_token
from app.modules.member.models import Member
from app.modules.member.repository import MemberRepository
from app.modules.member.service import MemberService
from app.shared.enums import MemberRole
from app.shared.storage.oci_object_storage import OCIObjectStorageClientDep


#전체 흐름
#Client -> HTTP 요청 -> Router -> Service -> Repository -> DB

#MemberService를 모든 Member api 함수들에게 의존성 주입을 하기 위한 과정
def get_member_service(session: DbSessionDep, storage: OCIObjectStorageClientDep) -> MemberService:
    repository = MemberRepository(session)
    return MemberService(session, repository, storage)

#get_member_service() 실행하고 MemberService 만들어서 service에 넣어줘
MemberServiceDep = Annotated[MemberService, Depends(get_member_service)]

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/members/login")
oauth2_scheme_optional = OAuth2PasswordBearer(tokenUrl="/members/login", auto_error=False)

async def get_current_member(
        service: MemberServiceDep,
        token: Annotated[str, Depends(oauth2_scheme)],
) -> Member:
    try:
        payload = decode_token(token) #decode_token: 복호화
        member_id: str | None = payload.get("sub")
        if member_id is None:
            raise AppError.unauthorized("유효하지 않은 토큰이에요.")

        if payload.get("type") != "access":
            raise AppError.unauthorized("액세스 토큰이 아니에요.")

        member = await service.get(UUID(member_id), include_deleted=True)

        if member is None:
            raise AppError.unauthorized("존재하지 않는 사용자예요.")

        if member.is_deleted:
            raise AppError.unauthorized("삭제된 사용자예요.")

        # Pre-migration tokens have no version and belong to the initial session epoch.
        if payload.get("session_version", 0) != member.session_version:
            raise AppError.unauthorized()

        return member

    except AppError:
        raise
    except ValueError:
        raise AppError.unauthorized("유효하지 않은 토큰이에요. 다시 로그인해 주세요.")
    except Exception:
        raise AppError.unauthorized("인증에 실패했어요. 다시 로그인해 주세요.")

async def get_optional_current_member(
        service: MemberServiceDep,
        token: Annotated[str | None, Depends(oauth2_scheme_optional)] = None,
) -> Member | None:
    if token is None:
        return None
    try:
        return await get_current_member(service, token)
    except Exception:
        return None

CurrentMemberDep = Annotated[Member, Depends(get_current_member)]
OptionalMemberDep = Annotated[Member | None, Depends(get_optional_current_member)]

async def get_current_admin(
        current_member: CurrentMemberDep,
) -> Member:
    """
    현재 로그인한 사용자가 관리자인지 확인하는 의존성 주입 함수
    """
    if current_member.role != MemberRole.ADMIN:
        raise AppError.forbidden("관리자 권한이 필요해요.")
    return current_member

AdminMemberDep = Annotated[Member, Depends(get_current_admin)]