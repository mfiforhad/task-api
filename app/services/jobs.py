import asyncio
import csv
import io
import zipfile
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import Cache, invalidate_task_stats
from app.core.config import Settings
from app.models import Attachment, ImportRow, Job, Task
from app.services.email_jobs import run_email_job
from app.services.storage import Storage, build_storage

VALID_STATUSES = {"todo", "in_progress", "done"}
IMPORT_HEADER = ["title", "description", "status"]
MAX_XLSX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024


class ImportFormatError(ValueError):
    """The uploaded file is not a valid import spreadsheet."""


async def run_import_job(
    job: Job, db: AsyncSession, settings: Settings, cache: Cache | None = None
) -> dict:
    """Create the requested tasks, resuming from the committed row count."""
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


def _header(values: list[Any] | tuple[Any, ...]) -> list[str]:
    return [str(value or "").strip().lower() for value in values]


def _validate_header(header: list[str]) -> None:
    if header != IMPORT_HEADER:
        raise ImportFormatError("header must be exactly: title,description,status")


def _dataset_row(
    header: list[str], values: list[str] | tuple[Any, ...]
) -> dict[str, Any]:
    normalized = list(values)
    if len(normalized) != len(header):
        return {
            "__row_error": (f"expected {len(header)} columns, got {len(normalized)}")
        }
    return dict(zip(header, normalized, strict=True))


async def _rows(
    storage: Storage, key: str, filename: str
) -> AsyncIterator[tuple[int, dict[str, Any]]]:
    if filename.lower().endswith(".xlsx"):
        data = b"".join([chunk async for chunk in storage.open(key)])
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                uncompressed = sum(item.file_size for item in archive.infolist())
        except zipfile.BadZipFile as exc:
            raise ImportFormatError("file is not a valid .xlsx workbook") from exc
        if uncompressed > MAX_XLSX_UNCOMPRESSED_BYTES:
            raise ImportFormatError("workbook expands beyond the safe limit")
        from openpyxl import load_workbook  # type: ignore[import-untyped]

        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        sheet = workbook.active
        rows = sheet.iter_rows(values_only=True)
        header = _header(next(rows, []))
        try:
            _validate_header(header)
        except ImportFormatError:
            workbook.close()
            raise
        for number, values in enumerate(rows, start=2):
            yield number, _dataset_row(header, values)
        workbook.close()
        return

    try:
        lines = [line async for line in storage.iter_lines(key)]
    except UnicodeDecodeError as exc:
        raise ImportFormatError("file is not valid UTF-8") from exc
    if not lines:
        raise ImportFormatError("file is empty")
    reader = csv.reader(lines)
    try:
        header = _header(next(reader))
        _validate_header(header)
        for number, values in enumerate(reader, start=2):
            yield number, _dataset_row(header, values)
    except csv.Error as exc:
        raise ImportFormatError(f"invalid CSV: {exc}") from exc


def _clean_row(row: dict[str, Any]) -> tuple[str, str | None, str] | str:
    if row.get("__row_error"):
        return str(row["__row_error"])
    title = str(row.get("title") or "").strip()
    if not title:
        return "title is required"
    if len(title) > 200:
        return "title exceeds 200 characters"
    description = str(row.get("description") or "").strip() or None
    if "\0" in title or (description is not None and "\0" in description):
        return "NUL bytes are not allowed"
    if description is not None and len(description) > 5000:
        return "description exceeds 5000 characters"
    status = str(row.get("status") or "todo").strip().lower() or "todo"
    if status not in VALID_STATUSES:
        return f"unknown status: {status}"
    return title, description, status


async def _import_counts(db: AsyncSession, job_id: Any) -> tuple[int, int]:
    rows = (
        await db.execute(
            select(ImportRow.status, func.count())
            .where(ImportRow.job_id == job_id)
            .group_by(ImportRow.status)
        )
    ).all()
    counts = {status: count for status, count in rows}
    return counts.get("created", 0), counts.get("error", 0)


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
    source_checksum = await storage.checksum(attachment.storage_key)
    expected_checksum = payload.get("import_hash") or job.import_hash
    if expected_checksum and source_checksum != expected_checksum:
        raise ValueError("import source changed after upload")
    if job.import_hash is None:
        job.import_hash = source_checksum

    start = job.processed
    rows_seen = 0
    async for number, row in _rows(
        storage, attachment.storage_key, attachment.original_name
    ):
        rows_seen += 1
        if rows_seen <= job.processed:
            continue
        cleaned = _clean_row(row)
        if isinstance(cleaned, str):
            db.add(
                ImportRow(
                    job_id=job.id,
                    row_number=number,
                    status="error",
                    error=cleaned,
                )
            )
        else:
            title, description, status = cleaned
            task = Task(
                owner_id=job.owner_id,
                title=title,
                description=description,
                status=status,
            )
            db.add(task)
            await db.flush()
            db.add(
                ImportRow(
                    job_id=job.id,
                    row_number=number,
                    status="created",
                    task_id=task.id,
                )
            )
        job.processed = rows_seen
        await db.commit()
        await asyncio.sleep(settings.job_step_delay_seconds)

    if rows_seen != job.total:
        raise ValueError(
            f"import row count changed: expected {job.total}, parsed {rows_seen}"
        )

    if cache is not None:
        await invalidate_task_stats(cache, job.owner_id)
    created, error_count = await _import_counts(db, job.id)
    error_rows = (
        await db.scalars(
            select(ImportRow)
            .where(ImportRow.job_id == job.id, ImportRow.status == "error")
            .order_by(ImportRow.row_number)
            .limit(1000)
        )
    ).all()
    return {
        "created": created,
        "skipped": start,
        "errors": [
            {"row": item.row_number, "error": item.error or "invalid row"}
            for item in error_rows
        ],
        "error_count": error_count,
    }


def execute_job(kind: str):
    if kind == "task_import":
        return run_import_job
    if kind == "csv_import":
        return run_csv_import_job
    if kind == "email.send":
        return run_email_job
    raise ValueError(f"unknown job kind: {kind}")
