import io

from fastapi.testclient import TestClient
from openpyxl import Workbook  # type: ignore[import-untyped]


def _admin_id(client: TestClient) -> str:
    return client.get("/api/v1/auth/me").json()["id"]


def _upload_csv(client: TestClient, text: str):
    return client.post(
        "/api/v1/imports",
        files={"file": ("tasks.csv", text.encode(), "text/csv")},
    )


def test_csv_import_reports_rows_and_errors(client: TestClient, run_worker) -> None:
    text = (
        "title,description,status\n"
        "Deploy the API,Roll out safely,todo\n"
        ",missing title,todo\n"
        "Write docs,,done\n"
        "Bad status,,nope\n"
    )
    response = _upload_csv(client, text)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    assert run_worker() >= 1

    job = client.get(f"/api/v1/jobs/{job_id}").json()
    assert job["status"] == "succeeded"
    assert job["result"]["created"] == 2
    assert job["result"]["error_count"] == 2

    errors = client.get(f"/api/v1/imports/{job_id}/errors.csv")
    assert errors.status_code == 200
    assert "title is required" in errors.text
    assert "unknown status" in errors.text


def test_csv_import_is_idempotent_by_content(client: TestClient) -> None:
    text = "title,description,status\nOne task,,todo\n"
    first = _upload_csv(client, text)
    second = _upload_csv(client, text)
    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["job_id"] == second.json()["job_id"]


def test_xlsx_import(client: TestClient, run_worker) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["title", "description", "status"])
    sheet.append(["From Excel", "spreadsheet row", "in_progress"])
    buffer = io.BytesIO()
    workbook.save(buffer)

    response = client.post(
        "/api/v1/imports",
        files={
            "file": (
                "tasks.xlsx",
                buffer.getvalue(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert response.status_code == 202, response.text
    assert run_worker() >= 1
    job = client.get(f"/api/v1/jobs/{response.json()['job_id']}").json()
    assert job["result"]["created"] == 1


def test_export_escapes_formulas_and_has_bom(client: TestClient) -> None:
    _task = client.post(
        "/api/v1/tasks",
        json={"owner_id": _admin_id(client), "title": "=HYPERLINK(\"http://x\")"},
    )
    assert _task.status_code == 201, _task.text

    response = client.get("/api/v1/tasks/export.csv")
    assert response.status_code == 200
    assert response.text.startswith("\ufeff")
    assert "'=HYPERLINK" in response.text
