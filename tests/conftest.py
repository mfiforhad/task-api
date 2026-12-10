import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable, Generator

import fakeredis.aioredis
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.api.deps import get_db
from app.core.cache import Cache
from app.core.config import get_settings
from app.core.rate_limit import login_limiter
from app.core.security import hash_password
from app.db.base import Base
from app.main import app
from app.models import User
from app.services.rate_limit import RedisRateLimiter
from app.services.realtime import Realtime
from app.services.storage import build_storage
from app.worker import drain

settings = get_settings()
test_engine = create_engine(settings.test_database_url)
sync_session_factory = sessionmaker(
    bind=test_engine, autoflush=False, expire_on_commit=False
)

test_async_engine = create_async_engine(
    settings.test_async_database_url, poolclass=NullPool
)
TestingSessionLocal = async_sessionmaker(
    bind=test_async_engine,
    autoflush=False,
    expire_on_commit=False,
)

TEST_PASSWORD = "correct-horse-battery-1"
ADMIN_EMAIL = "admin@example.com"


@pytest.fixture(scope="session", autouse=True)
def create_schema() -> Generator[None, None, None]:
    Base.metadata.drop_all(test_engine)
    with test_engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    Base.metadata.create_all(test_engine)
    yield
    Base.metadata.drop_all(test_engine)


@pytest.fixture(autouse=True)
def clean_tables() -> Generator[None, None, None]:
    login_limiter.reset()
    yield
    with test_engine.begin() as connection:
        connection.execute(
            text(
                "TRUNCATE inbound_webhook_events, webhook_deliveries, webhook_endpoints, "
                "attachments, chat_messages, chat_room_members, chat_rooms, audit_logs, "
                "refresh_tokens, action_tokens, outbox_events, jobs, idempotency_records, "
                "comments, tasks, users "
                "RESTART IDENTITY CASCADE"
            )
        )
    login_limiter.reset()


def _install_db_override() -> None:
    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with TestingSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db


@pytest.fixture
def client(tmp_path) -> Generator[TestClient, None, None]:
    """`client` is an authenticated administrator.

    Chapter 08 changed task access to require a token. Existing chapter 06/07
    tests keep working because an administrator may act on any owner. New auth
    tests replace the Authorization header with a member token.
    """
    admin = User(
        email=ADMIN_EMAIL,
        hashed_password=hash_password(TEST_PASSWORD),
        display_name="Admin",
        full_name="Test Administrator",
        role="admin",
        is_verified=True,
        is_active=True,
    )
    with sync_session_factory() as seed:
        seed.add(admin)
        seed.commit()

    _install_db_override()
    with TestClient(app) as test_client:
        test_settings = settings.model_copy(
            update={
                "storage_dir": str(tmp_path / "uploads"),
                "job_step_delay_seconds": 0.0,
                "email_via_worker": False,
            }
        )
        app.state.settings = test_settings
        app.state.storage = build_storage(test_settings)
        app.state.session_factory = TestingSessionLocal
        fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
        app.state.redis = fake_redis
        app.state.cache = Cache(fake_redis)
        app.state.rate_limiter = RedisRateLimiter(fake_redis, fallback=login_limiter)
        app.state.realtime = Realtime(fake_redis, settings)
        login = test_client.post(
            "/api/v1/auth/login",
            json={"email": ADMIN_EMAIL, "password": TEST_PASSWORD},
        )
        assert login.status_code == 200, login.text
        test_client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def run_worker() -> Callable[[], int]:
    def _run() -> int:
        worker_settings = app.state.settings.model_copy(
            update={"job_step_delay_seconds": 0.0}
        )
        return asyncio.run(
            drain(
                TestingSessionLocal,
                worker_settings,
                "test-worker",
                cache=app.state.cache,
            )
        )

    return _run


@pytest.fixture
def member_token(client: TestClient) -> dict:
    email = f"member-{uuid.uuid4().hex}@example.com"
    member = User(
        email=email,
        hashed_password=hash_password(TEST_PASSWORD),
        display_name="Member",
        full_name="Test Member",
        role="member",
        is_verified=True,
        is_active=True,
    )
    with sync_session_factory() as seed:
        seed.add(member)
        seed.commit()
        seed.refresh(member)
        member_id = member.id
    response = client.post(
        "/api/v1/auth/login", json={"email": email, "password": TEST_PASSWORD}
    )
    assert response.status_code == 200, response.text
    return {
        "id": member_id,
        "email": email,
        "headers": {"Authorization": f"Bearer {response.json()['access_token']}"},
    }


@pytest.fixture
def user(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": "alice@example.com",
            "display_name": "Alice",
            "full_name": "Alice Johnson",
            "password": TEST_PASSWORD,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()
