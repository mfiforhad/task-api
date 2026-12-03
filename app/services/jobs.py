import asyncio
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Job, Task


async def run_import_job(
    job_id: UUID,
    owner_id: UUID,
    titles: list[str],
    session_factory: async_sessionmaker[AsyncSession],
    delay_seconds: float,
) -> None:
    async with session_factory() as db:
        job = await db.get(Job, job_id)
        if job is None:
            return
        try:
            job.status = "running"
            await db.commit()
            for title in titles:
                db.add(Task(owner_id=owner_id, title=title))
                job.processed += 1
                await db.commit()
                await asyncio.sleep(delay_seconds)
            job.status = "succeeded"
            job.result = {"created": len(titles)}
            await db.commit()
        except Exception as exc:  # noqa: BLE001
            await db.rollback()
            failed = await db.get(Job, job_id)
            if failed is not None:
                failed.status = "failed"
                failed.error = str(exc)
                await db.commit()
