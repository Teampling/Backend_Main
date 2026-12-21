from typing import Annotated

from fastapi import APIRouter, Body, Depends, Request, Response, status
from fastapi.security import OAuth2PasswordRequestForm

from app.core.exceptions import AppError
from app.modules.member.cookies import (
    REFRESH_TOKEN_COOKIE,
    set_refresh_token_cookie,
    clear_refresh_token_cookie,
)
from app.modules.member.dependencies import MemberServiceDep
from app.modules.member.schemas import (
    TokenOut,
    RefreshTokenIn,
    PasswordResetRequestIn,
    PasswordResetConfirmIn,
    SignupVerifyRequestIn,
    SignupVerifyConfirmIn,
)
from app.shared.schemas import ApiResponse

router = APIRouter()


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
