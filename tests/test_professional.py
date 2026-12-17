import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings


def _create_task(client: TestClient, user: dict, title: str) -> dict:
    response = client.post(
        "/api/v1/tasks",
        json={"owner_id": user["id"], "title": title},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_problem_details_include_request_id(client: TestClient) -> None:
    response = client.get(
        "/api/v1/tasks/00000000-0000-0000-0000-000000000000",
        headers={"X-Request-ID": "req-demo-123"},
    )

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.headers["X-Request-ID"] == "req-demo-123"
    body = response.json()
    assert body["type"].endswith("/not_found")
    assert body["title"] == "Not found"
    assert body["status"] == 404
    assert body["instance"] == "/api/v1/tasks/00000000-0000-0000-0000-000000000000"
    assert body["code"] == "not_found"
    assert body["request_id"] == "req-demo-123"


def test_validation_problem_has_stable_shape(client: TestClient) -> None:
    response = client.post("/api/v1/users", json={})

    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["code"] == "validation_error"
    assert body["title"] == "Request validation failed"
    assert isinstance(body["errors"], list)
    assert body["errors"]


def test_cursor_pagination_has_no_duplicates(client: TestClient, user: dict) -> None:
    for index in range(5):
        _create_task(client, user, f"Task {index}")

    first = client.get(
        "/api/v1/tasks/cursor",
        params={"owner_id": user["id"], "limit": 2},
    )
    assert first.status_code == 200
    first_body = first.json()
    assert len(first_body["items"]) == 2
    assert first_body["has_more"] is True
    assert first_body["next_cursor"]

    second = client.get(
        "/api/v1/tasks/cursor",
        params={
            "owner_id": user["id"],
            "limit": 2,
            "cursor": first_body["next_cursor"],
        },
    )
    assert second.status_code == 200
    second_body = second.json()
    assert len(second_body["items"]) == 2
    assert second_body["has_more"] is True

    first_ids = {item["id"] for item in first_body["items"]}
    second_ids = {item["id"] for item in second_body["items"]}
    assert first_ids.isdisjoint(second_ids)


def test_idempotency_key_replays_same_task(client: TestClient, user: dict) -> None:
    headers = {"Idempotency-Key": "create-task-0001"}
    payload = {"owner_id": user["id"], "title": "Only once"}

    first = client.post("/api/v1/tasks", json=payload, headers=headers)
    second = client.post("/api/v1/tasks", json=payload, headers=headers)

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    assert second.headers["Idempotent-Replayed"] == "true"

    listed = client.get("/api/v1/tasks", params={"owner_id": user["id"]})
    assert listed.json()["total"] == 1


def test_idempotency_key_rejects_different_payload(
    client: TestClient, user: dict
) -> None:
    headers = {"Idempotency-Key": "create-task-0002"}
    first = client.post(
        "/api/v1/tasks",
        json={"owner_id": user["id"], "title": "First payload"},
        headers=headers,
    )
    second = client.post(
        "/api/v1/tasks",
        json={"owner_id": user["id"], "title": "Different payload"},
        headers=headers,
    )

    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json()["code"] == "idempotency_conflict"


def test_import_job_runs_and_reports_status(
    client: TestClient, user: dict, run_worker
) -> None:
    response = client.post(
        "/api/v1/tasks/import",
        json={"owner_id": user["id"], "titles": ["Imported A", "Imported B"]},
    )

    assert response.status_code == 202
    job = response.json()
    assert job["status"] == "queued"

    assert run_worker() == 1

    status_response = client.get(job["status_url"])
    assert status_response.status_code == 200
    status_body = status_response.json()
    assert status_body["status"] == "succeeded"
    assert status_body["processed"] == 2
    assert status_body["result"] == {"created": 2, "skipped": 0}

    listed = client.get("/api/v1/tasks", params={"owner_id": user["id"]})
    assert listed.json()["total"] == 2


def test_bulk_create_is_one_transaction(client: TestClient, user: dict) -> None:
    response = client.post(
        "/api/v1/tasks/bulk",
        json={
            "owner_id": user["id"],
            "tasks": [{"title": "Bulk A"}, {"title": "Bulk B", "status": "done"}],
        },
    )

    assert response.status_code == 201
    assert [item["title"] for item in response.json()] == ["Bulk A", "Bulk B"]


def test_csv_export_streams_tasks(client: TestClient, user: dict) -> None:
    _create_task(client, user, "Export me")

    response = client.get("/api/v1/tasks/export.csv", params={"owner_id": user["id"]})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment; filename=tasks.csv" in response.headers["content-disposition"]
    assert "Export me" in response.text


def test_legacy_endpoint_advertises_deprecation(client: TestClient) -> None:
    response = client.get("/api/v1/tasks/legacy")

    assert response.status_code == 200
    assert response.headers["Deprecation"] == "true"
    assert "Sunset" in response.headers
    assert response.headers["Link"] == '</api/v1/tasks>; rel="successor-version"'


def test_settings_reject_default_secret_in_production() -> None:
    with pytest.raises(ValidationError):
        Settings(environment="production")


def test_settings_reject_invalid_log_level() -> None:
    with pytest.raises(ValidationError):
        Settings(log_level="verbose")
