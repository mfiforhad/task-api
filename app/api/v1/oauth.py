from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import httpx
import jwt
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app.api.deps import DbSession, HttpClient, RecentReauthenticatedUser, SettingsDep
from app.api.v1.auth import (
    _create_mfa_challenge_response,
    _set_refresh_cookie,
    _store_refresh_token,
    _token_response,
)
from app.core.config import Settings
from app.core.exceptions import ConflictError, TooManyRequestsError, UnauthorizedError
from app.core.mfa import decrypt_code_verifier, encrypt_code_verifier
from app.core.security import create_access_token, hash_password, hash_token
from app.models import OAuthState, User
from app.schemas.auth import MessageResponse, TokenResponse
from app.schemas.mfa import MfaChallengeResponse
from app.services.audit import record_audit

router = APIRouter(prefix="/auth/oauth", tags=["auth"])
EMAIL_ADAPTER = TypeAdapter(EmailStr)


def _oidc_callback_path(settings: Settings) -> str:
    return f"{settings.api_v1_prefix.rstrip('/')}/auth/oauth/callback"


def _clear_oidc_state_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie("oidc_state", path=_oidc_callback_path(settings))


def _now() -> datetime:
    return datetime.now(UTC)


def _oidc_configured(settings: Settings) -> tuple[str, str, str, str]:
    if not all(
        (
            settings.oidc_issuer,
            settings.oidc_client_id,
            settings.oidc_client_secret,
            settings.oidc_redirect_uri,
        )
    ):
        raise HTTPException(status_code=503, detail="OIDC login is not configured")
    assert settings.oidc_issuer is not None
    assert settings.oidc_client_id is not None
    assert settings.oidc_client_secret is not None
    assert settings.oidc_redirect_uri is not None
    return (
        settings.oidc_issuer,
        settings.oidc_client_id,
        settings.oidc_client_secret.get_secret_value(),
        settings.oidc_redirect_uri,
    )


async def _discovery(http: httpx.AsyncClient, issuer: str, settings: Settings) -> dict:
    discovery_url = f"{issuer.rstrip(chr(47))}/.well-known/openid-configuration"
    try:
        response = await http.get(discovery_url)
        response.raise_for_status()
        metadata = response.json()
        if not isinstance(metadata, dict):
            raise TypeError("OIDC discovery response must be an object")
    except (httpx.HTTPError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="OIDC discovery failed") from exc

    if metadata.get("issuer") != issuer:
        raise UnauthorizedError("OIDC discovery issuer does not match configuration")

    for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        endpoint = metadata.get(field)
        parsed = urlsplit(endpoint or "")
        if (
            parsed.scheme
            not in (
                {"https"} if settings.environment == "production" else {"https", "http"}
            )
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise UnauthorizedError("OIDC discovery contains an unsafe endpoint")
    return metadata


def _pkce_challenge(verifier: str) -> str:
    import base64
    import hashlib

    return (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )


async def _start_authorization(
    *,
    request: Request,
    db: DbSession,
    settings: Settings,
    http: httpx.AsyncClient,
    link_user_id: UUID | None,
) -> RedirectResponse:
    issuer, client_id, _, redirect_uri = _oidc_configured(settings)
    ip = request.client.host if request.client else "unknown"
    retry_after = await request.app.state.rate_limiter.hit(
        f"oauth:start:{ip}:{link_user_id or 'login'}", 10, window_seconds=60
    )
    if retry_after is not None:
        raise TooManyRequestsError(
            "Too many OAuth attempts. Try again later.",
            headers={"Retry-After": str(retry_after)},
        )

    metadata = await _discovery(http, issuer, settings)
    await db.execute(
        delete(OAuthState).where(OAuthState.expires_at < _now() - timedelta(hours=1))
    )
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    db.add(
        OAuthState(
            user_id=link_user_id,
            state_hash=hash_token(state),
            nonce=nonce,
            code_verifier_ciphertext=encrypt_code_verifier(verifier, settings),
            expires_at=_now() + timedelta(seconds=settings.oauth_state_ttl_seconds),
        )
    )
    if link_user_id is not None:
        user = await db.get(User, link_user_id)
        if user is None or user.reauthenticated_at is None:
            raise UnauthorizedError("Recent re-authentication is required")
        # Consume the five-minute proof when starting the provider flow.
        user.reauthenticated_at = None
    await db.commit()

    query = urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": "openid email profile",
            "state": state,
            "nonce": nonce,
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
        }
    )
    redirect = RedirectResponse(
        f"{metadata['authorization_endpoint']}?{query}", status_code=302
    )
    # Bind the one-time state value to this browser to prevent login CSRF.
    redirect.set_cookie(
        "oidc_state",
        state,
        max_age=settings.oauth_state_ttl_seconds,
        httponly=True,
        secure=settings.secure_cookies,
        samesite="lax",
        path=_oidc_callback_path(settings),
    )
    return redirect


@router.get("/login", include_in_schema=True)
async def oauth_login(
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    http: HttpClient,
) -> RedirectResponse:
    return await _start_authorization(
        request=request, db=db, settings=settings, http=http, link_user_id=None
    )


@router.post("/link", include_in_schema=True)
async def oauth_link(
    request: Request,
    current_user: RecentReauthenticatedUser,
    db: DbSession,
    settings: SettingsDep,
    http: HttpClient,
) -> RedirectResponse:
    return await _start_authorization(
        request=request,
        db=db,
        settings=settings,
        http=http,
        link_user_id=current_user.id,
    )


async def _exchange_code(
    http: httpx.AsyncClient,
    metadata: dict,
    *,
    code: str,
    redirect_uri: str,
    client_id: str,
    client_secret: str,
    verifier: str,
) -> str:
    try:
        response = await http.post(
            metadata["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
            auth=(client_id, client_secret),
            headers={"Accept": "application/json"},
        )
        response.raise_for_status()
        id_token = response.json().get("id_token")
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(
            status_code=502, detail="OIDC token exchange failed"
        ) from exc
    if not isinstance(id_token, str) or not id_token:
        raise UnauthorizedError("OIDC provider did not return an ID token")
    return id_token


async def _validate_id_token(
    http: httpx.AsyncClient,
    metadata: dict,
    id_token: str,
    *,
    issuer: str,
    client_id: str,
    expected_nonce: str,
) -> dict:
    try:
        header = jwt.get_unverified_header(id_token)
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise UnauthorizedError("Unsupported OIDC signing algorithm")
    except jwt.PyJWTError as exc:
        raise UnauthorizedError("OIDC ID token is invalid") from exc

    # A provider/JWKS outage is an upstream dependency failure, not evidence
    # that the caller supplied an invalid ID token.
    try:
        response = await http.get(metadata["jwks_uri"])
        response.raise_for_status()
        jwks_payload = response.json()
        if not isinstance(jwks_payload, dict) or not isinstance(
            jwks_payload.get("keys"), list
        ):
            raise ValueError("OIDC JWKS response must contain a keys array")
        jwks = jwks_payload["keys"]
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=502, detail="OIDC signing key retrieval failed"
        ) from exc

    jwk = next(
        (
            item
            for item in jwks
            if isinstance(item, dict) and item.get("kid") == header["kid"]
        ),
        None,
    )
    if jwk is None:
        raise UnauthorizedError("OIDC signing key was not found")

    try:
        key = jwt.PyJWK.from_dict(jwk, algorithm="RS256").key
        claims = jwt.decode(
            id_token,
            key,
            algorithms=["RS256"],
            audience=client_id,
            issuer=issuer,
            options={"require": ["exp", "iat", "sub", "iss", "aud", "nonce"]},
            leeway=60,
        )
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise UnauthorizedError("OIDC ID token is invalid") from exc

    if claims.get("nonce") != expected_nonce or not claims.get("sub"):
        raise UnauthorizedError("OIDC nonce or subject is invalid")
    audience = claims.get("aud")
    if (
        isinstance(audience, list)
        and len(audience) > 1
        and claims.get("azp") != client_id
    ):
        raise UnauthorizedError("OIDC authorized party is invalid")
    if claims.get("azp") not in (None, client_id):
        raise UnauthorizedError("OIDC authorized party is invalid")
    return claims


@router.get(
    "/callback",
    response_model=TokenResponse | MessageResponse | MfaChallengeResponse,
    include_in_schema=True,
)
async def oauth_callback(
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
    http: HttpClient,
    code: str = Query(min_length=1, max_length=2048),
    state: str = Query(min_length=20, max_length=256),
) -> TokenResponse | MessageResponse | MfaChallengeResponse:
    issuer, client_id, client_secret, redirect_uri = _oidc_configured(settings)
    if request.cookies.get("oidc_state") != state:
        raise UnauthorizedError(
            "OIDC browser state cookie is missing or does not match"
        )
    ip = request.client.host if request.client else "unknown"
    retry_after = await request.app.state.rate_limiter.hit(
        f"oauth:callback:{ip}", 20, window_seconds=60
    )
    if retry_after is not None:
        raise TooManyRequestsError(
            "Too many OAuth callbacks.", headers={"Retry-After": str(retry_after)}
        )
    state_row = await db.scalar(
        select(OAuthState)
        .where(
            OAuthState.state_hash == hash_token(state),
            OAuthState.consumed_at.is_(None),
            OAuthState.expires_at > _now(),
        )
        .with_for_update()
    )
    if state_row is None:
        raise UnauthorizedError("OAuth state is invalid, expired, or already used")

    state_row.consumed_at = _now()
    nonce = state_row.nonce
    link_user_id = state_row.user_id
    verifier = decrypt_code_verifier(state_row.code_verifier_ciphertext, settings)
    await db.commit()

    metadata = await _discovery(http, issuer, settings)
    raw_id_token = await _exchange_code(
        http,
        metadata,
        code=code,
        redirect_uri=redirect_uri,
        client_id=client_id,
        client_secret=client_secret,
        verifier=verifier,
    )
    claims = await _validate_id_token(
        http,
        metadata,
        raw_id_token,
        issuer=issuer,
        client_id=client_id,
        expected_nonce=nonce,
    )
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject:
        raise UnauthorizedError("OIDC subject is invalid")
    linked = await db.scalar(
        select(User).where(User.oauth_issuer == issuer, User.oauth_subject == subject)
    )

    if link_user_id is not None:
        target = await db.get(User, link_user_id)
        if target is None or not target.is_active:
            raise UnauthorizedError("Account is not available")
        if linked is not None and linked.id != target.id:
            raise ConflictError(
                "Provider identity is already linked to another account"
            )
        if target.oauth_issuer is not None and (
            target.oauth_issuer != issuer or target.oauth_subject != subject
        ):
            raise ConflictError(
                "This account already has a different provider identity"
            )
        target.oauth_issuer = issuer
        target.oauth_subject = subject
        target.reauthenticated_at = None
        record_audit(
            db,
            action="oauth.account_link",
            outcome="success",
            user_id=target.id,
            request=request,
        )
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise ConflictError(
                "Provider identity is already linked to another account"
            ) from None
        _clear_oidc_state_cookie(response, settings)
        return MessageResponse(message="External identity linked.")

    if linked is None:
        email_claim = claims.get("email")
        if not isinstance(email_claim, str) or claims.get("email_verified") is not True:
            raise UnauthorizedError(
                "A verified provider email is required for new accounts"
            )
        try:
            email = str(EMAIL_ADAPTER.validate_python(email_claim))
        except ValidationError as exc:
            raise UnauthorizedError("Provider email is invalid") from exc
        email_owner = await db.scalar(
            select(User).where(func.lower(User.email) == email.lower())
        )
        if email_owner is not None:
            raise ConflictError(
                "An account with this email exists. Sign in locally, re-authenticate, and use the account-linking flow."
            )
        display_name = claims.get("name")
        if not isinstance(display_name, str) or not display_name.strip():
            display_name = email.split("@", maxsplit=1)[0]
        linked = User(
            email=email,
            display_name=display_name.strip()[:100],
            hashed_password=await run_in_threadpool(
                hash_password, secrets.token_urlsafe(48)
            ),
            role="member",
            is_verified=True,
            is_active=True,
            oauth_issuer=issuer,
            oauth_subject=subject,
        )
        db.add(linked)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            raise ConflictError(
                "Provider identity or email is already registered"
            ) from None
    elif not linked.is_active or not linked.is_verified:
        raise UnauthorizedError("Account is not available")

    if linked.totp_enabled:
        challenge_response = await _create_mfa_challenge_response(
            db=db,
            user=linked,
            request=request,
            response=response,
            settings=settings,
            audit_outcome="mfa_required_oidc",
        )
        _clear_oidc_state_cookie(response, settings)
        return challenge_response

    access_token, _ = create_access_token(str(linked.id), linked.role, settings)
    refresh_token = _store_refresh_token(
        db, user=linked, settings=settings, request=request
    )
    record_audit(
        db,
        action="auth.login",
        outcome="success_oidc",
        user_id=linked.id,
        request=request,
    )
    await db.commit()
    _set_refresh_cookie(response, refresh_token, settings)
    _clear_oidc_state_cookie(response, settings)
    return _token_response(linked, access_token, settings)
