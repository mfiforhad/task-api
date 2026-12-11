import argparse
import asyncio
import logging
import os
import socket
from datetime import timedelta

from redis.asyncio import Redis
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.cache import Cache
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.session import build_engine, build_session_factory
from app.models import Job, OutboxEvent
from app.services.jobs import execute_job
from app.services.queue import (
    backoff_seconds,
    claim_job,
    claim_outbox,
    now,
    recover_stale_jobs,
    recover_stale_outbox,
)
from app.services.webhook_delivery import drain_webhooks

logger = logging.getLogger("app.worker")


def _build_cache(settings: Settings) -> Cache | None:
    if not settings.cache_enabled:
        return None
    return Cache(Redis.from_url(settings.redis_url, decode_responses=True))


async def complete_job(db: AsyncSession, job_id, result: dict) -> None:
    job = await db.get(Job, job_id)
    if job is None:
        return
    job.status = "succeeded"
    job.result = result
    job.finished_at = now()
    job.locked_at = None
    job.locked_by = None
    if job.kind == "task_import":
        db.add(
            OutboxEvent(
                topic="task.import.completed",
                payload={
                    "job_id": str(job.id),
                    "owner_id": str(job.owner_id) if job.owner_id else None,
                    "created": result.get("created", 0),
                },
            )
        )
    await db.commit()


async def fail_job(
    db: AsyncSession, job_id, exc: Exception, settings: Settings
) -> None:
    job = await db.get(Job, job_id)
    if job is None:
        return
    job.error = str(exc)[:2000]
    job.locked_at = None
    job.locked_by = None
    if job.attempts >= job.max_attempts:
        job.status = "dead"
        job.finished_at = now()
        logger.error("job moved to dead letter", extra={"job_id": str(job.id)})
    else:
        delay = backoff_seconds(settings.job_retry_backoff_seconds, job.attempts)
        job.status = "queued"
        job.run_after = func.now() + timedelta(seconds=delay)
        logger.warning(
            "job will retry",
            extra={"job_id": str(job.id), "attempt": job.attempts, "delay": delay},
        )
    await db.commit()


async def deliver_event(event: OutboxEvent) -> None:
    """Replace this with a real email or webhook call.

    The lab writes a structured log line so delivery is visible without an
    external service. The contract is the same: the handler must be idempotent
    because delivery is at-least-once.
    """
    if event.topic == "task.import.completed":
        logger.info(
            "outbox delivered",
            extra={
                "topic": event.topic,
                "event_id": str(event.id),
                "payload": event.payload,
            },
        )
        return
    raise ValueError(f"unknown outbox topic: {event.topic}")


async def complete_outbox(db: AsyncSession, event_id) -> None:
    event = await db.get(OutboxEvent, event_id)
    if event is None:
        return
    event.processed_at = now()
    event.locked_at = None
    event.locked_by = None
    event.last_error = None
    await db.commit()


async def fail_outbox(
    db: AsyncSession, event_id, exc: Exception, settings: Settings
) -> None:
    event = await db.get(OutboxEvent, event_id)
    if event is None:
        return
    event.last_error = str(exc)[:2000]
    event.locked_at = None
    event.locked_by = None
    if event.attempts >= event.max_attempts:
        event.dead_at = now()
        logger.error(
            "outbox event moved to dead letter", extra={"event_id": str(event.id)}
        )
    else:
        delay = backoff_seconds(settings.job_retry_backoff_seconds, event.attempts)
        event.available_at = func.now() + timedelta(seconds=delay)
        logger.warning("outbox event will retry", extra={"event_id": str(event.id)})
    await db.commit()


async def run_one_job(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    worker_id: str,
    cache: Cache | None = None,
) -> bool:
    async with session_factory() as db:
        job = await claim_job(db, worker_id)
        if job is None:
            return False
        job_id = job.id

    try:
        async with session_factory() as db:
            claimed = await db.get(Job, job_id)
            if claimed is None:
                return False
            result = await execute_job(claimed.kind)(claimed, db, settings, cache)
        async with session_factory() as db:
            await complete_job(db, job_id, result)
    except Exception as exc:  # noqa: BLE001 - the queue owns the failure policy
        async with session_factory() as db:
            await fail_job(db, job_id, exc, settings)
    return True


async def run_one_outbox(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    worker_id: str,
) -> bool:
    async with session_factory() as db:
        event = await claim_outbox(db, worker_id, settings.worker_stale_after_seconds)
        if event is None:
            return False
        event_id = event.id

    try:
        await deliver_event(event)
        async with session_factory() as db:
            await complete_outbox(db, event_id)
    except Exception as exc:  # noqa: BLE001 - delivery failures are retried
        async with session_factory() as db:
            await fail_outbox(db, event_id, exc, settings)
    return True


async def drain(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    worker_id: str,
    *,
    cache: Cache | None = None,
    max_jobs: int | None = None,
) -> int:
    count = 0
    while max_jobs is None or count < max_jobs:
        did_work = await run_one_job(session_factory, settings, worker_id, cache)
        if not did_work:
            break
        count += 1
    while await run_one_outbox(session_factory, settings, worker_id):
        pass
    await drain_webhooks(session_factory, settings, worker_id)
    return count


async def run_forever(settings: Settings, worker_id: str) -> None:
    engine = build_engine(settings)
    session_factory = build_session_factory(engine)
    cache = _build_cache(settings)
    try:
        async with session_factory() as db:
            recovered_jobs = await recover_stale_jobs(
                db, settings.worker_stale_after_seconds
            )
            if recovered_jobs:
                logger.warning("recovered stale jobs", extra={"count": recovered_jobs})
            recovered_events = await recover_stale_outbox(
                db, settings.worker_stale_after_seconds
            )
            if recovered_events:
                logger.warning(
                    "recovered stale outbox events", extra={"count": recovered_events}
                )
        while True:
            processed = await drain(session_factory, settings, worker_id, cache=cache)
            if processed == 0:
                await asyncio.sleep(settings.worker_poll_interval_seconds)
    finally:
        if cache is not None:
            await cache.close()
        await engine.dispose()


async def run_once(settings: Settings, worker_id: str) -> int:
    engine = build_engine(settings)
    session_factory = build_session_factory(engine)
    cache = _build_cache(settings)
    try:
        async with session_factory() as db:
            await recover_stale_jobs(db, settings.worker_stale_after_seconds)
            await recover_stale_outbox(db, settings.worker_stale_after_seconds)
        return await drain(session_factory, settings, worker_id, cache=cache)
    finally:
        if cache is not None:
            await cache.close()
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Task API background worker")
    parser.add_argument("--once", action="store_true", help="drain and exit")
    parser.add_argument("--worker-id", default=f"{socket.gethostname()}:{os.getpid()}")
    args = parser.parse_args()

    settings = get_settings()
    configure_logging(settings.log_level)
    if args.once:
        processed = asyncio.run(run_once(settings, args.worker_id))
        logger.info("worker drained", extra={"processed": processed})
    else:
        logger.info("worker started", extra={"worker_id": args.worker_id})
        asyncio.run(run_forever(settings, args.worker_id))


if __name__ == "__main__":
    main()
