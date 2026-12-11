import logging
from datetime import UTC, datetime, timedelta
from typing import cast

from sqlalchemy import func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Job, OutboxEvent

logger = logging.getLogger("app.queue")

MAX_BACKOFF_SECONDS = 300


def now() -> datetime:
    return datetime.now(UTC)


def backoff_seconds(base: float, attempts: int) -> float:
    return min(MAX_BACKOFF_SECONDS, base * (2 ** max(0, attempts - 1)))


async def enqueue_job(
    db: AsyncSession,
    *,
    kind: str,
    owner_id,
    payload: dict,
    total: int,
    max_attempts: int,
    run_after: datetime | None = None,
    import_hash: str | None = None,
) -> Job:
    job = Job(
        owner_id=owner_id,
        kind=kind,
        import_hash=import_hash,
        payload=payload,
        total=total,
        max_attempts=max_attempts,
        run_after=run_after or now(),
    )
    db.add(job)
    await db.flush()
    await db.commit()
    await db.refresh(job)
    return job


async def claim_job(db: AsyncSession, worker_id: str) -> Job | None:
    """Claim one due job without blocking other workers.

    `SKIP LOCKED` lets each worker take a different row; nobody waits for a row
    another worker already owns.
    """
    stmt = (
        select(Job)
        .where(Job.status == "queued", Job.run_after <= func.now())
        .order_by(Job.run_after, Job.created_at)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    job = (await db.execute(stmt)).scalar_one_or_none()
    if job is None:
        return None
    job.status = "running"
    job.locked_by = worker_id
    job.locked_at = now()
    job.attempts += 1
    await db.commit()
    await db.refresh(job)
    return job


async def recover_stale_jobs(db: AsyncSession, stale_after_seconds: int) -> int:
    cutoff = now() - timedelta(seconds=stale_after_seconds)
    result = await db.execute(
        update(Job)
        .where(Job.status == "running", Job.locked_at < cutoff)
        .values(status="queued", locked_by=None, locked_at=None, run_after=func.now())
    )
    await db.commit()
    return cast(CursorResult, result).rowcount or 0


async def recover_stale_outbox(db: AsyncSession, stale_after_seconds: int) -> int:
    cutoff = now() - timedelta(seconds=stale_after_seconds)
    result = await db.execute(
        update(OutboxEvent)
        .where(
            OutboxEvent.processed_at.is_(None),
            OutboxEvent.dead_at.is_(None),
            OutboxEvent.locked_at.is_not(None),
            OutboxEvent.locked_at < cutoff,
        )
        .values(locked_at=None, locked_by=None)
    )
    await db.commit()
    return cast(CursorResult, result).rowcount or 0


async def claim_outbox(
    db: AsyncSession, worker_id: str, stale_after_seconds: int
) -> OutboxEvent | None:
    claimed_at = now()
    cutoff = claimed_at - timedelta(seconds=stale_after_seconds)
    stmt = (
        select(OutboxEvent)
        .where(
            OutboxEvent.processed_at.is_(None),
            OutboxEvent.dead_at.is_(None),
            OutboxEvent.available_at <= func.now(),
            or_(OutboxEvent.locked_at.is_(None), OutboxEvent.locked_at < cutoff),
        )
        .order_by(OutboxEvent.available_at, OutboxEvent.created_at)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    event = (await db.execute(stmt)).scalar_one_or_none()
    if event is None:
        return None
    event.locked_at = claimed_at
    event.locked_by = worker_id
    event.attempts += 1
    await db.commit()
    await db.refresh(event)
    return event
