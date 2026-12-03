# Task API

A FastAPI service built through the course chapters. Chapter 06 added users and task CRUD;
Chapter 07 added validated settings, structured request logs, RFC 9457 problem details,
cursor pagination, idempotency keys, CSV export, bulk creates, and long-running import jobs.
Chapter 08 adds email/password authentication, JWT access tokens, refresh-token rotation,
RBAC, object-level authorization, login throttling, audit logging, and security headers.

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

## Authentication

Register, verify the emailed link (the development outbox logs it), then log in:

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"ada@example.com","display_name":"Ada","password":"correct-horse-battery-1"}'

curl -s -X POST http://127.0.0.1:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"ada@example.com","password":"correct-horse-battery-1"}'
```

Access tokens go in `Authorization: Bearer <token>`. Refresh tokens are stored in an
`HttpOnly`, `SameSite=Strict` cookie by default. `POST /api/v1/auth/refresh` rotates the
refresh token; reusing a revoked token revokes the whole token family.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Service metadata |
| GET | `/version` | Service version |
| GET | `/api/v1/health` | API and database health |
| POST | `/api/v1/auth/register` | Register an unverified account |
| POST | `/api/v1/auth/verify-email` | Consume an email verification token |
| POST | `/api/v1/auth/login` | Exchange credentials for tokens |
| POST | `/api/v1/auth/refresh` | Rotate the refresh token |
| POST | `/api/v1/auth/logout` | Revoke the refresh token |
| GET | `/api/v1/auth/me` | Read the current user |
| POST | `/api/v1/auth/forgot-password` | Start a password reset |
| POST | `/api/v1/auth/reset-password` | Consume a reset token and revoke sessions |
| POST | `/api/v1/users` | Create a pre-verified user (admin only) |
| GET | `/api/v1/users` | List users (admin only) |
| POST | `/api/v1/tasks` | Create a task (auth required; supports `Idempotency-Key`) |
| GET | `/api/v1/tasks` | Offset-paginated task list (own tasks for members) |
| GET | `/api/v1/tasks/cursor` | Cursor-paginated task list |
| GET | `/api/v1/tasks/export.csv` | Stream tasks as CSV |
| POST | `/api/v1/tasks/bulk` | Create up to 100 tasks |
| POST | `/api/v1/tasks/import` | Start an asynchronous import job |
| GET | `/api/v1/jobs/{job_id}` | Poll an import job |
| GET | `/api/v1/tasks/{task_id}` | Fetch one task (404 for other owners) |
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
