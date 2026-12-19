import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from jwt import InvalidTokenError
from pwdlib import PasswordHash
from pwdlib.exceptions import PwdlibError
from pwdlib.hashers.bcrypt import BcryptHasher

from app.core.config import Settings

password_hash = PasswordHash.recommended()
bcrypt_hash = PasswordHash([BcryptHasher()])

DUMMY_HASH = password_hash.hash("dummy-password-for-timing-equalisation")

ACCESS_TOKEN = "access"
REFRESH_TOKEN = "refresh"
MFA_TOKEN = "mfa"


def hash_password(password: str) -> str:
    return password_hash.hash(password)


def verify_password(password: str, hashed_password: str) -> bool:
    try:
        return password_hash.verify(password, hashed_password)
    except (PwdlibError, ValueError):
        return False


def verify_dummy_password(password: str) -> None:
    """Spend similar work when the account does not exist, to blunt timing leaks."""
    password_hash.verify(password, DUMMY_HASH)


def verify_and_upgrade(password: str, stored: str) -> tuple[bool, str | None]:
    """Return (valid, replacement_hash), upgrading legacy bcrypt on success."""
    verifier = bcrypt_hash if stored.startswith("$2") else password_hash
    try:
        valid, updated = verifier.verify_and_update(password, stored)
    except (PwdlibError, ValueError):
        return False, None
    if not valid:
        return False, None
    if stored.startswith("$2"):
        return True, password_hash.hash(password)
    return True, updated


def _claims(
    settings: Settings,
    subject: str,
    token_type: str,
    jti: str,
    now: datetime,
    expires_at: datetime,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "sub": subject,
        "type": token_type,
        "jti": jti,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
    }
    if extra:
        payload.update(extra)
    return payload


def create_access_token(
    user_id: str, role: str, settings: Settings
) -> tuple[str, datetime]:
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=settings.access_token_minutes)
    jti = secrets.token_urlsafe(16)
    token = jwt.encode(
        _claims(settings, user_id, ACCESS_TOKEN, jti, now, expires_at, {"role": role}),
        settings.secret_key.get_secret_value(),
        algorithm="HS256",
    )
    return token, expires_at


def create_mfa_token(user_id: str, settings: Settings) -> tuple[str, str, datetime]:
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=5)
    jti = secrets.token_urlsafe(24)
    token = jwt.encode(
        _claims(settings, user_id, MFA_TOKEN, jti, now, expires_at),
        settings.secret_key.get_secret_value(),
        algorithm="HS256",
    )
    return token, jti, expires_at


def create_refresh_token(user_id: str, settings: Settings) -> tuple[str, str, datetime]:
    now = datetime.now(UTC)
    expires_at = now + timedelta(days=settings.refresh_token_days)
    jti = secrets.token_urlsafe(24)
    token = jwt.encode(
        _claims(settings, user_id, REFRESH_TOKEN, jti, now, expires_at),
        settings.secret_key.get_secret_value(),
        algorithm="HS256",
    )
    return token, jti, expires_at


def decode_token(token: str, settings: Settings, expected_type: str) -> dict[str, Any]:
    claims = jwt.decode(
        token,
        settings.secret_key.get_secret_value(),
        algorithms=["HS256"],
        audience=settings.jwt_audience,
        issuer=settings.jwt_issuer,
        options={"require": ["exp", "iat", "sub", "jti", "type"]},
    )
    if claims.get("type") != expected_type:
        raise InvalidTokenError("Unexpected token type")
    return claims


def new_opaque_token() -> tuple[str, str]:
    """Return (raw_token, sha256_hex). Only the hash is stored."""
    raw = secrets.token_urlsafe(32)
    return raw, hash_token(raw)


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
