from __future__ import annotations

import base64
import secrets
import time
from uuid import UUID

from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.mfa import encrypt_totp_secret, new_totp_secret, totp_at_step
from app.core.security import hash_password
from app.models import MfaRecoveryCode, User
from tests.conftest import TEST_PASSWORD, sync_session_factory


def _configure_mfa(client: TestClient) -> tuple[UUID, str]:
    key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    client.app.state.settings = client.app.state.settings.model_copy(
        update={"totp_encryption_key": SecretStr(key)}
    )
    secret = new_totp_secret()
    user_id = UUID(client.get("/api/v1/auth/me").json()["id"])
    with sync_session_factory() as db:
        user = db.get(User, user_id)
        assert user is not None
        user.totp_secret_ciphertext = encrypt_totp_secret(
            secret, client.app.state.settings
        )
        user.totp_enabled = True
        user.totp_last_used_step = None
        user.reauthenticated_at = None
        db.commit()
    return user_id, secret


def test_recovery_code_regeneration_requires_recent_reauthentication(
    client: TestClient,
) -> None:
    _configure_mfa(client)

    response = client.post("/api/v1/auth/mfa/recovery-codes/regenerate")
    assert response.status_code == 403


def test_recovery_code_regeneration_replaces_codes_and_requires_fresh_mfa_proof(
    client: TestClient,
) -> None:
    user_id, secret = _configure_mfa(client)
    old_code = "old-recovery-code-to-replace"
    with sync_session_factory() as db:
        db.add(
            MfaRecoveryCode(
                user_id=user_id,
                code_hash=hash_password(old_code),
            )
        )
        db.commit()

    reauthenticated = client.post(
        "/api/v1/auth/reauthenticate",
        json={
            "password": TEST_PASSWORD,
            "mfa_code": totp_at_step(secret, int(time.time() // 30) + 1),
        },
    )
    assert reauthenticated.status_code == 200, reauthenticated.text

    regenerated = client.post("/api/v1/auth/mfa/recovery-codes/regenerate")
    assert regenerated.status_code == 200, regenerated.text
    new_codes = regenerated.json()["recovery_codes"]
    assert len(new_codes) == 10
    assert old_code not in new_codes

    with sync_session_factory() as db:
        assert (
            db.query(MfaRecoveryCode)
            .filter(MfaRecoveryCode.user_id == user_id)
            .count()
            == 10
        )
        user = db.get(User, user_id)
        assert user is not None
        assert user.reauthenticated_at is None

    login = client.post(
        "/api/v1/auth/login",
        json={"email": "admin@example.com", "password": TEST_PASSWORD},
    )
    assert login.status_code == 200, login.text
    challenge = login.json()
    assert challenge["mfa_required"] is True

    old_code_attempt = client.post(
        "/api/v1/auth/mfa/verify",
        json={"mfa_token": challenge["mfa_token"], "code": old_code},
    )
    assert old_code_attempt.status_code == 401

    new_code_attempt = client.post(
        "/api/v1/auth/mfa/verify",
        json={"mfa_token": challenge["mfa_token"], "code": new_codes[0]},
    )
    assert new_code_attempt.status_code == 200, new_code_attempt.text
