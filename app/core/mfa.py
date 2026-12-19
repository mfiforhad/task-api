from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import secrets
import struct
import time
from urllib.parse import quote, urlencode

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import Settings


def _decode_key(value: str) -> bytes:
    try:
        key = base64.b64decode(
            value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
        )
    except (ValueError, binascii.Error) as exc:
        raise ValueError("TOTP_ENCRYPTION_KEY must be valid URL-safe Base64") from exc
    if len(key) != 32:
        raise ValueError("TOTP_ENCRYPTION_KEY must decode to exactly 32 bytes")
    return key


def _totp_key(settings: Settings) -> bytes:
    if settings.totp_encryption_key is None:
        raise RuntimeError("TOTP encryption is not configured")
    return _decode_key(settings.totp_encryption_key.get_secret_value())


def encrypt_totp_secret(secret: str, settings: Settings) -> str:
    nonce = os.urandom(12)
    ciphertext = AESGCM(_totp_key(settings)).encrypt(
        nonce, secret.encode("ascii"), b"task-api:totp:v1"
    )
    encoded = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii").rstrip("=")
    return "v1." + encoded


def decrypt_totp_secret(envelope: str, settings: Settings) -> str:
    version, separator, encoded = envelope.partition(".")
    if not separator or version != "v1":
        raise ValueError("Unsupported TOTP ciphertext version")
    try:
        raw = base64.b64decode(
            encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True
        )
    except (ValueError, base64.binascii.Error) as exc:
        raise ValueError("Invalid TOTP ciphertext encoding") from exc
    if len(raw) <= 12:
        raise ValueError("Invalid TOTP ciphertext")
    plaintext = AESGCM(_totp_key(settings)).decrypt(
        raw[:12], raw[12:], b"task-api:totp:v1"
    )
    return plaintext.decode("ascii")


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def totp_at_step(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % 1_000_000:06d}"


def matching_totp_step(secret: str, code: str, now: float | None = None) -> int | None:
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        return None
    current_step = int((time.time() if now is None else now) // 30)
    for step in (current_step - 1, current_step, current_step + 1):
        if hmac.compare_digest(totp_at_step(secret, step), code):
            return step
    return None


def provisioning_uri(secret: str, email: str, issuer: str = "Task API") -> str:
    label = quote(f"{issuer}:{email}", safe="")
    query = urlencode(
        {
            "secret": secret,
            "issuer": issuer,
            "algorithm": "SHA1",
            "digits": 6,
            "period": 30,
        }
    )
    return f"otpauth://totp/{label}?{query}"


def new_recovery_codes(count: int = 10) -> list[str]:
    return [secrets.token_urlsafe(10) for _ in range(count)]


def _oauth_encryption_key(settings: Settings) -> bytes:
    return hashlib.sha256(
        b"task-api:oauth-pkce:v1:" + settings.secret_key.get_secret_value().encode()
    ).digest()


def encrypt_code_verifier(verifier: str, settings: Settings) -> str:
    nonce = os.urandom(12)
    ciphertext = AESGCM(_oauth_encryption_key(settings)).encrypt(
        nonce, verifier.encode("ascii"), b"task-api:oauth-pkce:v1"
    )
    return "v1." + base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii").rstrip(
        "="
    )


def decrypt_code_verifier(envelope: str, settings: Settings) -> str:
    version, separator, encoded = envelope.partition(".")
    if not separator or version != "v1":
        raise ValueError("Unsupported OAuth verifier ciphertext version")
    raw = base64.b64decode(
        encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True
    )
    if len(raw) <= 12:
        raise ValueError("Invalid OAuth verifier ciphertext")
    return (
        AESGCM(_oauth_encryption_key(settings))
        .decrypt(raw[:12], raw[12:], b"task-api:oauth-pkce:v1")
        .decode("ascii")
    )
