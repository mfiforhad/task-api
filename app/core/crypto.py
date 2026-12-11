import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import Settings


def _fernet(settings: Settings) -> Fernet:
    configured = (
        settings.webhook_secret_encryption_key.get_secret_value()
        if settings.webhook_secret_encryption_key
        else None
    )
    material = (
        configured.encode()
        if configured
        else settings.secret_key.get_secret_value().encode()
    )
    key = base64.urlsafe_b64encode(hashlib.sha256(material).digest())
    return Fernet(key)


def encrypt_secret(settings: Settings, secret: str) -> str:
    return _fernet(settings).encrypt(secret.encode()).decode()


def decrypt_secret(settings: Settings, ciphertext: str) -> str:
    try:
        return _fernet(settings).decrypt(ciphertext.encode()).decode()
    except InvalidToken as exc:
        raise RuntimeError("webhook secret could not be decrypted") from exc


def mask_secret(secret: str) -> str:
    return f"{secret[:4]}...{secret[-4:]}" if len(secret) >= 12 else "****"
