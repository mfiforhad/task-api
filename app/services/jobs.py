import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import Cache, invalidate_task_stats
from app.core.config import Settings
from app.models import Job, Task


async def run_import_job(
    job: Job, db: AsyncSession, settings: Settings, cache: Cache | None = None
) -> dict:
    """Create the requested tasks, resuming from `job.processed`.

    Work and progress are committed together. If a worker dies after creating a
    task, the recorded progress has advanced with it, so a retry skips the work
    that already happened instead of duplicating it.
    """
    payload = job.payload or {}
    titles = list(payload.get("titles", []))
    if len(titles) != job.total:
        raise ValueError("job payload does not match the recorded total")
    if job.owner_id is None:
        raise ValueError("import job has no owner")

    skipped = job.processed
    for index in range(skipped, len(titles)):
        db.add(Task(owner_id=job.owner_id, title=titles[index]))
        job.processed = index + 1
        await db.commit()
        await asyncio.sleep(settings.job_step_delay_seconds)

    if cache is not None:
        await invalidate_task_stats(cache, job.owner_id)
    return {"created": len(titles) - skipped, "skipped": skipped}


def execute_job(kind: str):
    if kind == "task_import":
        return run_import_job
    raise ValueError(f"unknown job kind: {kind}")
