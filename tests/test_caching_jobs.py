import asyncio
from collections.abc import Callable
from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import get_settings
from app.main import app
from app.models import Job, OutboxEvent, Task
from app.services.queue import claim_outbox
from app.worker import drain


def test_stats_are_cached_and_writes_invalidate(client: TestClient, user: dict) -> None:
    async def seed_cache() -> None:
        await app.state.cache.set_json(
            "tasks:stats:all",
            {"total": 999, "by_status": {"todo": 999}},
            ttl_seconds=30,
        )

    asyncio.run(seed_cache())
    cached = client.get("/api/v1/tasks/stats")
    assert cached.status_code == 200
    assert cached.json()["total"] == 999

    created = client.post(
        "/api/v1/tasks", json={"owner_id": user["id"], "title": "Invalidate me"}
    )
    assert created.status_code == 201

    fresh = client.get("/api/v1/tasks/stats")
    assert fresh.json()["total"] == 1
    assert fresh.json()["by_status"] == {"todo": 1}


def test_import_resumes_from_recorded_progress(client: TestClient, user: dict) -> None:
    async def seed() -> str:
        async with app.state.session_factory() as db:
            job = Job(
                owner_id=user["id"],
                kind="task_import",
                payload={"titles": ["One", "Two", "Three"]},
                total=3,
                processed=2,
                max_attempts=1,
            )
            db.add(job)
            db.add(Task(owner_id=user["id"], title="One"))
            db.add(Task(owner_id=user["id"], title="Two"))
            await db.commit()
            return str(job.id)

    job_id = asyncio.run(seed())
    assert (
        asyncio.run(drain(app.state.session_factory, get_settings(), "resume-worker"))
        == 1
    )

    response = client.get(f"/api/v1/jobs/{job_id}")
    body = response.json()
    assert body["status"] == "succeeded"
    assert body["processed"] == 3
    assert body["result"] == {"created": 1, "skipped": 2}

    tasks = client.get("/api/v1/tasks", params={"owner_id": user["id"]}).json()
    assert tasks["total"] == 3
    assert sorted(item["title"] for item in tasks["items"]) == ["One", "Three", "Two"]


def test_failed_job_goes_to_dead_letter(client: TestClient, user: dict) -> None:
    async def seed() -> str:
        async with app.state.session_factory() as db:
            job = Job(
                owner_id=user["id"],
                kind="task_import",
                payload={"titles": ["Only one"]},
                total=2,
                max_attempts=2,
            )
            db.add(job)
            await db.commit()
            return str(job.id)

    job_id = asyncio.run(seed())
    settings = get_settings().model_copy(update={"job_retry_backoff_seconds": 0.0})
    asyncio.run(drain(app.state.session_factory, settings, "dead-worker"))
    asyncio.run(drain(app.state.session_factory, settings, "dead-worker"))

    body = client.get(f"/api/v1/jobs/{job_id}").json()
    assert body["status"] == "dead"
    assert body["attempts"] == 2
    assert "does not match" in body["error"]


def test_successful_job_writes_an_outbox_event(
    client: TestClient, user: dict, run_worker: Callable[[], int]
) -> None:
    response = client.post(
        "/api/v1/tasks/import",
        json={"owner_id": user["id"], "titles": ["Event A", "Event B"]},
    )
    assert response.status_code == 202
    assert run_worker() == 1

    async def read_events() -> list[OutboxEvent]:
        async with app.state.session_factory() as db:
            rows = await db.scalars(select(OutboxEvent))
            return list(rows)

    events = asyncio.run(read_events())
    assert len(events) == 1
    assert events[0].topic == "task.import.completed"
    assert events[0].processed_at is not None
    assert events[0].attempts == 1


def test_import_rate_limit_returns_429(client: TestClient, user: dict) -> None:
    payload = {"owner_id": user["id"], "titles": ["Rate limited"]}
    statuses = [
        client.post("/api/v1/tasks/import", json=payload).status_code for _ in range(11)
    ]

    assert statuses[:10] == [202] * 10
    assert statuses[10] == 429

    limited = client.post("/api/v1/tasks/import", json=payload)
    assert limited.headers["Retry-After"].isdigit()


def test_import_completion_invalidates_stats(
    client: TestClient, user: dict, run_worker: Callable[[], int]
) -> None:
    assert client.get("/api/v1/tasks/stats").json()["total"] == 0

    response = client.post(
        "/api/v1/tasks/import",
        json={"owner_id": user["id"], "titles": ["Fresh A", "Fresh B"]},
    )
    assert response.status_code == 202
    assert run_worker() == 1

    stats = client.get("/api/v1/tasks/stats").json()
    assert stats["total"] == 2
    assert stats["by_status"] == {"todo": 2}


def test_outbox_claim_is_leased(client: TestClient) -> None:
    async def seed() -> str:
        async with app.state.session_factory() as db:
            event = OutboxEvent(topic="task.import.completed", payload={})
            db.add(event)
            await db.commit()
            return str(event.id)

    event_id = asyncio.run(seed())

    async def claim_twice() -> tuple[OutboxEvent | None, OutboxEvent | None]:
        async with app.state.session_factory() as db:
            first = await claim_outbox(db, "relay-a", 300)
        async with app.state.session_factory() as db:
            second = await claim_outbox(db, "relay-b", 300)
        return first, second

    first, second = asyncio.run(claim_twice())
    assert first is not None
    assert first.id == UUID(event_id)
    assert second is None


def test_outbox_failure_retries_then_dies(client: TestClient) -> None:
    async def seed() -> str:
        async with app.state.session_factory() as db:
            event = OutboxEvent(topic="unknown.topic", payload={}, max_attempts=2)
            db.add(event)
            await db.commit()
            return str(event.id)

    event_id = asyncio.run(seed())
    settings = get_settings().model_copy(update={"job_retry_backoff_seconds": 0.0})
    asyncio.run(drain(app.state.session_factory, settings, "outbox-worker"))

    async def read_event() -> OutboxEvent:
        async with app.state.session_factory() as db:
            event = await db.get(OutboxEvent, UUID(event_id))
            assert event is not None
            return event

    event = asyncio.run(read_event())
    assert event.dead_at is not None
    assert event.attempts == 2
    assert event.locked_at is None
    assert "unknown outbox topic" in (event.last_error or "")
