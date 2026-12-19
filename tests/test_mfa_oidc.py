from __future__ import annotations

import asyncio
import base64
import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from uuid import UUID

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from app.api.v1.oauth import EMAIL_ADAPTER
from app.core.config import Settings
from app.core.mfa import (
    decrypt_totp_secret,
    encrypt_totp_secret,
    matching_totp_step,
    new_totp_secret,
    provisioning_uri,
    totp_at_step,
)
from app.core.security import REFRESH_TOKEN, decode_token, hash_password
from app.models import MfaRecoveryCode, RefreshToken, User
from app.services.mfa import consume_recovery_code, consume_totp_step
from tests.conftest import TEST_PASSWORD, TestingSessionLocal, sync_session_factory


def test_blank_optional_mfa_and_oidc_settings_are_treated_as_unconfigured() -> None:
    settings = Settings(
        _env_file=None,
        totp_encryption_key="",
        oidc_issuer="",
        oidc_client_id="",
        oidc_client_secret="",
        oidc_redirect_uri="",
    )
    assert settings.totp_encryption_key is None
    assert settings.oidc_issuer is None
    assert settings.oidc_client_id is None
    assert settings.oidc_client_secret is None
    assert settings.oidc_redirect_uri is None


def _enable_totp_encryption(client: TestClient) -> None:
    key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    client.app.state.settings = client.app.state.settings.model_copy(
        update={"totp_encryption_key": SecretStr(key)}
    )


def _admin_id(client: TestClient) -> UUID:
    return UUID(client.get("/api/v1/auth/me").json()["id"])


def _set_mfa_user(client: TestClient, secret: str) -> None:
    with sync_session_factory() as db:
        user = db.get(User, _admin_id(client))
        assert user is not None
        user.totp_secret_ciphertext = encrypt_totp_secret(
            secret, client.app.state.settings
        )
        user.totp_enabled = True
        user.totp_last_used_step = None
        db.commit()


def test_totp_rfc6238_sha1_six_digit_vector() -> None:
    # RFC 6238 test secret for SHA-1; timestamp 59 seconds is step 1.
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert totp_at_step(secret, 1) == "287082"


def test_totp_secret_encryption_round_trip_and_version() -> None:
    from app.core.config import Settings

    key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    settings = Settings(totp_encryption_key=SecretStr(key))
    secret = new_totp_secret()
    encrypted = encrypt_totp_secret(secret, settings)
    assert encrypted.startswith("v1.")
    assert secret not in encrypted
    assert decrypt_totp_secret(encrypted, settings) == secret


def test_matching_totp_step_accepts_one_window_and_rejects_bad_shape() -> None:
    secret = new_totp_secret()
    now = 1_800_000_000.0
    step = int(now // 30)
    assert matching_totp_step(secret, totp_at_step(secret, step), now=now) == step
    assert matching_totp_step(secret, "12x456", now=now) is None
    assert matching_totp_step(secret, "12345", now=now) is None


def test_provisioning_uri_contains_secret_and_issuer() -> None:
    uri = provisioning_uri("BASE32SECRET", "ada@example.com")
    parsed = urlparse(uri)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "otpauth"
    assert query["secret"] == ["BASE32SECRET"]
    assert query["issuer"] == ["Task API"]


def test_password_login_requires_mfa_and_challenge_is_one_use(
    client: TestClient,
) -> None:
    _enable_totp_encryption(client)
    secret = new_totp_secret()
    _set_mfa_user(client, secret)

    assert client.post("/api/v1/auth/logout").status_code == 204
    login = client.post(
        "/api/v1/auth/login",
        json={"email": "admin@example.com", "password": TEST_PASSWORD},
    )
    assert login.status_code == 200, login.text
    challenge = login.json()
    assert challenge["mfa_required"] is True
    assert challenge["mfa_token"]
    assert "access_token" not in challenge
    assert client.cookies.get("refresh_token") is None

    step = int(time.time() // 30) + 1
    code = totp_at_step(secret, step)
    verified = client.post(
        "/api/v1/auth/mfa/verify",
        json={"mfa_token": challenge["mfa_token"], "code": code},
    )
    assert verified.status_code == 200, verified.text
    assert verified.json()["access_token"]
    assert client.cookies.get("refresh_token")

    replay = client.post(
        "/api/v1/auth/mfa/verify",
        json={"mfa_token": challenge["mfa_token"], "code": code},
    )
    assert replay.status_code == 401


def test_mfa_setup_enable_encrypts_secret_and_revokes_existing_refresh_sessions(
    client: TestClient,
) -> None:
    _enable_totp_encryption(client)
    user_id = _admin_id(client)
    setup = client.post("/api/v1/auth/mfa/setup")
    assert setup.status_code == 200, setup.text
    provisioning = urlparse(setup.json()["provisioning_uri"])
    secret = parse_qs(provisioning.query)["secret"][0]
    code = totp_at_step(secret, int(time.time() // 30))

    enabled = client.post("/api/v1/auth/mfa/enable", json={"code": code})
    assert enabled.status_code == 200, enabled.text
    recovery_codes = enabled.json()["recovery_codes"]
    assert len(recovery_codes) == 10
    assert client.cookies.get("refresh_token") is None

    with sync_session_factory() as db:
        user = db.get(User, user_id)
        assert user is not None and user.totp_enabled
        assert user.totp_secret_ciphertext != secret
        assert (
            decrypt_totp_secret(user.totp_secret_ciphertext, client.app.state.settings)
            == secret
        )
        assert db.query(MfaRecoveryCode).filter_by(user_id=user_id).count() == 10
        assert (
            db.query(RefreshToken)
            .filter(
                RefreshToken.user_id == user_id,
                RefreshToken.revoked_at.is_(None),
            )
            .count()
            == 0
        )


def test_mfa_challenge_revokes_a_preexisting_refresh_cookie(client: TestClient) -> None:
    _enable_totp_encryption(client)
    secret = new_totp_secret()
    _set_mfa_user(client, secret)
    old_cookie = client.cookies.get("refresh_token")
    assert old_cookie
    claims = decode_token(old_cookie, client.app.state.settings, REFRESH_TOKEN)

    challenge = client.post(
        "/api/v1/auth/login",
        json={"email": "admin@example.com", "password": TEST_PASSWORD},
    )
    assert challenge.status_code == 200
    assert challenge.json()["mfa_required"] is True
    assert client.cookies.get("refresh_token") is None

    with sync_session_factory() as db:
        stored = db.query(RefreshToken).filter_by(jti=claims["jti"]).one()
        assert stored.revoked_at is not None


def test_recovery_code_is_consumed_once_during_mfa_login(
    client: TestClient,
) -> None:
    _enable_totp_encryption(client)
    secret = new_totp_secret()
    _set_mfa_user(client, secret)
    raw_code = "recovery-code-once-123"
    with sync_session_factory() as db:
        user = db.get(User, _admin_id(client))
        assert user is not None
        db.add(MfaRecoveryCode(user_id=user.id, code_hash=hash_password(raw_code)))
        db.commit()

    assert client.post("/api/v1/auth/logout").status_code == 204
    challenge = client.post(
        "/api/v1/auth/login",
        json={"email": "admin@example.com", "password": TEST_PASSWORD},
    ).json()
    verified = client.post(
        "/api/v1/auth/mfa/verify",
        json={"mfa_token": challenge["mfa_token"], "code": raw_code},
    )
    assert verified.status_code == 200, verified.text

    with sync_session_factory() as db:
        row = db.scalar(
            select(MfaRecoveryCode).where(MfaRecoveryCode.code_hash.is_not(None))
        )
        assert row is not None and row.used_at is not None


def test_reauthentication_requires_password_and_mfa_when_enabled(
    client: TestClient,
) -> None:
    _enable_totp_encryption(client)
    secret = new_totp_secret()
    _set_mfa_user(client, secret)
    response = client.post(
        "/api/v1/auth/reauthenticate",
        json={"password": TEST_PASSWORD},
    )
    assert response.status_code == 401
    code = totp_at_step(secret, int(time.time() // 30) + 1)
    response = client.post(
        "/api/v1/auth/reauthenticate",
        json={"password": TEST_PASSWORD, "mfa_code": code},
    )
    assert response.status_code == 200, response.text


class FakeOIDCClient:
    def __init__(
        self,
        issuer: str,
        *,
        email: str,
        subject: str,
        email_verified: bool = True,
    ) -> None:
        self.issuer = issuer
        self.email = email
        self.subject = subject
        self.email_verified = email_verified
        self.nonce = ""
        self.private_key = rsa.generate_private_key(
            public_exponent=65537, key_size=2048
        )
        self.public_jwk = json.loads(
            jwt.algorithms.RSAAlgorithm.to_jwk(self.private_key.public_key())
        )
        self.public_jwk.update({"kid": "test-key", "use": "sig", "alg": "RS256"})

    async def get(self, url: str) -> httpx.Response:
        if url == f"{self.issuer}/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": self.issuer,
                    "authorization_endpoint": f"{self.issuer}/authorize",
                    "token_endpoint": f"{self.issuer}/token",
                    "jwks_uri": f"{self.issuer}/jwks",
                },
                request=httpx.Request("GET", url),
            )
        if url == f"{self.issuer}/jwks":
            return httpx.Response(
                200,
                json={"keys": [self.public_jwk]},
                request=httpx.Request("GET", url),
            )
        return httpx.Response(404, request=httpx.Request("GET", url))

    async def post(
        self, url: str, *, data: dict, auth: tuple, headers: dict
    ) -> httpx.Response:
        now = datetime.now(UTC)
        claims = {
            "iss": self.issuer,
            "aud": "test-client",
            "sub": self.subject,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
            "nonce": self.nonce,
            "email": self.email,
            "email_verified": self.email_verified,
            "name": "OIDC Test User",
        }
        token = jwt.encode(
            claims,
            self.private_key,
            algorithm="RS256",
            headers={"kid": "test-key"},
        )
        return httpx.Response(
            200,
            json={"id_token": token},
            request=httpx.Request("POST", url),
        )

    async def aclose(self) -> None:
        return None


def _configure_oidc(client: TestClient, fake: FakeOIDCClient) -> None:
    client.app.state.settings = client.app.state.settings.model_copy(
        update={
            "oidc_issuer": fake.issuer,
            "oidc_client_id": "test-client",
            "oidc_client_secret": SecretStr("test-client-secret"),
            "oidc_redirect_uri": "http://testserver/api/v1/auth/oauth/callback",
        }
    )
    client.app.state.http_client = fake


def _start_oidc(client: TestClient, fake: FakeOIDCClient, *, link: bool = False):
    if link:
        response = client.post("/api/v1/auth/oauth/link", follow_redirects=False)
    else:
        response = client.get("/api/v1/auth/oauth/login", follow_redirects=False)
    assert response.status_code == 302, response.text
    query = parse_qs(urlparse(response.headers["location"]).query)
    fake.nonce = query["nonce"][0]
    return query["state"][0]


def test_oidc_login_uses_state_nonce_pkce_and_issuer_validation(
    client: TestClient,
) -> None:
    fake = FakeOIDCClient(
        "https://issuer.example", email="oidc-user@example.com", subject="oidc-sub-1"
    )
    _configure_oidc(client, fake)
    state = _start_oidc(client, fake)

    callback = client.get(
        "/api/v1/auth/oauth/callback",
        params={"code": "authorization-code", "state": state},
    )
    assert callback.status_code == 200, callback.text
    assert callback.json()["access_token"]
    assert client.cookies.get("refresh_token")
    assert client.cookies.get("oidc_state") is None

    replay = client.get(
        "/api/v1/auth/oauth/callback",
        params={"code": "authorization-code", "state": state},
    )
    assert replay.status_code == 401


def test_oidc_callback_requires_browser_bound_state_cookie(client: TestClient) -> None:
    fake = FakeOIDCClient(
        "https://issuer.example",
        email="oidc-user@example.com",
        subject="oidc-sub-cookie",
    )
    _configure_oidc(client, fake)
    state = _start_oidc(client, fake)
    client.cookies.delete("oidc_state")

    callback = client.get(
        "/api/v1/auth/oauth/callback",
        params={"code": "authorization-code", "state": state},
    )
    assert callback.status_code == 401


def test_totp_step_is_consumed_atomically_across_concurrent_sessions(
    client: TestClient,
) -> None:
    user_id = _admin_id(client)

    async def consume() -> bool:
        async with TestingSessionLocal() as db:
            result = await consume_totp_step(db, user_id, 123456)
            await db.commit()
            return result

    async def run_concurrently() -> list[bool]:
        return await asyncio.gather(consume(), consume())

    results = asyncio.run(run_concurrently())
    assert sorted(results) == [False, True]


def test_recovery_code_is_consumed_atomically_across_concurrent_sessions(
    client: TestClient,
) -> None:
    raw_code = "parallel-recovery-code-123"
    user_id = _admin_id(client)
    with sync_session_factory() as db:
        db.add(MfaRecoveryCode(user_id=user_id, code_hash=hash_password(raw_code)))
        db.commit()

    async def consume() -> bool:
        async with TestingSessionLocal() as db:
            result = await consume_recovery_code(db, user_id, raw_code)
            await db.commit()
            return result

    async def run_concurrently() -> list[bool]:
        return await asyncio.gather(consume(), consume())

    results = asyncio.run(run_concurrently())
    assert sorted(results) == [False, True]


def test_oidc_login_for_mfa_enabled_identity_returns_mfa_challenge(
    client: TestClient,
) -> None:
    _enable_totp_encryption(client)
    issuer = "https://issuer.example"
    secret = new_totp_secret()
    with sync_session_factory() as db:
        user = User(
            email="oidc-mfa@example.com",
            hashed_password=hash_password(TEST_PASSWORD),
            display_name="OIDC MFA",
            is_verified=True,
            is_active=True,
            oauth_issuer=issuer,
            oauth_subject="oidc-mfa-subject",
            totp_secret_ciphertext=encrypt_totp_secret(
                secret, client.app.state.settings
            ),
            totp_enabled=True,
        )
        db.add(user)
        db.commit()

    fake = FakeOIDCClient(
        issuer, email="oidc-mfa@example.com", subject="oidc-mfa-subject"
    )
    _configure_oidc(client, fake)
    state = _start_oidc(client, fake)
    callback = client.get(
        "/api/v1/auth/oauth/callback",
        params={"code": "authorization-code", "state": state},
    )
    assert callback.status_code == 200, callback.text
    challenge = callback.json()
    assert challenge["mfa_required"] is True
    assert "access_token" not in challenge
    assert client.cookies.get("refresh_token") is None

    code = totp_at_step(secret, int(time.time() // 30))
    verified = client.post(
        "/api/v1/auth/mfa/verify",
        json={"mfa_token": challenge["mfa_token"], "code": code},
    )
    assert verified.status_code == 200, verified.text


def test_oidc_email_collision_never_silently_links_local_account(
    client: TestClient,
) -> None:
    with sync_session_factory() as db:
        local = User(
            email="collision@example.com",
            hashed_password=hash_password(TEST_PASSWORD),
            display_name="Local",
            is_verified=True,
            is_active=True,
        )
        db.add(local)
        db.commit()
        local_id = local.id

    fake = FakeOIDCClient(
        "https://issuer.example",
        email="collision@example.com",
        subject="unlinked-provider-subject",
    )
    _configure_oidc(client, fake)
    state = _start_oidc(client, fake)
    callback = client.get(
        "/api/v1/auth/oauth/callback",
        params={"code": "authorization-code", "state": state},
    )
    assert callback.status_code == 409
    with sync_session_factory() as db:
        local = db.get(User, local_id)
        assert local is not None
        assert local.oauth_issuer is None
        assert local.oauth_subject is None


def test_oauth_account_link_requires_recent_reauthentication(
    client: TestClient,
) -> None:
    fake = FakeOIDCClient(
        "https://issuer.example",
        email="admin@example.com",
        subject="admin-provider-sub",
    )
    _configure_oidc(client, fake)
    admin_id = _admin_id(client)
    with sync_session_factory() as db:
        admin = db.get(User, admin_id)
        assert admin is not None
        admin.reauthenticated_at = None
        db.commit()

    denied = client.post("/api/v1/auth/oauth/link", follow_redirects=False)
    assert denied.status_code == 403

    reauth = client.post(
        "/api/v1/auth/reauthenticate",
        json={"password": TEST_PASSWORD},
    )
    assert reauth.status_code == 200, reauth.text
    state = _start_oidc(client, fake, link=True)
    callback = client.get(
        "/api/v1/auth/oauth/callback",
        params={"code": "authorization-code", "state": state},
    )
    assert callback.status_code == 200, callback.text
    assert callback.json()["message"] == "External identity linked."
    with sync_session_factory() as db:
        admin = db.get(User, admin_id)
        assert admin is not None
        assert admin.oauth_issuer == fake.issuer
        assert admin.oauth_subject == fake.subject


def test_oauth_link_rejects_provider_identity_owned_by_another_account(
    client: TestClient,
) -> None:
    fake = FakeOIDCClient(
        "https://issuer.example",
        email="someone@example.com",
        subject="already-owned-sub",
    )
    _configure_oidc(client, fake)
    admin_id = _admin_id(client)
    with sync_session_factory() as db:
        owner = User(
            email="provider-owner@example.com",
            hashed_password=hash_password(TEST_PASSWORD),
            display_name="Owner",
            is_verified=True,
            is_active=True,
            oauth_issuer=fake.issuer,
            oauth_subject=fake.subject,
        )
        admin = db.get(User, admin_id)
        assert admin is not None
        admin.reauthenticated_at = datetime.now(UTC)
        db.add(owner)
        db.commit()

    state = _start_oidc(client, fake, link=True)
    callback = client.get(
        "/api/v1/auth/oauth/callback",
        params={"code": "authorization-code", "state": state},
    )
    assert callback.status_code == 409


def test_keycloak_fixture_emails_pass_application_validation() -> None:
    realm_path = (
        Path(__file__).resolve().parents[1]
        / "infra"
        / "keycloak"
        / "realm"
        / "task-api-realm.json"
    )
    realm = json.loads(realm_path.read_text(encoding="utf-8"))
    emails = [user["email"] for user in realm["users"]]
    assert emails
    for email in emails:
        assert str(EMAIL_ADAPTER.validate_python(email)) == email


def test_oidc_callback_rejects_invalid_provider_email(client: TestClient) -> None:
    fake = FakeOIDCClient(
        "https://issuer.example",
        email="oidc-test@example.test",
        subject="invalid-email-subject",
    )
    _configure_oidc(client, fake)
    state = _start_oidc(client, fake)

    callback = client.get(
        "/api/v1/auth/oauth/callback",
        params={"code": "authorization-code", "state": state},
    )
    assert callback.status_code == 401
    assert callback.json()["detail"] == "Provider email is invalid"
    with sync_session_factory() as db:
        assert (
            db.query(User).filter_by(oauth_subject="invalid-email-subject").count() == 0
        )


def test_oidc_callback_rejects_unverified_provider_email(
    client: TestClient,
) -> None:
    fake = FakeOIDCClient(
        "https://issuer.example",
        email="unverified@example.com",
        subject="unverified-email-subject",
        email_verified=False,
    )
    _configure_oidc(client, fake)
    state = _start_oidc(client, fake)

    callback = client.get(
        "/api/v1/auth/oauth/callback",
        params={"code": "authorization-code", "state": state},
    )
    assert callback.status_code == 401
    assert callback.json()["detail"] == (
        "A verified provider email is required for new accounts"
    )
    with sync_session_factory() as db:
        assert (
            db.query(User).filter_by(oauth_subject="unverified-email-subject").count()
            == 0
        )
