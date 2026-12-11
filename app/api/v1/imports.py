import csv
import io
import uuid
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, File, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import (
    CurrentUser,
    DbSession,
    ImportRateLimit,
    SettingsDep,
    StorageDep,
)
from app.core.exceptions import BadRequestError, ForbiddenError, NotFoundError
from app.core.rbac import is_admin
from app.models import Attachment, ImportRow, Job
from app.schemas.job import JobAccepted
from app.services.jobs import ImportFormatError, _rows
from app.services.queue import enqueue_job

router = APIRouter(prefix="/imports", tags=["imports"])

CSV_TYPES = {"text/csv", "application/vnd.ms-excel"}


@router.post(
    "",
    response_model=JobAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Upload a CSV or Excel file for asynchronous import",
)
async def create_import(
    db: DbSession,
    storage: StorageDep,
    settings: SettingsDep,
    current_user: CurrentUser,
    rate_limit: ImportRateLimit,
    file: Annotated[UploadFile, File()],
) -> JobAccepted:
    filename = Path(file.filename or "import.csv").name
    suffix = Path(filename).suffix.lower()
    if suffix not in {".csv", ".xlsx"}:
        raise BadRequestError("Only .csv and .xlsx files are supported")
    if suffix == ".csv" and file.content_type not in CSV_TYPES | {"text/plain"}:
        raise BadRequestError("Unsupported CSV content type")

    key = f"{current_user.id}/imports/{uuid.uuid4()}{suffix}"

    async def chunks():
        while chunk := await file.read(64 * 1024):
            yield chunk

    stored = await storage.save(chunks(), key, settings.max_upload_bytes)
    if stored.size == 0:
        await storage.delete(key)
        raise BadRequestError("File is empty")

    existing = await db.scalar(
        select(Job)
        .where(
            Job.kind == "csv_import",
            Job.owner_id == current_user.id,
            Job.import_hash == stored.checksum,
        )
        .order_by(Job.created_at.desc())
    )
    if existing is not None:
        await storage.delete(key)
        return JobAccepted(
            job_id=existing.id,
            status=existing.status,
            status_url=f"/api/v1/jobs/{existing.id}",
        )

    total = 0
    try:
        async for _ in _rows(storage, key, filename):
            total += 1
            if total > settings.import_max_rows:
                raise BadRequestError(
                    f"At most {settings.import_max_rows} rows per import"
                )
    except ImportFormatError as exc:
        await storage.delete(key)
        raise BadRequestError(str(exc)) from exc
    except BadRequestError:
        await storage.delete(key)
        raise
    if total == 0:
        await storage.delete(key)
        raise BadRequestError("File has no data rows")

    attachment = Attachment(
        owner_id=current_user.id,
        original_name=filename,
        content_type=file.content_type or "text/csv",
        size_bytes=stored.size,
        storage_key=key,
        checksum_sha256=stored.checksum,
        status="ready",
    )
    db.add(attachment)
    await db.flush()
    try:
        job = await enqueue_job(
            db,
            kind="csv_import",
            owner_id=current_user.id,
            payload={
                "attachment_id": str(attachment.id),
                "import_hash": stored.checksum,
            },
            total=total,
            max_attempts=settings.job_max_attempts,
            import_hash=stored.checksum,
        )
    except IntegrityError:
        await db.rollback()
        await storage.delete(key)
        existing = await db.scalar(
            select(Job).where(
                Job.kind == "csv_import",
                Job.owner_id == current_user.id,
                Job.import_hash == stored.checksum,
            )
        )
        if existing is None:
            raise
        return JobAccepted(
            job_id=existing.id,
            status=existing.status,
            status_url=f"/api/v1/jobs/{existing.id}",
        )
    return JobAccepted(
        job_id=job.id,
        status="queued",
        status_url=f"/api/v1/jobs/{job.id}",
    )


@router.get(
    "/{job_id}/errors.csv",
    summary="Download row-level import errors",
)
async def import_errors(
    job_id: uuid.UUID,
    request: Request,
    db: DbSession,
    current_user: CurrentUser,
) -> StreamingResponse:
    job = await db.get(Job, job_id)
    if job is None or job.kind != "csv_import":
        raise NotFoundError("Import job not found")
    if job.owner_id != current_user.id and not is_admin(current_user.role):
        raise ForbiddenError("You may only access your own import jobs")

    async def rows():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["row", "error"])
        yield "\ufeff" + buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)
        async with request.app.state.session_factory() as session:
            result = await session.stream_scalars(
                select(ImportRow)
                .where(ImportRow.job_id == job_id, ImportRow.status == "error")
                .order_by(ImportRow.row_number)
            )
            async for error in result:
                writer.writerow([error.row_number, error.error or "invalid row"])
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate(0)

    return StreamingResponse(
        rows(),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="import-{job_id}-errors.csv"'
        },
    )
