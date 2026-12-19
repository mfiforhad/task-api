from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

import httpx
import jwt
from fastapi import Depends, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.exceptions import (
    ForbiddenError,
    NotFoundError,
    TooManyRequestsError,
    UnauthorizedError,
)
from app.core.rbac import is_admin
from app.core.security import ACCESS_TOKEN, decode_token
from app.models import Task, User
from app.services.storage import Storage


async def get_db(request: Request) -> AsyncGenerator[AsyncSession, None]:
    factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with factory() as db:
        yield db


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_http_client(request: Request) -> httpx.AsyncClient:
    return request.app.state.http_client


def get_storage(request: Request) -> Storage:
    return request.app.state.storage


DbSession = Annotated[AsyncSession, Depends(get_db)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]
HttpClient = Annotated[httpx.AsyncClient, Depends(get_http_client)]
StorageDep = Annotated[Storage, Depends(get_storage)]

bearer_scheme = HTTPBearer(auto_error=False)


async def authenticate_access_token(
    token: str | None, db: AsyncSession, settings: Settings
) -> User:
    """Resolve an access token outside the HTTP dependency graph.

    WebSocket and SSE handlers cannot use `HTTPBearer`, so they call this
    helper directly after reading the token from a query parameter.
    """
    if not token:
        raise UnauthorizedError(
            "Missing access token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        claims = decode_token(token, settings, ACCESS_TOKEN)
    except jwt.InvalidTokenError as exc:
        raise UnauthorizedError(
            "Invalid or expired access token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    try:
        user_id = UUID(claims["sub"])
    except (KeyError, TypeError, ValueError) as exc:
        raise UnauthorizedError(
            "Invalid or expired access token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    user = await db.get(User, user_id)
    if user is None or not user.is_active:
        raise UnauthorizedError(
            "User is not active",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    db: DbSession,
    settings: SettingsDep,
) -> User:
    token = credentials.credentials if credentials is not None else None
    return await authenticate_access_token(token, db, settings)


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_recent_reauthentication(current_user: CurrentUser) -> User:
    authenticated_at = current_user.reauthenticated_at
    now = datetime.now(UTC)
    if (
        authenticated_at is None
        or authenticated_at.tzinfo is None
        or authenticated_at > now
        or now - authenticated_at > timedelta(minutes=5)
    ):
        raise ForbiddenError("Recent password and MFA re-authentication required")
    return current_user


RecentReauthenticatedUser = Annotated[User, Depends(require_recent_reauthentication)]


async def enforce_import_rate_limit(
    request: Request, current_user: CurrentUser, settings: SettingsDep
) -> None:
    if not settings.rate_limit_enabled:
        return
    limiter = request.app.state.rate_limiter
    retry_after = await limiter.hit(
        f"import:{current_user.id}",
        settings.import_rate_limit_per_minute,
        window_seconds=60,
    )
    if retry_after is not None:
        raise TooManyRequestsError(
            "Import rate limit exceeded. Try again later.",
            headers={"Retry-After": str(retry_after)},
        )


ImportRateLimit = Annotated[None, Depends(enforce_import_rate_limit)]


def require_admin(current_user: CurrentUser) -> User:
    if not is_admin(current_user.role):
        raise ForbiddenError("Administrator role required")
    return current_user


AdminUser = Annotated[User, Depends(require_admin)]


class Pagination:
    def __init__(
        self,
        limit: Annotated[int, Query(ge=1, le=100, description="Page size")] = 20,
        offset: Annotated[int, Query(ge=0, description="Rows to skip")] = 0,
    ) -> None:
        self.limit = limit
        self.offset = offset


PaginationDep = Annotated[Pagination, Depends()]


async def get_task_or_404(
    task_id: UUID, db: DbSession, current_user: CurrentUser
) -> Task:
    task = await db.get(Task, task_id)
    if task is None or task.deleted_at is not None:
        raise NotFoundError("Task not found")
    if not is_admin(current_user.role) and task.owner_id != current_user.id:
        raise NotFoundError("Task not found")
    return task


TaskDep = Annotated[Task, Depends(get_task_or_404)]
