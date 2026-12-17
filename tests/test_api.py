from uuid import uuid4

from fastapi.testclient import TestClient


def test_health(client: TestClient) -> None:
    response = client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert "X-Process-Time-Ms" in response.headers


def test_root_and_docs_are_public(client: TestClient) -> None:
    root = client.get("/")
    schema = client.get("/openapi.json")

    assert root.status_code == 200
    assert root.json()["api"] == "/api/v1"
    assert schema.status_code == 200
    assert "/api/v1/tasks" in schema.json()["paths"]


def test_create_user_hides_password(client: TestClient) -> None:
    response = client.post(
        "/api/v1/users",
        json={
            "email": "new@example.com",
            "display_name": "  New User  ",
            "password": "a-long-password",
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["email"] == "new@example.com"
    assert body["display_name"] == "New User"
    assert "password" not in body
    assert "hashed_password" not in body


def test_duplicate_email_returns_409(client: TestClient, user: dict) -> None:
    response = client.post(
        "/api/v1/users",
        json={
            "email": user["email"],
            "display_name": "Another Alice",
            "password": "a-long-password",
        },
    )

    assert response.status_code == 409
    assert response.json()["code"] == "conflict"


def test_create_task(client: TestClient, user: dict) -> None:
    response = client.post(
        "/api/v1/tasks",
        json={
            "owner_id": user["id"],
            "title": "Write the first test",
            "description": "Use TestClient",
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["title"] == "Write the first test"
    assert body["status"] == "todo"
    assert body["owner_id"] == user["id"]


def test_unknown_owner_returns_404(client: TestClient) -> None:
    response = client.post(
        "/api/v1/tasks",
        json={"owner_id": str(uuid4()), "title": "Orphan task"},
    )

    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_list_tasks_filters_and_paginates(client: TestClient, user: dict) -> None:
    for title, status in [
        ("Write docs", "todo"),
        ("Review docs", "done"),
        ("Fix login", "todo"),
    ]:
        response = client.post(
            "/api/v1/tasks",
            json={"owner_id": user["id"], "title": title, "status": status},
        )
        assert response.status_code == 201

    response = client.get(
        "/api/v1/tasks",
        params={"owner_id": user["id"], "status": "todo", "q": "docs", "limit": 1},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["limit"] == 1
    assert body["items"][0]["title"] == "Write docs"


def test_patch_task_rejects_extra_fields(client: TestClient, user: dict) -> None:
    created = client.post(
        "/api/v1/tasks",
        json={"owner_id": user["id"], "title": "Draft"},
    ).json()

    bad = client.patch(
        f"/api/v1/tasks/{created['id']}", json={"owner_id": str(uuid4())}
    )
    good = client.patch(
        f"/api/v1/tasks/{created['id']}",
        json={"status": "done", "description": "Finished"},
    )

    assert bad.status_code == 422
    assert good.status_code == 200
    assert good.json()["status"] == "done"


def test_soft_delete_hides_task(client: TestClient, user: dict) -> None:
    created = client.post(
        "/api/v1/tasks",
        json={"owner_id": user["id"], "title": "Temporary"},
    ).json()

    deleted = client.delete(f"/api/v1/tasks/{created['id']}")
    fetched = client.get(f"/api/v1/tasks/{created['id']}")
    listed = client.get("/api/v1/tasks", params={"owner_id": user["id"]})

    assert deleted.status_code == 204
    assert fetched.status_code == 404
    assert listed.json()["total"] == 0


def test_blank_title_returns_422(client: TestClient, user: dict) -> None:
    response = client.post(
        "/api/v1/tasks",
        json={"owner_id": user["id"], "title": "   "},
    )

    assert response.status_code == 422
