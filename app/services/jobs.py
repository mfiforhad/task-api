import asyncio
import csv
import io
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import Cache, invalidate_task_stats
from app.core.config import Settings
from app.models import Attachment, Job, Task
from app.services.email_jobs import run_email_job
from app.services.storage import Storage, build_storage

VALID_STATUSES = {"todo", "in_progress", "done"}


async def run_import_job(
    job: Job, db: AsyncSession, settings: Settings, cache: Cache | None = None
) -> dict:
    """Create the requested tasks, resuming from `job.processed`."""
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


async def _rows(
    storage: Storage, key: str, filename: str
) -> AsyncIterator[tuple[int, dict[str, Any]]]:
    if filename.lower().endswith(".xlsx"):
        data = b"".join([chunk async for chunk in storage.open(key)])
        from openpyxl import load_workbook  # type: ignore[import-untyped]

        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        sheet = workbook.active
        rows = sheet.iter_rows(values_only=True)
        header = [str(value or "").strip().lower() for value in next(rows, [])]
        for number, values in enumerate(rows, start=2):
            yield number, dict(zip(header, values, strict=False))
        workbook.close()
        return

    lines = [line async for line in storage.iter_lines(key)]
    if not lines:
        return
    reader = csv.DictReader(lines)
    for number, row in enumerate(reader, start=2):
        yield number, row


def _clean_row(row: dict[str, Any]) -> tuple[str, str | None, str] | str:
    title = str(row.get("title") or "").strip()
    if not title:
        return "title is required"
    if len(title) > 200:
        return "title exceeds 200 characters"
    description = str(row.get("description") or "").strip() or None
    if description is not None and len(description) > 5000:
        return "description exceeds 5000 characters"
    status = str(row.get("status") or "todo").strip().lower() or "todo"
    if status not in VALID_STATUSES:
        return f"unknown status: {status}"
    return title, description, status


async def run_csv_import_job(
    job: Job, db: AsyncSession, settings: Settings, cache: Cache | None = None
) -> dict:
    payload = job.payload or {}
    attachment_id = payload.get("attachment_id")
    if attachment_id is None or job.owner_id is None:
        raise ValueError("import job is missing an attachment or owner")
    attachment = await db.get(Attachment, attachment_id)
    if attachment is None or attachment.owner_id != job.owner_id:
        raise ValueError("import attachment not found")

    storage = build_storage(settings)
    errors: list[dict[str, Any]] = []
    created = 0
    index = 0
    async for number, row in _rows(storage, attachment.storage_key, attachment.original_name):
        index += 1
        if index <= job.processed:
            continue
        cleaned = _clean_row(row)
        if isinstance(cleaned, str):
            errors.append({"row": number, "error": cleaned})
        else:
            title, description, status = cleaned
            db.add(
                Task(
                    owner_id=job.owner_id,
                    title=title,
                    description=description,
                    status=status,
                )
            )
            created += 1
        job.processed = index
        await db.commit()
        await asyncio.sleep(settings.job_step_delay_seconds)

    if job.processed != job.total:
        job.total = job.processed
        await db.commit()
    if cache is not None:
        await invalidate_task_stats(cache, job.owner_id)
    return {
        "created": created,
        "skipped": min(index, job.processed),
        "errors": errors[:1000],
        "error_count": len(errors),
    }


def execute_job(kind: str):
    if kind == "task_import":
        return run_import_job
    if kind == "csv_import":
        return run_csv_import_job
    if kind == "email.send":
        return run_email_job
    raise ValueError(f"unknown job kind: {kind}")
