# Task API

A FastAPI service built through the course chapters. Chapter 06 added users and task CRUD;
Chapter 07 adds validated settings, structured request logs, RFC 9457 problem details,
cursor pagination, idempotency keys, CSV export, bulk creates, and long-running import jobs.

## Requirements

- Python 3.12+
- uv
- PostgreSQL 19 on `localhost:5433` (see the course Docker setup)

## Run locally

```powershell
Copy-Item .env.example .env
uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000/docs.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Service metadata |
| GET | `/version` | Service version |
| GET | `/api/v1/health` | API and database health |
| POST | `/api/v1/users` | Register a user |
| GET | `/api/v1/users` | List users |
| POST | `/api/v1/tasks` | Create a task (supports `Idempotency-Key`) |
| GET | `/api/v1/tasks` | Offset-paginated task list |
| GET | `/api/v1/tasks/cursor` | Cursor-paginated task list |
| GET | `/api/v1/tasks/export.csv` | Stream tasks as CSV |
| POST | `/api/v1/tasks/bulk` | Create up to 100 tasks |
| POST | `/api/v1/tasks/import` | Start an asynchronous import job |
| GET | `/api/v1/jobs/{job_id}` | Poll an import job |
| GET | `/api/v1/tasks/{task_id}` | Fetch one task |
| PATCH | `/api/v1/tasks/{task_id}` | Partially update a task |
| DELETE | `/api/v1/tasks/{task_id}` | Soft-delete a task |

Errors use `application/problem+json` with `type`, `title`, `status`, `detail`,
`instance`, `code`, and `request_id`.

## Test

```powershell
uv run pytest -q
uv run ruff check app tests
uv run mypy app
```
