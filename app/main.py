from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis

from app.api.errors import install_error_handlers
from app.api.v1.router import router as v1_router
from app.core.cache import Cache
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.middleware import RequestContextMiddleware, SecurityHeadersMiddleware
from app.core.rate_limit import login_limiter
from app.db.session import build_engine, build_session_factory
from app.services.rate_limit import RedisRateLimiter
from app.services.realtime import Realtime
from app.services.storage import build_storage


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = build_engine(settings)
        app.state.settings = settings
        app.state.engine = engine
        app.state.session_factory = build_session_factory(engine)
        app.state.http_client = httpx.AsyncClient(
            timeout=settings.integration_timeout_seconds
        )
        redis = Redis.from_url(settings.redis_url, decode_responses=True)
        app.state.redis = redis
        app.state.cache = Cache(redis)
        app.state.rate_limiter = RedisRateLimiter(redis, fallback=login_limiter)
        app.state.realtime = Realtime(redis, settings)
        app.state.storage = build_storage(settings)
        yield
        await app.state.cache.close()
        await app.state.http_client.aclose()
        await engine.dispose()

    app = FastAPI(
        title=settings.app_name,
        version="1.5.0",
        description=(
            "A professional Task API: validated settings, structured logs, "
            "RFC 9457 problem details, cursor pagination, idempotency keys, "
            "long-running jobs, authentication, real-time chat, and async I/O."
        ),
        lifespan=lifespan,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url="/redoc" if settings.docs_enabled else None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
        openapi_tags=[
            {"name": "meta", "description": "Service metadata."},
            {"name": "health", "description": "Health and readiness checks."},
            {
                "name": "auth",
                "description": "Registration, login, refresh rotation, and password reset.",
            },
            {"name": "users", "description": "Admin-only user lookup."},
            {
                "name": "tasks",
                "description": "Task CRUD, cursor pagination, export, and import.",
            },
            {"name": "jobs", "description": "Long-running job status."},
            {
                "name": "integrations",
                "description": "Concurrent external service health.",
            },
            {
                "name": "chat",
                "description": "Chat rooms, history, presence, WebSockets, and SSE.",
            },
            {
                "name": "attachments",
                "description": "Uploads, object storage, and downloads.",
            },
            {
                "name": "imports",
                "description": "CSV and Excel imports with error reports.",
            },
            {
                "name": "search",
                "description": "PostgreSQL full-text and trigram search.",
            },
            {
                "name": "webhooks",
                "description": "Outgoing endpoints and signed inbound callbacks.",
            },
        ],
    )

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestContextMiddleware)
    install_error_handlers(app)
    app.include_router(v1_router, prefix=settings.api_v1_prefix)

    @app.get("/", tags=["meta"], summary="Service metadata")
    def root() -> dict[str, str]:
        return {
            "name": settings.app_name,
            "version": "1.5.0",
            "docs": "/docs" if settings.docs_enabled else "disabled",
            "api": settings.api_v1_prefix,
        }

    @app.get("/version", tags=["meta"], summary="Service version")
    def version() -> dict[str, str]:
        return {"version": "1.5.0"}

    return app


app = create_app()
