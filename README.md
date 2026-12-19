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
recovery codes, and challenges cannot be replayed. To replace recovery codes, first
call `POST /api/v1/auth/reauthenticate` with the account password and a current TOTP
or unused recovery code, then call
`POST /api/v1/auth/mfa/recovery-codes/regenerate`. Regeneration invalidates every
previous recovery code, returns ten new codes once, and consumes the recent-authentication
proof. If the authenticator and all recovery codes are lost, the application provides no
email-only MFA bypass; operators must use an independently verified account-recovery
process outside this API.

OIDC is optional. Configure `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`,
and `OIDC_REDIRECT_URI` together, and register the exact callback URL
`/api/v1/auth/oauth/callback` with the provider. Production issuer and callback URLs
must use HTTPS. The starter validates RS256 ID tokens and uses authorization-code flow
with PKCE S256, state, and nonce. It does not support every provider-specific signing
algorithm or advanced federation feature. Existing accounts are never silently linked by
email: sign in locally, complete recent re-authentication, then explicitly start the link
flow. OIDC users with MFA enabled must also complete the local MFA challenge.

Provider discovery, token-exchange, and JWKS retrieval outages are reported as upstream
gateway failures (HTTP 502). Invalid ID tokens, unsupported signing algorithms, and
unknown signing keys are rejected as authentication failures (HTTP 401). The unit/API
suite includes provider-failure simulations in `tests/test_oidc_failures.py`; these do
not replace testing key rollover and outage behavior against the actual deployment
provider.

#### Run the real Keycloak integration locally

The repository includes a disposable Keycloak realm for interoperability testing. It
contains a test-only client secret and test account; never reuse either in a deployed
environment.

1. Start Keycloak from the repository root:

   ```bash
   docker compose --profile identity up -d keycloak
   ```

   Wait for http://localhost:8080 to become available. The realm import creates the
   `task-api` realm, confidential client `task-api-local`, and a test-only user.

2. Put these local-only values in your untracked `.env` file (not in source control):

   ```dotenv
   OIDC_ISSUER=http://localhost:8080/realms/task-api
   OIDC_CLIENT_ID=task-api-local
   OIDC_CLIENT_SECRET=task-api-local-dev-secret
   OIDC_REDIRECT_URI=http://localhost:8000/api/v1/auth/oauth/callback
   ```

   The callback URL must match the Keycloak client's registered redirect URI exactly.
   For this local profile, run the API on the host at port 8000 so the browser and API
   resolve the same issuer URL. For a containerized deployment, configure an issuer URL
   reachable by both the browser and the API, with a consistent issuer value in discovery
   metadata and ID tokens.

3. Start the API with that `.env` configuration, then install the Playwright browser:

   ```bash
   uv sync
   uv run playwright install chromium
   ```

4. Run the opt-in end-to-end test:

   ```bash
   RUN_KEYCLOAK_E2E=1 uv run pytest -m e2e tests/e2e/test_keycloak_oidc.py -q
   ```

   PowerShell:

   ```powershell
   $env:RUN_KEYCLOAK_E2E = "1"
   uv run pytest -m e2e tests/e2e/test_keycloak_oidc.py -q
   Remove-Item Env:RUN_KEYCLOAK_E2E
   ```

   The test follows the real browser redirect, signs in with the imported test user,
   verifies the returned Task API access token against `/auth/me`, checks the HttpOnly
   refresh cookie, and confirms that replaying the callback is rejected. The test is
   skipped unless explicitly enabled.

The automated Keycloak test covers a real authorization-code/PKCE login and one-use
callback state. It does not by itself certify production readiness, provider outage
behavior, signing-key rollover under live rotation, external-account recovery policy,
or deployment secret management. Before production, use a separate provider client and
realm, HTTPS callback URLs, unique secrets, tested backup/rotation procedures, and
provider-specific operational monitoring.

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
| POST | `/api/v1/auth/mfa/recovery-codes/regenerate` | Replace recovery codes after fresh password and MFA re-authentication |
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
