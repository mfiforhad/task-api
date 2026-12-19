from datetime import UTC, datetime
from uuid import UUID

import jwt
from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import delete, update
from starlette.concurrency import run_in_threadpool

from app.api.deps import DbSession, RecentReauthenticatedUser, SettingsDep
from app.api.v1.auth import (
    _clear_refresh_cookie,
    _set_refresh_cookie,
    _store_refresh_token,
    _token_response,
)
from app.core.exceptions import ConflictError, TooManyRequestsError, UnauthorizedError
from app.core.mfa import (
    decrypt_totp_secret,
    encrypt_totp_secret,
    matching_totp_step,
    new_recovery_codes,
    new_totp_secret,
    provisioning_uri,
)
from app.core.security import (
    MFA_TOKEN,
    create_access_token,
    decode_token,
    hash_password,
)
from app.models import MfaRecoveryCode, RefreshToken, User
from app.schemas.auth import MessageResponse, TokenResponse
from app.schemas.mfa import MfaEnableRequest, MfaSetupResponse, MfaVerifyRequest
from app.services.audit import record_audit
from app.services.mfa import (
    consume_mfa_challenge,
    consume_recovery_code,
    consume_totp_step,
)

router = APIRouter(prefix="/auth/mfa", tags=["auth"])


async def _rate_limit(request: Request, key: str, limit: int) -> None:
    retry_after = await request.app.state.rate_limiter.hit(
        key, limit, window_seconds=60
    )
    if retry_after is not None:
        raise TooManyRequestsError(
            "Too many MFA attempts. Try again later.",
            headers={"Retry-After": str(retry_after)},
        )


@router.post("/setup", response_model=MfaSetupResponse)
async def setup(
    request: Request,
    current_user: RecentReauthenticatedUser,
    db: DbSession,
    settings: SettingsDep,
) -> MfaSetupResponse:
    if settings.totp_encryption_key is None:
        raise HTTPException(status_code=503, detail="TOTP encryption is not configured")
    if current_user.totp_enabled:
        raise ConflictError("MFA is already enabled")
    ip = request.client.host if request.client else "unknown"
    await _rate_limit(
        request,
        f"mfa:setup:{current_user.id}:{ip}",
        settings.totp_rate_limit_per_minute,
    )

    secret = new_totp_secret()
    current_user.totp_secret_ciphertext = encrypt_totp_secret(secret, settings)
    current_user.totp_last_used_step = None
    record_audit(
        db,
        action="mfa.setup",
        outcome="started",
        user_id=current_user.id,
        request=request,
    )
    await db.commit()
    return MfaSetupResponse(
        provisioning_uri=provisioning_uri(secret, current_user.email)
    )


@router.post("/enable")
async def enable(
    payload: MfaEnableRequest,
    request: Request,
    response: Response,
    current_user: RecentReauthenticatedUser,
    db: DbSession,
    settings: SettingsDep,
) -> dict[str, list[str]]:
    if current_user.totp_enabled or current_user.totp_secret_ciphertext is None:
        raise ConflictError("Start MFA setup before enabling it")
    ip = request.client.host if request.client else "unknown"
    await _rate_limit(
        request,
        f"mfa:enable:{current_user.id}:{ip}",
        settings.totp_rate_limit_per_minute,
    )

    if settings.totp_encryption_key is None:
        raise HTTPException(status_code=503, detail="TOTP encryption is not configured")
    secret = decrypt_totp_secret(current_user.totp_secret_ciphertext, settings)
    step = matching_totp_step(secret, payload.code)
    if step is None or not await consume_totp_step(db, current_user.id, step):
        raise UnauthorizedError("Invalid or already-used authenticator code")

    current_user.totp_enabled = True
    current_user.reauthenticated_at = None
    await db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.user_id == current_user.id, RefreshToken.revoked_at.is_(None)
        )
        .values(revoked_at=datetime.now(UTC))
    )
    _clear_refresh_cookie(response)
    codes = new_recovery_codes()
    for code in codes:
        code_hash = await run_in_threadpool(hash_password, code)
        db.add(MfaRecoveryCode(user_id=current_user.id, code_hash=code_hash))
    record_audit(
        db,
        action="mfa.enable",
        outcome="success",
        user_id=current_user.id,
        request=request,
    )
    await db.commit()
    return {"recovery_codes": codes}


@router.post("/verify", response_model=TokenResponse)
async def verify(
    payload: MfaVerifyRequest,
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
) -> TokenResponse:
    ip = request.client.host if request.client else "unknown"
    await _rate_limit(request, f"mfa:ip:{ip}", settings.totp_rate_limit_per_minute * 3)
    try:
        claims = decode_token(payload.mfa_token, settings, MFA_TOKEN)
        user_id = UUID(claims["sub"])
        token_jti = str(claims["jti"])
    except (jwt.InvalidTokenError, KeyError, TypeError, ValueError) as exc:
        raise UnauthorizedError("Invalid or expired MFA challenge") from exc

    await _rate_limit(
        request, f"mfa:user:{user_id}", settings.totp_rate_limit_per_minute
    )
    user = await db.get(User, user_id)
    if (
        user is None
        or not user.is_active
        or not user.is_verified
        or not user.totp_enabled
        or user.totp_secret_ciphertext is None
    ):
        raise UnauthorizedError("Invalid or expired MFA challenge")

    secret = decrypt_totp_secret(user.totp_secret_ciphertext, settings)
    step = matching_totp_step(secret, payload.code)
    if step is not None:
        factor_consumed = await consume_totp_step(db, user.id, step)
    else:
        factor_consumed = await consume_recovery_code(db, user.id, payload.code)
    if not factor_consumed:
        raise UnauthorizedError("MFA code is invalid or already used")

    if not await consume_mfa_challenge(db, user.id, token_jti):
        raise UnauthorizedError("MFA challenge is expired or already used")

    user.failed_login_count = 0
    user.locked_until = None
    user.reauthenticated_at = datetime.now(UTC)
    access_token, _ = create_access_token(str(user.id), user.role, settings)
    refresh_token = _store_refresh_token(
        db, user=user, settings=settings, request=request
    )
    record_audit(
        db, action="auth.login", outcome="success_mfa", user_id=user.id, request=request
    )
    await db.commit()
    _set_refresh_cookie(response, refresh_token, settings)
    return _token_response(user, access_token, settings)


@router.post("/recovery-codes/regenerate")
async def regenerate_recovery_codes(
    request: Request,
    current_user: RecentReauthenticatedUser,
    db: DbSession,
    settings: SettingsDep,
) -> dict[str, list[str]]:
    if not current_user.totp_enabled:
        raise ConflictError("MFA is not enabled")

    ip = request.client.host if request.client else "unknown"
    await _rate_limit(
        request,
        f"mfa:recovery-codes:{current_user.id}:{ip}",
        settings.totp_rate_limit_per_minute,
    )

    # A fresh password + MFA proof authorizes exactly one sensitive operation.
    current_user.reauthenticated_at = None
    await db.execute(
        delete(MfaRecoveryCode).where(MfaRecoveryCode.user_id == current_user.id)
    )
    codes = new_recovery_codes()
    for code in codes:
        code_hash = await run_in_threadpool(hash_password, code)
        db.add(MfaRecoveryCode(user_id=current_user.id, code_hash=code_hash))

    record_audit(
        db,
        action="mfa.recovery_codes.regenerate",
        outcome="success",
        user_id=current_user.id,
        request=request,
    )
    await db.commit()
    return {"recovery_codes": codes}


@router.post("/disable", response_model=MessageResponse)
async def disable(
    request: Request,
    response: Response,
    current_user: RecentReauthenticatedUser,
    db: DbSession,
) -> MessageResponse:
    current_user.totp_enabled = False
    current_user.totp_secret_ciphertext = None
    current_user.totp_last_used_step = None
    current_user.reauthenticated_at = None
    await db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.user_id == current_user.id, RefreshToken.revoked_at.is_(None)
        )
        .values(revoked_at=datetime.now(UTC))
    )
    _clear_refresh_cookie(response)
    await db.execute(
        delete(MfaRecoveryCode).where(MfaRecoveryCode.user_id == current_user.id)
    )
    record_audit(
        db,
        action="mfa.disable",
        outcome="success",
        user_id=current_user.id,
        request=request,
    )
    await db.commit()
    return MessageResponse(message="Multi-factor authentication disabled.")
