from datetime import UTC, datetime, timedelta

import jwt
from fastapi import APIRouter, Request, Response, status
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.api.deps import CurrentUser, DbSession, SettingsDep
from app.core.config import Settings
from app.core.email import render_email, send_email
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    LockedError,
    TooManyRequestsError,
    UnauthorizedError,
)
from app.core.mfa import decrypt_totp_secret, matching_totp_step
from app.core.security import (
    REFRESH_TOKEN,
    create_access_token,
    create_mfa_token,
    create_refresh_token,
    decode_token,
    hash_password,
    hash_token,
    new_opaque_token,
    verify_dummy_password,
    verify_password,
)
from app.models import ActionToken, MfaChallenge, RefreshToken, User
from app.models.token import PURPOSE_RESET_PASSWORD, PURPOSE_VERIFY_EMAIL
from app.schemas.auth import (
    ForgotPasswordRequest,
    LoginRequest,
    MeResponse,
    MessageResponse,
    ReauthenticateRequest,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TokenResponse,
    VerifyEmailRequest,
)
from app.schemas.mfa import MfaChallengeResponse
from app.schemas.user import UserRead
from app.services.audit import record_audit
from app.services.mfa import consume_recovery_code, consume_totp_step
from app.services.queue import enqueue_job

router = APIRouter(prefix="/auth", tags=["auth"])

REFRESH_COOKIE = "refresh_token"
REFRESH_COOKIE_PATH = "/api/v1/auth"


def _now() -> datetime:
    return datetime.now(UTC)


def _set_refresh_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        REFRESH_COOKIE,
        token,
        max_age=settings.refresh_token_days * 86_400,
        httponly=True,
        secure=settings.secure_cookies,
        samesite="strict",
        path=REFRESH_COOKIE_PATH,
    )


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(REFRESH_COOKIE, path=REFRESH_COOKIE_PATH)


def _store_refresh_token(
    db: AsyncSession,
    *,
    user: User,
    settings: Settings,
    request: Request,
    family_id: str | None = None,
) -> str:
    token, jti, expires_at = create_refresh_token(str(user.id), settings)
    db.add(
        RefreshToken(
            user_id=user.id,
            jti=jti,
            token_hash=hash_token(token),
            family_id=family_id or jti,
            expires_at=expires_at,
            ip=request.client.host if request.client else None,
            user_agent=(request.headers.get("user-agent") or "")[:255] or None,
        )
    )
    return token


async def _create_mfa_challenge_response(
    *,
    db: AsyncSession,
    user: User,
    request: Request,
    response: Response,
    settings: Settings,
    audit_outcome: str = "mfa_required",
) -> MfaChallengeResponse:
    if user.totp_secret_ciphertext is None:
        raise UnauthorizedError("MFA is not configured correctly")

    # Do not leave an older refresh cookie usable when the login flow is waiting
    # for a second factor. Revoke the presented refresh token before returning
    # a challenge-only response.
    raw_refresh = request.cookies.get(REFRESH_COOKIE)
    if raw_refresh:
        try:
            claims = decode_token(raw_refresh, settings, REFRESH_TOKEN)
        except jwt.InvalidTokenError:
            claims = None
        if claims is not None:
            stored = await db.scalar(
                select(RefreshToken).where(RefreshToken.jti == claims.get("jti"))
            )
            if stored is not None and stored.revoked_at is None:
                stored.revoked_at = _now()
                record_audit(
                    db,
                    action="auth.refresh_token.revoke",
                    outcome="mfa_challenge",
                    user_id=stored.user_id,
                    request=request,
                )

    _clear_refresh_cookie(response)
    user.reauthenticated_at = None
    mfa_token, jti, expires_at = create_mfa_token(str(user.id), settings)
    db.add(MfaChallenge(user_id=user.id, token_jti=jti, expires_at=expires_at))
    record_audit(
        db,
        action="auth.login",
        outcome=audit_outcome,
        user_id=user.id,
        request=request,
    )
    await db.commit()
    return MfaChallengeResponse(mfa_token=mfa_token)


def _token_response(user: User, access_token: str, settings: Settings) -> TokenResponse:
    return TokenResponse(
        access_token=access_token,
        expires_in=settings.access_token_minutes * 60,
        email_verified=user.is_verified,
    )


def _action_message(
    settings: Settings, user: User, purpose: str, raw_token: str
) -> dict:
    if purpose == PURPOSE_VERIFY_EMAIL:
        path = "verify-email"
        subject = "Verify your Task API email"
        action = "Verify"
    else:
        path = "reset-password"
        subject = "Reset your Task API password"
        action = "Reset"

    link = f"{settings.email_links_base_url}/{path}?token={raw_token}"
    return {
        "to": user.email,
        "subject": subject,
        "template": "action",
        "context": {
            "display_name": user.display_name,
            "action": action,
            "link": link,
        },
    }


async def _send_action_link(
    settings: Settings, user: User, purpose: str, raw_token: str
) -> None:
    message = _action_message(settings, user, purpose, raw_token)
    text, html = render_email(message["template"], message["context"])
    await run_in_threadpool(
        send_email, settings, user.email, message["subject"], text, html
    )


async def _issue_action_token(
    db: AsyncSession,
    *,
    user: User,
    purpose: str,
    ttl_minutes: int,
    settings: Settings,
) -> str:
    raw, token_hash = new_opaque_token()
    db.add(
        ActionToken(
            user_id=user.id,
            purpose=purpose,
            token_hash=token_hash,
            expires_at=_now() + timedelta(minutes=ttl_minutes),
        )
    )
    if settings.email_via_worker:
        message = _action_message(settings, user, purpose, raw)
        await enqueue_job(
            db,
            kind="email.send",
            owner_id=user.id,
            payload=message,
            total=1,
            max_attempts=settings.job_max_attempts,
        )
    else:
        await _send_action_link(settings, user, purpose, raw)
    return raw


@router.post(
    "/register",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
    summary="Register an unverified account",
)
async def register(
    payload: RegisterRequest, request: Request, db: DbSession, settings: SettingsDep
) -> User:
    email = str(payload.email)
    existing = await db.scalar(
        select(User).where(func.lower(User.email) == email.lower())
    )
    if existing is not None:
        raise ConflictError("A user with this email already exists")

    user = User(
        email=email,
        hashed_password=await run_in_threadpool(hash_password, payload.password),
        display_name=payload.display_name,
        full_name=payload.full_name,
        role="member",
        is_verified=False,
        is_active=True,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise ConflictError("A user with this email already exists") from None

    await _issue_action_token(
        db,
        user=user,
        purpose=PURPOSE_VERIFY_EMAIL,
        ttl_minutes=settings.email_token_minutes,
        settings=settings,
    )
    record_audit(
        db, action="user.register", outcome="success", user_id=user.id, request=request
    )
    await db.commit()
    await db.refresh(user)
    return user


@router.post(
    "/verify-email",
    response_model=MessageResponse,
    summary="Consume an email verification token",
)
async def verify_email(
    payload: VerifyEmailRequest, request: Request, db: DbSession
) -> MessageResponse:
    now = _now()
    token = await db.scalar(
        select(ActionToken).where(ActionToken.token_hash == hash_token(payload.token))
    )
    if (
        token is None
        or token.purpose != PURPOSE_VERIFY_EMAIL
        or token.used_at is not None
        or token.expires_at <= now
    ):
        raise BadRequestError("Invalid or expired verification token")

    user = await db.get(User, token.user_id)
    if user is None:
        raise BadRequestError("Invalid or expired verification token")

    user.is_verified = True
    token.used_at = now
    record_audit(
        db, action="email.verify", outcome="success", user_id=user.id, request=request
    )
    await db.commit()
    return MessageResponse(message="Email verified. You can sign in now.")


@router.post(
    "/login",
    response_model=TokenResponse | MfaChallengeResponse,
    summary="Exchange credentials for tokens",
)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
) -> TokenResponse | MfaChallengeResponse:
    email = str(payload.email)
    ip = request.client.host if request.client else "unknown"
    retry_after = await request.app.state.rate_limiter.hit(
        f"login:{ip}:{email.lower()}",
        settings.login_rate_limit_per_minute,
        window_seconds=60,
    )
    if retry_after is not None:
        raise TooManyRequestsError(
            "Too many login attempts. Try again later.",
            headers={"Retry-After": str(retry_after)},
        )

    user = await db.scalar(select(User).where(func.lower(User.email) == email.lower()))
    now = _now()

    if user is None:
        await run_in_threadpool(verify_dummy_password, payload.password)
        record_audit(db, action="auth.login", outcome="unknown_email", request=request)
        await db.commit()
        raise UnauthorizedError("Invalid email or password")

    if user.locked_until is not None and user.locked_until > now:
        seconds = int((user.locked_until - now).total_seconds()) + 1
        raise LockedError(
            "Account is temporarily locked after repeated failures.",
            headers={"Retry-After": str(seconds)},
        )

    if not await run_in_threadpool(
        verify_password, payload.password, user.hashed_password
    ):
        user.failed_login_count += 1
        if user.failed_login_count >= settings.max_login_attempts:
            user.locked_until = now + timedelta(minutes=settings.login_lock_minutes)
            outcome = "locked"
        else:
            outcome = "bad_password"
        record_audit(
            db, action="auth.login", outcome=outcome, user_id=user.id, request=request
        )
        await db.commit()
        raise UnauthorizedError("Invalid email or password")

    if not user.is_active:
        record_audit(
            db,
            action="auth.login",
            outcome="inactive",
            user_id=user.id,
            request=request,
        )
        await db.commit()
        raise UnauthorizedError("Account is disabled")

    if not user.is_verified:
        record_audit(
            db,
            action="auth.login",
            outcome="unverified",
            user_id=user.id,
            request=request,
        )
        await db.commit()
        raise ForbiddenError("Email address is not verified")

    user.failed_login_count = 0
    user.locked_until = None
    if user.totp_enabled:
        return await _create_mfa_challenge_response(
            db=db,
            user=user,
            request=request,
            response=response,
            settings=settings,
        )

    user.reauthenticated_at = _now()
    access_token, _ = create_access_token(str(user.id), user.role, settings)
    refresh_token = _store_refresh_token(
        db, user=user, settings=settings, request=request
    )
    record_audit(
        db, action="auth.login", outcome="success", user_id=user.id, request=request
    )
    await db.commit()
    _set_refresh_cookie(response, refresh_token, settings)
    return _token_response(user, access_token, settings)


@router.post(
    "/reauthenticate",
    response_model=MessageResponse,
    summary="Require a fresh password and MFA proof for sensitive account changes",
)
async def reauthenticate(
    payload: ReauthenticateRequest,
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    current_user: CurrentUser,
) -> MessageResponse:
    ip = request.client.host if request.client else "unknown"
    for key, limit in (
        (f"reauth:ip:{ip}", settings.login_rate_limit_per_minute),
        (f"reauth:user:{current_user.id}", settings.totp_rate_limit_per_minute),
    ):
        retry_after = await request.app.state.rate_limiter.hit(
            key, limit, window_seconds=60
        )
        if retry_after is not None:
            raise TooManyRequestsError(
                "Too many re-authentication attempts. Try again later.",
                headers={"Retry-After": str(retry_after)},
            )

    if not current_user.is_active or not await run_in_threadpool(
        verify_password, payload.password, current_user.hashed_password
    ):
        record_audit(
            db,
            action="auth.reauthenticate",
            outcome="failed",
            user_id=current_user.id,
            request=request,
        )
        await db.commit()
        raise UnauthorizedError("Re-authentication failed")

    if current_user.totp_enabled:
        if settings.totp_encryption_key is None:
            raise UnauthorizedError("MFA encryption is not configured")
        if payload.mfa_code is None or current_user.totp_secret_ciphertext is None:
            raise UnauthorizedError("A current MFA code is required")
        secret = decrypt_totp_secret(current_user.totp_secret_ciphertext, settings)
        step = matching_totp_step(secret, payload.mfa_code)
        if step is not None:
            consumed = await consume_totp_step(db, current_user.id, step)
        else:
            consumed = await consume_recovery_code(
                db, current_user.id, payload.mfa_code
            )
        if not consumed:
            raise UnauthorizedError("MFA code is invalid or already used")
    elif payload.mfa_code is not None:
        raise BadRequestError("MFA is not enabled for this account")

    current_user.reauthenticated_at = _now()
    record_audit(
        db,
        action="auth.reauthenticate",
        outcome="success",
        user_id=current_user.id,
        request=request,
    )
    await db.commit()
    return MessageResponse(message="Re-authentication valid for five minutes.")


@router.post("/refresh", response_model=TokenResponse, summary="Rotate a refresh token")
async def refresh(
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
    payload: RefreshRequest | None = None,
) -> TokenResponse:
    raw_token = (payload.refresh_token if payload else None) or request.cookies.get(
        REFRESH_COOKIE
    )
    if not raw_token:
        raise UnauthorizedError("Missing refresh token")

    try:
        claims = decode_token(raw_token, settings, REFRESH_TOKEN)
    except jwt.InvalidTokenError as exc:
        raise UnauthorizedError("Invalid or expired refresh token") from exc

    stored = await db.scalar(
        select(RefreshToken).where(RefreshToken.jti == claims["jti"])
    )
    if stored is None or stored.token_hash != hash_token(raw_token):
        raise UnauthorizedError("Invalid or expired refresh token")

    now = _now()
    if stored.revoked_at is not None:
        await db.execute(
            update(RefreshToken)
            .where(
                RefreshToken.family_id == stored.family_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        record_audit(
            db,
            action="auth.refresh_reuse",
            outcome="blocked",
            user_id=stored.user_id,
            request=request,
            detail={"family_id": stored.family_id},
        )
        await db.commit()
        _clear_refresh_cookie(response)
        raise UnauthorizedError(
            "Refresh token reuse detected; all sessions were revoked"
        )

    if stored.expires_at <= now:
        raise UnauthorizedError("Invalid or expired refresh token")

    user = await db.get(User, stored.user_id)
    if user is None or not user.is_active:
        raise UnauthorizedError("User is not active")

    new_token, new_jti, _ = create_refresh_token(str(user.id), settings)
    stored.revoked_at = now
    stored.replaced_by_jti = new_jti
    db.add(
        RefreshToken(
            user_id=user.id,
            jti=new_jti,
            token_hash=hash_token(new_token),
            family_id=stored.family_id,
            expires_at=now + timedelta(days=settings.refresh_token_days),
            ip=request.client.host if request.client else None,
            user_agent=(request.headers.get("user-agent") or "")[:255] or None,
        )
    )
    access_token, _ = create_access_token(str(user.id), user.role, settings)
    record_audit(
        db, action="auth.refresh", outcome="success", user_id=user.id, request=request
    )
    await db.commit()
    _set_refresh_cookie(response, new_token, settings)
    return _token_response(user, access_token, settings)


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke the refresh token in the cookie",
)
async def logout(
    request: Request, response: Response, db: DbSession, settings: SettingsDep
) -> Response:
    raw_token = request.cookies.get(REFRESH_COOKIE)
    if raw_token:
        try:
            claims = decode_token(raw_token, settings, REFRESH_TOKEN)
        except jwt.InvalidTokenError:
            claims = None
        if claims is not None:
            stored = await db.scalar(
                select(RefreshToken).where(RefreshToken.jti == claims["jti"])
            )
            if stored is not None and stored.revoked_at is None:
                stored.revoked_at = _now()
                user = await db.get(User, stored.user_id)
                if user is not None:
                    user.reauthenticated_at = None
                record_audit(
                    db,
                    action="auth.logout",
                    outcome="success",
                    user_id=stored.user_id,
                    request=request,
                )
                await db.commit()

    _clear_refresh_cookie(response)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.get("/me", response_model=MeResponse, summary="Read the current user")
async def me(current_user: CurrentUser) -> User:
    return current_user


@router.post(
    "/forgot-password",
    response_model=MessageResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Start a password reset (never reveals whether the email exists)",
)
async def forgot_password(
    payload: ForgotPasswordRequest,
    request: Request,
    db: DbSession,
    settings: SettingsDep,
) -> MessageResponse:
    user = await db.scalar(
        select(User).where(func.lower(User.email) == str(payload.email).lower())
    )
    if user is not None and user.is_active:
        await _issue_action_token(
            db,
            user=user,
            purpose=PURPOSE_RESET_PASSWORD,
            ttl_minutes=settings.password_reset_minutes,
            settings=settings,
        )
        record_audit(
            db,
            action="password.forgot",
            outcome="sent",
            user_id=user.id,
            request=request,
        )
        await db.commit()

    return MessageResponse(message="If the account exists, a reset link has been sent.")


@router.post(
    "/reset-password",
    response_model=MessageResponse,
    summary="Consume a reset token and revoke existing sessions",
)
async def reset_password(
    payload: ResetPasswordRequest, request: Request, db: DbSession
) -> MessageResponse:
    now = _now()
    token = await db.scalar(
        select(ActionToken).where(ActionToken.token_hash == hash_token(payload.token))
    )
    if (
        token is None
        or token.purpose != PURPOSE_RESET_PASSWORD
        or token.used_at is not None
        or token.expires_at <= now
    ):
        raise BadRequestError("Invalid or expired reset token")

    user = await db.get(User, token.user_id)
    if user is None:
        raise BadRequestError("Invalid or expired reset token")

    user.hashed_password = await run_in_threadpool(hash_password, payload.new_password)
    user.reauthenticated_at = None
    user.failed_login_count = 0
    user.locked_until = None
    token.used_at = now
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    record_audit(
        db, action="password.reset", outcome="success", user_id=user.id, request=request
    )
    await db.commit()
    return MessageResponse(message="Password updated. Sign in with the new password.")
