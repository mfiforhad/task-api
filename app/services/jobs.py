import time
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from app.models import Job, Task


def run_import_job(
    job_id: UUID,
    owner_id: UUID,
    titles: list[str],
    session_factory: sessionmaker[Session],
    delay_seconds: float,
) -> None:
    with session_factory() as db:
        job = db.get(Job, job_id)
        if job is None:
            return
        try:
            job.status = "running"
            db.commit()
            for title in titles:
                db.add(Task(owner_id=owner_id, title=title))
                job.processed += 1
                db.commit()
                time.sleep(delay_seconds)
            job.status = "succeeded"
            job.result = {"created": len(titles)}
            db.commit()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            failed = db.get(Job, job_id)
            if failed is not None:
                failed.status = "failed"
                failed.error = str(exc)
                db.commit()
