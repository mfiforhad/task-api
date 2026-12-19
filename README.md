# Task API

A FastAPI service built through the course chapters. Chapter 06 added users and task CRUD;
Chapter 07 added validated settings, structured request logs, RFC 9457 problem details,
cursor pagination, idempotency keys, CSV export, bulk creates, and long-running import jobs.
Chapter 08 adds email/password authentication, JWT access tokens, refresh-token rotation,
RBAC, object-level authorization, login throttling, audit logging, security headers, TOTP MFA,
and optional OpenID Connect (OIDC) login/account linking.
Chapter 09 adds external-service fan-out; Chapter 10 adds the durable queue, outbox, and
worker; Chapter 11 adds uploads and object storage, worker-backed email, signed webhooks,
CSV/Excel import, and full-text search.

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
uv run python -m app.worker
```

Run the worker in a second terminal. Open http://127.0.0.1:8000/docs.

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

### Multi-factor authentication and OIDC

TOTP MFA is opt-in per account. Before enabling it, set `TOTP_ENCRYPTION_KEY` in the
environment. Generate a fresh 32-byte key with:

```powershell
uv run python -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip('='))"
```

Keep this key outside the database and source control, back it up securely, and keep it
stable: losing it makes stored TOTP secrets undecryptable. The current versioned
ciphertext format does not implement online key rotation; plan a coordinated re-encryption
migration before changing the key. The setup endpoint returns an authenticator-app
provisioning URI. Enabling MFA returns recovery codes once; store them securely. Login
then returns an MFA challenge instead of access/refresh tokens until a TOTP or unused
recovery code is verified. MFA verification is rate-limited, and consumed TOTP steps,
recovery codes, and challenges cannot be replayed.

OIDC is optional. Configure `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`,
and `OIDC_REDIRECT_URI` together, and register the exact callback URL
`/api/v1/auth/oauth/callback` with the provider. Production issuer and callback URLs
must use HTTPS. The starter validates RS256 ID tokens and uses authorization-code flow
with PKCE S256, state, and nonce. It does not support every provider-specific signing
algorithm or advanced federation feature. Existing accounts are never silently linked by
email: sign in locally, complete recent re-authentication, then explicitly start the link
flow. OIDC users with MFA enabled must also complete the local MFA challenge.

For local development, leave all OIDC settings blank unless testing against a real
provider. Never commit production secrets or use a development encryption key in
production. Provider integration, JWKS key rollover, and deployment-specific callback
configuration must be tested against the actual identity provider before production use.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Service metadata |
| GET | `/version` | Service version |
| GET | `/api/v1/health` | API and database health |
| POST | `/api/v1/auth/register` | Register an unverified account |
| POST | `/api/v1/auth/verify-email` | Consume an email verification token |
| POST | `/api/v1/auth/login` | Exchange credentials for tokens or an MFA challenge |
| POST | `/api/v1/auth/refresh` | Rotate the refresh token |
| POST | `/api/v1/auth/logout` | Revoke the refresh token |
| GET | `/api/v1/auth/me` | Read the current user |
| POST | `/api/v1/auth/forgot-password` | Start a password reset |
| POST | `/api/v1/auth/reset-password` | Consume a reset token and revoke sessions |
| POST | `/api/v1/auth/reauthenticate` | Confirm password or MFA for a recent-authentication window |
| POST | `/api/v1/auth/mfa/setup` | Create an encrypted TOTP secret and provisioning URI |
| POST | `/api/v1/auth/mfa/enable` | Verify TOTP and enable MFA; returns one-time recovery codes |
| POST | `/api/v1/auth/mfa/verify` | Exchange an MFA challenge for access/refresh tokens |
| POST | `/api/v1/auth/mfa/disable` | Disable MFA after recent re-authentication |
| GET | `/api/v1/auth/oauth/login` | Start optional OIDC authorization-code login with PKCE |
| GET | `/api/v1/auth/oauth/callback` | Validate OIDC response and complete login/linking |
| POST | `/api/v1/auth/oauth/link` | Start linking an OIDC identity to the signed-in account |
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
| POST | `/api/v1/attachments` | Stream an upload with a 5 MB cap |
| POST | `/api/v1/attachments/presign` | Create an S3 pre-signed PUT |
| POST | `/api/v1/attachments/{id}/complete` | Verify and finalize a direct upload |
| GET | `/api/v1/attachments/{id}` | Download or redirect to a signed URL |
| POST | `/api/v1/webhooks/endpoints` | Register an outgoing webhook |
| GET | `/api/v1/webhooks/endpoints/{id}/deliveries` | Inspect delivery attempts |
| POST | `/api/v1/webhooks/inbound/{provider}` | Receive a signed provider callback |
| POST | `/api/v1/imports` | Upload CSV/XLSX for asynchronous import |
| GET | `/api/v1/imports/{job_id}/errors.csv` | Download row-level import errors |
| GET | `/api/v1/search/tasks` | Ranked full-text search with snippets |

Errors use `application/problem+json` with `type`, `title`, `status`, `detail`,
`instance`, `code`, and `request_id`.

## Test

```powershell
uv run pytest -q
uv run ruff check app tests
uv run mypy app tests
```
