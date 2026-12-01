from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import get_db
from app.core.config import get_settings
from app.db.base import Base
from app.main import app

settings = get_settings()
test_engine = create_engine(settings.test_database_url)
TestingSessionLocal = sessionmaker(
    bind=test_engine,
    autoflush=False,
    expire_on_commit=False,
)


@pytest.fixture(scope="session", autouse=True)
def create_schema() -> Generator[None, None, None]:
    Base.metadata.drop_all(test_engine)
    Base.metadata.create_all(test_engine)
    yield
    Base.metadata.drop_all(test_engine)


@pytest.fixture(autouse=True)
def clean_tables() -> Generator[None, None, None]:
    yield
    with test_engine.begin() as connection:
        connection.execute(
            text(
                "TRUNCATE jobs, idempotency_records, comments, tasks, users "
                "RESTART IDENTITY CASCADE"
            )
        )


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    with TestingSessionLocal() as session:
        yield session


@pytest.fixture
def client(db_session: Session) -> Generator[TestClient, None, None]:
    def override_get_db() -> Generator[Session, None, None]:
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        app.state.session_factory = TestingSessionLocal
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def user(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/users",
        json={
            "email": "alice@example.com",
            "display_name": "Alice",
            "full_name": "Alice Johnson",
            "password": "correct-horse-battery",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()
