#resolver
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Path, Query, Depends, Request, Response, status, UploadFile
from fastapi.params import File
from fastapi.security import OAuth2PasswordRequestForm

from app.core.exceptions import AppError
from app.modules.member.cookies import (
    REFRESH_TOKEN_COOKIE,
    set_refresh_token_cookie,
    clear_refresh_token_cookie,
)
from app.modules.member.dependencies import CurrentMemberDep, MemberServiceDep, AdminMemberDep
from app.modules.member.schemas import (
    MemberCreateIn, MemberOut, MemberSettings, MemberUpdateIn, TokenOut, RefreshTokenIn,
    PasswordResetRequestIn, PasswordResetConfirmIn,
    SignupVerifyRequestIn, SignupVerifyConfirmIn, MemberRoleUpdateIn
)
from app.shared.schemas import ApiResponse, PageOut
from app.shared.utils.form import as_form

#prefix: 앞에 공통적으로 들어갈 경로명
#tags: Swagger에서 API를 분류할 때 사용하는 것
router = APIRouter(prefix="/members", tags=["Member"])

#회원 목록 조회 API를 만드는 코드
@router.get(
    path="",
    #응답 구조: ApiResponse - data: PageOut - items: MemberOut 리스트
    response_model=ApiResponse[PageOut[MemberOut]],
    summary="회원 목록 조회",
    description="키워드, 페이지, 사이즈 조건으로 회원 목록을 조회해요.",
)
async def list_members(
        service: MemberServiceDep,
        admin: AdminMemberDep,
        keyword: Annotated[str | None, Query(description="검색 키워드", example="쏴리쏭")] = None,
        #ge: 이상, le: 이하
        page: Annotated[int,Query(ge=1, description="페이지 번호")] = 1,
        size: Annotated[int, Query(ge=1, le=100, description="페이지 크기")] = 50,
        include_deleted: Annotated[bool, Query(description="soft delete된 데이터 포함 여부")] = False,
):
    result = await service.list(
        keyword=keyword,
        page=page,
        size=size,
        include_deleted=include_deleted,
    )

    #응답 만드는 부분
    return ApiResponse(
        code="MEMBER_LIST_FETCHED",
        message="member 목록 조회 성공",
        #페이지 구조 생성
        data=PageOut[MemberOut](
            #DB 객체 -> API 응답용 모델로 변환
            #DB 모델 그대로 보내면 위험함: 불필요한 필드 포함, 보안 문제
            #그래서 Member -> MemberOut으로 변환
            items=[MemberOut.model_validate(item) for item in result["items"]],
            page=result["page"],
            size=result["size"],
            total=result["total"],
        ),
    )

@router.get(
    path="/search",
    response_model=ApiResponse[MemberOut],
    summary="이메일로 회원 검색",
    description="초대를 위해 이메일 주소와 정확히 일치하는 회원을 검색해요.",
)
async def search_member(
        service: MemberServiceDep,
        current_member: CurrentMemberDep,
        email: Annotated[str, Query(..., description="검색할 이메일", example="test@example.com")],
):
    member = await service.get_by_email(email)
    return ApiResponse.success(
        code="MEMBER_FOUND",
        message="회원을 찾았어요.",
        data=MemberOut.model_validate(member)
    )

@router.get(
    path="/me",
    response_model=ApiResponse[MemberOut],
    summary="내 정보 조회",
    description="현재 로그인한 회원의 정보를 조회해요."
)
async def get_my_info(
        current_member: CurrentMemberDep,
):
    return ApiResponse.success(
        code="MEMBER_FETCHED",
        message="내 정보 조회 성공",
        data=MemberOut.model_validate(current_member)
    )

@router.put("/me/settings", response_model=ApiResponse[MemberSettings], summary="내 알림 표시 설정 저장")
async def save_my_settings(data: MemberSettings, current_member: CurrentMemberDep,
                           service: MemberServiceDep, response: Response):
    saved = await service.save_settings(current_member, data)
    response.headers["Cache-Control"] = "private, no-store"
    return ApiResponse.success(data=saved, code="MEMBER_SETTINGS_SAVED", message="알림 표시 설정 저장 성공")


@router.get("/me/settings", response_model=ApiResponse[MemberSettings], summary="내 알림 표시 설정 조회")
async def get_my_settings(current_member: CurrentMemberDep, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return ApiResponse.success(
        code="MEMBER_SETTINGS_FETCHED",
        message="알림 표시 설정 조회 성공",
        data=MemberSettings(
            hidden_categories=current_member.hidden_categories,
            unread_only=current_member.unread_only,
            version=current_member.settings_version,
        ),
    )


#path: 경로, response_model: Swagger에서 보여줄 응답 예시 형태
#summary: Swagger에서 보여줄 간단한 API 설명
#description: Swagger에서 보여줄 상세한 API 설명
@router.get(
    path="/{member_id}",
    response_model=ApiResponse[MemberOut],
    summary="멤버 단건 조회",
    description="member ID에 해당하는 멤버의 상세 정보를 조회해요.",
)
#DbSessionDep: DB 접속 정보
#Path: 경로 변수에게 설명을 추가할 수 있도록 하는 것
#Query: 쿼리 파라미터 변수에게 설명을 추가할 수 있도록 하는 것
#쿼리 파라미터: ex) /items?username=sujin&page=2라고 한다면 username과 page가 쿼리 파라미터
async def get_member(
        service: MemberServiceDep,
        member_id: Annotated[UUID, Path(..., description="조회할 member의 id")],
        include_deleted: Annotated[bool, Query(description="soft delete된 데이터 포함 여부")] = False,
):
    #service = MemberService(session) new 하는 과정 다 없어짐
    member = await service.get(member_id, include_deleted=include_deleted)
    return ApiResponse.success(
        code="MEMBER_FETCHED",
        message="Member 조회 성공",
        data=member
    )

@router.post(
    path="/signup",
    response_model=ApiResponse[MemberOut],
    status_code=status.HTTP_201_CREATED,
    summary="회원 생성",
    description="회원가입 기능이에요.",
)
async def create_member(
        service: MemberServiceDep,
        data: Annotated[MemberCreateIn, Depends(as_form(MemberCreateIn))],
        profile_file: Annotated[UploadFile | None, File(description="업로드할 프로필 이미지 파일")] = None,
):
    created = await service.create(data, profile_file=profile_file)
    return ApiResponse.success(
        code="MEMBER_CREATED",
        message="회원가입 성공",
        data=MemberOut.model_validate(created)
    )

@router.patch(
    path="/{member_id}",
    response_model=ApiResponse[MemberOut],
    summary="회원 정보 수정",
    description="회원 정보 수정 기능이에요."
)
async def update_member(
        #요청 들어오면 service = get_member_service() 자동 실행
        #->update_member(data, service, member_id) 이렇게 넣어줌
        #즉, MemberService 객체를 자동으로 만들어서 service에 넣어줘라는 뜻
        service: MemberServiceDep,
        current_member: CurrentMemberDep,
        #이건 URL에서 받는 UUID(Path에서 가져옴) 라고 알려주는 거
        member_id: Annotated[UUID, Path(description="수정할 member의 ID")],
        #요청 JSON → (검증 + 파싱) → MemberUpdateIn 객체 → data로 들어옴
        #data는 검증 완료 된 Pydantic 객체
        data: Annotated[MemberUpdateIn, Depends(as_form(MemberUpdateIn))],
        profile_file: Annotated[UploadFile | None, File(description="업로드할 프로필 이미지 파일")] = None,
):
    #DB 수정 → 수정된 객체 받음
    updated = await service.update(
        target_member_id=member_id,
        actor=current_member,
        data=data,
        profile_file=profile_file,
    )
    return ApiResponse.success(
        code="MEMBER_UPDATED",
        message="member 수정 성공",
        #밑에 과정 하는 이유
        #updated는 보통 SQLAlchemy 같은 ORM 객체인데 이걸 그대로 반영하면 Json 변환 안 되고, 내부 필드 노출 위험
        #그래서 밑에 과정을 함. 이 ORM 객체를 MemberOut 형태로 검증 + 변환해달라는 의미.
        data=MemberOut.model_validate(updated),
        #응답용 데이터로 변환 (필터링 + 검증)
    )

@router.patch(
    path="/{member_id}/role",
    response_model=ApiResponse[MemberOut],
    summary="회원 권한 수정",
    description="관리자가 특정 회원의 권한을 수정해요."
)
async def update_member_role(
        service: MemberServiceDep,
        admin: AdminMemberDep,
        member_id: Annotated[UUID, Path(description="권한을 수정할 member ID")],
        data: MemberRoleUpdateIn,
):
    updated = await service.update_role(member_id=member_id, role=data.role)
    return ApiResponse.success(
        code="MEMBER_ROLE_UPDATED",
        message="회원 권한 수정 성공",
        data=MemberOut.model_validate(updated)
    )

#model_dump()와 model_validated() 차이점
#model_dump(): Pydantic → dict(Json 형태)
#언제 할까?: DB에 넣을 때, PATCH 할 때 (exclude_unset=True), JSON 응답 만들 때
#model_validate(): 아무 데이터 → Pydantic 객체로 검증해서 만들어줌, ORM에서도 가능
#즉, model_dump()는 밖으로 꺼냄(요청), model_validated()는 안으로 넣음(응답)

@router.delete(
    path="/{member_id}",
    response_model=ApiResponse[None],
    summary="회원 삭제",
    description="기존 회원을 삭제해요. hard가 true면 완전 삭제, false면 soft delete 처리해요.",
)
async def delete_member(
        response: Response,
        service: MemberServiceDep,
        current_member: CurrentMemberDep,
        member_id: Annotated[UUID, Path(description="삭제할 회원의 ID")],
        hard: Annotated[bool, Query(description="true면 hard delete, false면 soft delete", example=False)] = False,
):
    withdrawing = current_member.id == member_id
    await service.delete(
        target_member_id=member_id,
        actor=current_member,
        hard=hard
    )
    if withdrawing:
        clear_refresh_token_cookie(response)
    return ApiResponse.success(
        code="MEMBER_DELETED",
        message="member 삭제 성공",
        data=None
    )

@router.patch(
    path="/{member_id}/restore",
    response_model=ApiResponse[MemberOut],
    summary="회원 복구",
    description="관리자가 soft delete 된 회원을 복구해요."
)
async def restore_member(
        service: MemberServiceDep,
        admin: AdminMemberDep,
        member_id: Annotated[UUID, Path(description="복구할 member ID")],
):
    #밑 코드에서 일어나는 일
    #member 조회, 삭제된 상태인지 체크, is_deleted = False, deleted_at = None, commit, 최신 상태 반환
    #즉, 삭제 상태 -> 정상 상태로 되돌림
    restored = await service.restore(member_id)
    return ApiResponse.success(
        code="MEMBER_RESTORED",
        message="member 복구 성공",
        #ORM 객체 -> 응답용 Pydantic 모델로 변환
        #이 과정을 왜 하냐면...
        #restored는 SQLAlchemy 객체(DB 모델)이고, API 응답은 Pydantic 모델(Json용)이어서
        #쉽게 해서.. Member(DB용) -> MemberOut(응답용)
        data=MemberOut.model_validate(restored)
    )

@router.post(
    path="/login",
    response_model=TokenOut,
    summary="로그인",
    description="이메일과 비밀번호를 통해 로그인해요. refresh 토큰은 HttpOnly 쿠키로도 내려줘요."
)
async def login_member(
        service: MemberServiceDep,
        form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
        response: Response,
):
    tokens = await service.login(form_data.username, form_data.password)
    set_refresh_token_cookie(response, tokens["refresh_token"])

    return TokenOut(**tokens)

@router.post(
    path="/reissue",
    response_model=TokenOut,
    summary="refresh 토큰 재발급",
    description="refresh 토큰으로 새로운 access 토큰과 refresh 토큰을 재발급해요. "
                "요청 본문의 refresh 토큰이 있으면 본문을, 없으면 HttpOnly 쿠키의 refresh 토큰을 사용해요."
)
async def reissue_refresh_token(
        service: MemberServiceDep,
        request: Request,
        response: Response,
        data: Annotated[RefreshTokenIn | None, Body()] = None,
):
    # 기존 본문 기반 클라이언트가 보낸 토큰을 우선하고, 없을 때만 쿠키를 써요.
    refresh_token = (
        data.refresh_token if data is not None else None
    ) or request.cookies.get(REFRESH_TOKEN_COOKIE)
    if not refresh_token:
        raise AppError.unauthorized("refresh 토큰이 없어요. 다시 로그인해 주세요.")

    tokens = await service.reissue(refresh_token)
    set_refresh_token_cookie(response, tokens["refresh_token"])
    return TokenOut(**tokens)

@router.post(
    path="/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="로그아웃",
    description="refresh 토큰 HttpOnly 쿠키를 지워요."
)
async def logout_member(
        response: Response,
):
    clear_refresh_token_cookie(response)

# 회원가입 이메일 인증 요청 (인증 코드 발송)
@router.post(
    path="/signup/verify/request",
    response_model=ApiResponse[None],
    summary="회원가입 이메일 인증 요청",
    description="회원가입 전 이메일 중복 확인 및 인증 코드를 발송해요."
)
async def request_signup_verification(
        service: MemberServiceDep,
        data: SignupVerifyRequestIn,
):
    await service.request_signup_verification(data.email)
    return ApiResponse.success(
        code="SIGNUP_VERIFY_CODE_SENT",
        message="인증 코드가 이메일로 발송됐어요.",
        data=None
    )

# 회원가입 이메일 인증 확인 (코드 검증)
@router.post(
    path="/signup/verify/confirm",
    response_model=ApiResponse[None],
    summary="회원가입 이메일 인증 확인",
    description="인증 코드를 검증하고 회원가입 가능한 상태로 표시해요."
)
async def confirm_signup_verification(
        service: MemberServiceDep,
        data: SignupVerifyConfirmIn,
):
    await service.confirm_signup_verification(
        email=data.email,
        code=data.code
    )
    return ApiResponse.success(
        code="SIGNUP_VERIFY_SUCCESS",
        message="이메일 인증이 완료됐어요.",
        data=None
    )

# 비밀번호 재설정 요청 (인증 코드 이메일 발송)
@router.post(
    path="/password/reset/request",
    response_model=ApiResponse[None],
    summary="비밀번호 재설정 요청",
    description="이메일로 6자리 인증 코드를 발송해요."
)
async def request_password_reset(
        service: MemberServiceDep,
        data: PasswordResetRequestIn,
):
    await service.request_password_reset(data.email)
    return ApiResponse.success(
        code="PASSWORD_RESET_CODE_SENT",
        message="인증 코드가 이메일로 발송됐어요.",
        data=None
    )

# 비밀번호 재설정 확정 (코드 검증 + 새 비밀번호 설정)
@router.post(
    path="/password/reset/confirm",
    response_model=ApiResponse[None],
    summary="비밀번호 재설정 확정",
    description="이메일과 인증 코드, 새 비밀번호를 받아 비밀번호를 변경해요."
)
async def confirm_password_reset(
        service: MemberServiceDep,
        data: PasswordResetConfirmIn,
):
    await service.confirm_password_reset(
        email=data.email,
        code=data.code,
        new_password=data.new_password
    )
    return ApiResponse.success(
        code="PASSWORD_RESET_SUCCESS",
        message="비밀번호가 성공적으로 변경됐어요.",
        data=None
    )