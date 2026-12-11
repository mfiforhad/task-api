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
        json={"owner_id": _admin_id(client), "title": '=HYPERLINK("http://x")'},
    )
    assert _task.status_code == 201, _task.text

    response = client.get("/api/v1/tasks/export.csv")
    assert response.status_code == 200
    assert response.text.startswith("\ufeff")
    assert "'=HYPERLINK" in response.text


def test_csv_import_handles_quoted_newlines(client: TestClient, run_worker) -> None:
    text = (
        "title,description,status\n"
        '"Deploy\nnow","line one\nline two",todo\n'
        "Second task,,done\n"
    )
    response = _upload_csv(client, text)
    assert response.status_code == 202, response.text
    assert run_worker() >= 1
    job = client.get(f"/api/v1/jobs/{response.json()['job_id']}").json()
    assert job["status"] == "succeeded", job
    assert job["result"]["created"] == 2
    assert job["result"]["error_count"] == 0


def test_csv_import_rejects_bad_header(client: TestClient) -> None:
    response = _upload_csv(client, "name,description,status\nTask,,todo\n")
    assert response.status_code == 400
    assert "header" in response.text.lower()


def test_csv_import_persists_row_errors(client: TestClient, run_worker) -> None:
    text = "title,description,status\nToo,few\nValid,,todo,extra\nGood,,done\n"
    response = _upload_csv(client, text)
    assert response.status_code == 202
    assert run_worker() >= 1
    job = client.get(f"/api/v1/jobs/{response.json()['job_id']}").json()
    assert job["result"]["created"] == 1
    assert job["result"]["error_count"] == 2
    errors = client.get(f"/api/v1/imports/{response.json()['job_id']}/errors.csv").text
    assert "expected 3 columns" in errors


def test_csv_import_resumes_from_committed_checkpoint(
    client: TestClient, run_worker
) -> None:
    import asyncio
    import uuid as uuidlib

    from sqlalchemy import func, select

    from app.models import ImportRow, Job, Task

    text = "title,description,status\nOne,,todo\nTwo,,todo\nThree,,todo\n"
    response = _upload_csv(client, text)
    assert response.status_code == 202
    job_id = uuidlib.UUID(response.json()["job_id"])

    async def seed_checkpoint() -> None:
        async with client.app.state.session_factory() as db:
            job = await db.get(Job, job_id)
            assert job is not None
            task = Task(owner_id=job.owner_id, title="One", status="todo")
            db.add(task)
            await db.flush()
            db.add(
                ImportRow(
                    job_id=job.id,
                    row_number=2,
                    status="created",
                    task_id=task.id,
                )
            )
            job.processed = 1
            await db.commit()

    asyncio.run(seed_checkpoint())
    assert run_worker() >= 1
    job = client.get(f"/api/v1/jobs/{job_id}").json()
    assert job["status"] == "succeeded", job
    assert job["result"]["skipped"] == 1
    assert job["result"]["created"] == 3

    async def count_tasks() -> int:
        async with client.app.state.session_factory() as db:
            return (await db.scalar(select(func.count()).select_from(Task))) or 0

    assert asyncio.run(count_tasks()) == 3
