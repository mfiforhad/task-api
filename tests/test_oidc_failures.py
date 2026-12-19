from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pydantic import SecretStr

from tests.conftest import TEST_PASSWORD


class FailureModeOIDCClient:
    """Small provider double with controllable discovery, JWKS, and token failures."""

    def __init__(self) -> None:
        self.issuer = "https://failure-mode-issuer.example"
        self.client_id = "failure-mode-client"
        self.discovery_status = 200
        self.jwks_status = 200
        self.token_status = 200
        self.token_error = "invalid_grant"
        self.token_kid = "current-key"
        self.nonce = ""
        self.rotate_signing_key()

    def rotate_signing_key(self) -> None:
        self.private_key = rsa.generate_private_key(
            public_exponent=65537, key_size=2048
        )
        self.public_jwk = json.loads(
            jwt.algorithms.RSAAlgorithm.to_jwk(self.private_key.public_key())
        )
        self.public_jwk.update(
            {"kid": "current-key", "use": "sig", "alg": "RS256"}
        )

    async def get(self, url: str) -> httpx.Response:
        request = httpx.Request("GET", url)
        if url == f"{self.issuer}/.well-known/openid-configuration":
            if self.discovery_status != 200:
                return httpx.Response(self.discovery_status, request=request)
            return httpx.Response(
                200,
                json={
                    "issuer": self.issuer,
                    "authorization_endpoint": f"{self.issuer}/authorize",
                    "token_endpoint": f"{self.issuer}/token",
                    "jwks_uri": f"{self.issuer}/jwks",
                },
                request=request,
            )
        if url == f"{self.issuer}/jwks":
            if self.jwks_status != 200:
                return httpx.Response(self.jwks_status, request=request)
            return httpx.Response(
                200, json={"keys": [self.public_jwk]}, request=request
            )
        return httpx.Response(404, request=request)

    async def post(
        self, url: str, *, data: dict, auth: tuple, headers: dict
    ) -> httpx.Response:
        request = httpx.Request("POST", url)
        if self.token_status != 200:
            return httpx.Response(
                self.token_status,
                json={"error": self.token_error},
                request=request,
            )
        now = datetime.now(UTC)
        claims = {
            "iss": self.issuer,
            "aud": self.client_id,
            "sub": "failure-mode-subject",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
            "nonce": self.nonce,
            "email": "failure-mode-user@example.com",
            "email_verified": True,
            "name": "Failure Mode User",
        }
        token = jwt.encode(
            claims,
            self.private_key,
            algorithm="RS256",
            headers={"kid": self.token_kid},
        )
        return httpx.Response(200, json={"id_token": token}, request=request)

    async def aclose(self) -> None:
        return None


def _configure(client: TestClient, provider: FailureModeOIDCClient) -> None:
    client.app.state.settings = client.app.state.settings.model_copy(
        update={
            "oidc_issuer": provider.issuer,
            "oidc_client_id": provider.client_id,
            "oidc_client_secret": SecretStr("test-only-client-secret"),
            "oidc_redirect_uri": "http://testserver/api/v1/auth/oauth/callback",
        }
    )
    client.app.state.http_client = provider


def _start_login(
    client: TestClient, provider: FailureModeOIDCClient
) -> tuple[str, str]:
    response = client.get("/api/v1/auth/oauth/login", follow_redirects=False)
    assert response.status_code == 302, response.text
    query = parse_qs(urlparse(response.headers["location"]).query)
    provider.nonce = query["nonce"][0]
    return query["state"][0], "authorization-code"


def _callback(client: TestClient, state: str, code: str = "authorization-code"):
    return client.get(
        "/api/v1/auth/oauth/callback",
        params={"code": code, "state": state},
    )


def test_oidc_discovery_outage_fails_closed_and_consumes_callback_state(
    client: TestClient,
) -> None:
    provider = FailureModeOIDCClient()
    provider.discovery_status = 503
    _configure(client, provider)
    state, code = _start_login(client, provider)

    failed = _callback(client, state, code)
    assert failed.status_code == 502
    replay = _callback(client, state, code)
    assert replay.status_code == 401


def test_oidc_jwks_outage_rejects_id_token(client: TestClient) -> None:
    provider = FailureModeOIDCClient()
    provider.jwks_status = 503
    _configure(client, provider)
    state, code = _start_login(client, provider)

    response = _callback(client, state, code)
    assert response.status_code == 401
    assert response.json()["detail"] == "OIDC ID token is invalid"


def test_oidc_unknown_signing_key_is_rejected(client: TestClient) -> None:
    provider = FailureModeOIDCClient()
    provider.token_kid = "unknown-key"
    _configure(client, provider)
    state, code = _start_login(client, provider)

    response = _callback(client, state, code)
    assert response.status_code == 401
    assert response.json()["detail"] == "OIDC signing key was not found"


def test_oidc_accepts_new_signing_key_after_provider_rotation(
    client: TestClient,
) -> None:
    provider = FailureModeOIDCClient()
    _configure(client, provider)
    state, code = _start_login(client, provider)

    # Rotate before the callback: the ID token and fetched JWKS now use the new key.
    provider.rotate_signing_key()
    response = _callback(client, state, code)
    assert response.status_code == 200, response.text
    assert response.json()["access_token"]


@pytest.mark.parametrize("provider_error", ["invalid_grant", "expired_code"])
def test_oidc_invalid_or_expired_authorization_code_is_rejected_once(
    client: TestClient, provider_error: str
) -> None:
    provider = FailureModeOIDCClient()
    provider.token_status = 400
    provider.token_error = provider_error
    _configure(client, provider)
    state, code = _start_login(client, provider)

    failed = _callback(client, state, code)
    assert failed.status_code == 502
    assert failed.json()["detail"] == "OIDC token exchange failed"

    # Callback state is consumed before contacting the provider; it cannot be replayed.
    replay = _callback(client, state, code)
    assert replay.status_code == 401
