import re
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

PASSWORD = "correct-horse-battery-1"
NEW_PASSWORD = "brand-new-password-2"
TOKEN_PATTERN = re.compile(r"token=([A-Za-z0-9_\-]+)")


@pytest.fixture
def outbox(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    sent: list[dict[str, str]] = []

    def fake_send(
        settings, to: str, subject: str, body: str, html_body: str | None = None
    ) -> None:
        sent.append({"to": to, "subject": subject, "body": body})

    monkeypatch.setattr("app.api.v1.auth.send_email", fake_send)
    return sent


def extract_token(body: str) -> str:
    match = TOKEN_PATTERN.search(body)
    assert match is not None, body
    return match.group(1)


def register(client: TestClient, outbox: list[dict[str, str]], email: str) -> dict:
    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "display_name": email.split("@")[0].title(),
            "password": PASSWORD,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def verify(client: TestClient, token: str):
    return client.post("/api/v1/auth/verify-email", json={"token": token})


def login(client: TestClient, email: str, password: str = PASSWORD):
    return client.post(
        "/api/v1/auth/login", json={"email": email, "password": password}
    )


def register_verified(
    client: TestClient, outbox: list[dict[str, str]], email: str
) -> None:
    register(client, outbox, email)
    verification = extract_token(outbox[-1]["body"])
    assert verify(client, verification).status_code == 200


@contextmanager
def bearer(client: TestClient, token: str) -> Iterator[None]:
    previous = client.headers.get("Authorization")
    client.headers["Authorization"] = f"Bearer {token}"
    try:
        yield
    finally:
        if previous is None:
            client.headers.pop("Authorization", None)
        else:
            client.headers["Authorization"] = previous


def test_register_returns_unverified_user_and_sends_email(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    body = register(client, outbox, "ada@example.com")

    assert body["email"] == "ada@example.com"
    assert body["role"] == "member"
    assert body["is_verified"] is False
    assert "password" not in body
    assert "hashed_password" not in body
    assert outbox[-1]["to"] == "ada@example.com"
    assert "token=" in outbox[-1]["body"]


@pytest.mark.parametrize("field", ["display_name", "full_name"])
def test_register_rejects_nul_bytes_in_profile_text(
    client: TestClient, field: str
) -> None:
    payload = {
        "email": "nul@example.com",
        "display_name": "Ada",
        "password": PASSWORD,
    }
    payload[field] = "Ada\x00Lovelace"

    response = client.post("/api/v1/auth/register", json=payload)

    assert response.status_code == 422
    assert response.json()["code"] == "validation_error"


def test_login_requires_verified_email(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    register(client, outbox, "ada@example.com")

    response = login(client, "ada@example.com")

    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"


def test_verification_token_is_single_use(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    register(client, outbox, "ada@example.com")
    token = extract_token(outbox[-1]["body"])

    first = verify(client, token)
    second = verify(client, token)

    assert first.status_code == 200
    assert second.status_code == 400
    assert login(client, "ada@example.com").status_code == 200


def test_me_returns_current_user(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    register_verified(client, outbox, "ada@example.com")
    token = login(client, "ada@example.com").json()["access_token"]

    with bearer(client, token):
        response = client.get("/api/v1/auth/me")

    assert response.status_code == 200
    body = response.json()
    assert body["email"] == "ada@example.com"
    assert body["role"] == "member"
    assert body["is_verified"] is True


def test_bad_password_is_401_and_locks_after_repeated_failures(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    register_verified(client, outbox, "ada@example.com")

    for _ in range(5):
        response = login(client, "ada@example.com", "wrong-password-1")
        assert response.status_code == 401

    locked = login(client, "ada@example.com")
    assert locked.status_code == 423
    assert "Retry-After" in locked.headers


def test_login_rate_limit_returns_429(client: TestClient) -> None:
    for _ in range(10):
        assert (
            login(client, "nobody@example.com", "wrong-password-1").status_code == 401
        )

    limited = login(client, "nobody@example.com", "wrong-password-1")

    assert limited.status_code == 429
    assert limited.json()["code"] == "rate_limited"


def test_refresh_rotation_detects_reuse(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    register_verified(client, outbox, "ada@example.com")
    assert login(client, "ada@example.com").status_code == 200
    old_refresh = client.cookies.get("refresh_token")
    assert old_refresh

    rotated = client.post("/api/v1/auth/refresh")

    assert rotated.status_code == 200
    assert rotated.json()["access_token"]
    assert client.cookies.get("refresh_token") != old_refresh

    reuse = client.post("/api/v1/auth/refresh", json={"refresh_token": old_refresh})

    assert reuse.status_code == 401
    assert "reuse" in reuse.json()["detail"].lower()
    assert client.post("/api/v1/auth/refresh").status_code == 401


def test_logout_revokes_the_refresh_token(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    register_verified(client, outbox, "ada@example.com")
    assert login(client, "ada@example.com").status_code == 200
    stolen = client.cookies.get("refresh_token")
    assert stolen

    assert client.post("/api/v1/auth/logout").status_code == 204

    replay = client.post("/api/v1/auth/refresh", json={"refresh_token": stolen})
    assert replay.status_code == 401


def test_access_token_is_not_accepted_as_refresh(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    register_verified(client, outbox, "ada@example.com")
    access = login(client, "ada@example.com").json()["access_token"]

    response = client.post("/api/v1/auth/refresh", json={"refresh_token": access})

    assert response.status_code == 401


def test_missing_token_returns_www_authenticate(client: TestClient) -> None:
    previous = client.headers.pop("Authorization")

    response = client.get("/api/v1/auth/me")

    client.headers["Authorization"] = previous
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_role_based_access_control(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    register_verified(client, outbox, "ada@example.com")
    member = login(client, "ada@example.com").json()["access_token"]

    with bearer(client, member):
        denied = client.get("/api/v1/users")

    assert denied.status_code == 403
    assert denied.json()["code"] == "forbidden"
    assert client.get("/api/v1/users").status_code == 200


def test_object_level_authorization_hides_other_tasks(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    register_verified(client, outbox, "ada@example.com")
    member = login(client, "ada@example.com").json()["access_token"]
    admin_id = client.get("/api/v1/auth/me").json()["id"]

    created = client.post(
        "/api/v1/tasks",
        json={"owner_id": admin_id, "title": "Admin only"},
    )
    assert created.status_code == 201
    task_id = created.json()["id"]

    with bearer(client, member):
        hidden = client.get(f"/api/v1/tasks/{task_id}")
        forbidden_owner = client.post(
            "/api/v1/tasks",
            json={"owner_id": admin_id, "title": "Not mine"},
        )

    assert hidden.status_code == 404
    assert forbidden_owner.status_code == 403


def test_password_reset_revokes_sessions(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    register_verified(client, outbox, "ada@example.com")
    assert login(client, "ada@example.com").status_code == 200
    old_refresh = client.cookies.get("refresh_token")
    assert old_refresh

    forgot = client.post(
        "/api/v1/auth/forgot-password", json={"email": "ada@example.com"}
    )
    assert forgot.status_code == 202
    reset_token = extract_token(outbox[-1]["body"])

    reset = client.post(
        "/api/v1/auth/reset-password",
        json={"token": reset_token, "new_password": NEW_PASSWORD},
    )

    assert reset.status_code == 200
    assert login(client, "ada@example.com", PASSWORD).status_code == 401
    assert login(client, "ada@example.com", NEW_PASSWORD).status_code == 200
    replay = client.post("/api/v1/auth/refresh", json={"refresh_token": old_refresh})
    assert replay.status_code == 401


def test_forgot_password_does_not_reveal_accounts(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    response = client.post(
        "/api/v1/auth/forgot-password", json={"email": "nobody@example.com"}
    )

    assert response.status_code == 202
    assert outbox == []


def test_security_headers_are_present(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    response = client.post(
        "/api/v1/auth/forgot-password", json={"email": "ada@example.com"}
    )

    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Cache-Control"] == "no-store"


def test_duplicate_email_is_case_insensitive(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    register(client, outbox, "ada@example.com")

    duplicate = client.post(
        "/api/v1/auth/register",
        json={
            "email": "ADA@example.com",
            "display_name": "Ada",
            "password": PASSWORD,
        },
    )

    assert duplicate.status_code == 409


def test_object_level_authorization_hides_other_jobs(
    client: TestClient, outbox: list[dict[str, str]]
) -> None:
    register_verified(client, outbox, "ada@example.com")
    member = login(client, "ada@example.com").json()["access_token"]
    admin_id = client.get("/api/v1/auth/me").json()["id"]

    accepted = client.post(
        "/api/v1/tasks/import",
        json={"owner_id": admin_id, "titles": ["Imported"]},
    )
    assert accepted.status_code == 202
    job_id = accepted.json()["job_id"]

    with bearer(client, member):
        hidden = client.get(f"/api/v1/jobs/{job_id}")

    assert hidden.status_code == 404
    assert client.get(f"/api/v1/jobs/{job_id}").status_code == 200
