import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, cast
from uuid import UUID

import anyio
from fastapi import APIRouter, File, Form, Request, UploadFile, status
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import select

from app.api.deps import CurrentUser, DbSession, SettingsDep, StorageDep
from app.core.exceptions import BadRequestError, ForbiddenError, NotFoundError
from app.core.rbac import is_admin
from app.models import Attachment, Task
from app.schemas.attachment import AttachmentRead, PresignedUpload, PresignRequest
from app.services.storage import (
    S3Storage,
    ensure_upload_type,
    has_magic,
    matches_magic,
    safe_download_name,
)

router = APIRouter(prefix="/attachments", tags=["attachments"])
logger = logging.getLogger("app.attachments")


def _read(
    attachment: Attachment, request: Request, storage: StorageDep
) -> AttachmentRead:
    read = AttachmentRead.model_validate(attachment)
    read.download_url = storage.download_url(attachment.storage_key, 300)
    return read


async def _owned_task(
    db: DbSession, current_user: CurrentUser, task_id: UUID | None
) -> None:
    if task_id is None:
        return
    task = await db.get(Task, task_id)
    if task is None or task.deleted_at is not None:
        raise NotFoundError("Task not found")
    if not is_admin(current_user.role) and task.owner_id != current_user.id:
        raise ForbiddenError("You may only attach files to your own tasks")


@router.post(
    "",
    response_model=AttachmentRead,
    status_code=status.HTTP_201_CREATED,
    summary="Upload an attachment",
)
async def upload_attachment(
    request: Request,
    db: DbSession,
    storage: StorageDep,
    settings: SettingsDep,
    current_user: CurrentUser,
    file: Annotated[UploadFile, File()],
    task_id: Annotated[UUID | None, Form()] = None,
) -> AttachmentRead:
    ensure_upload_type(file.content_type, settings.allowed_upload_types)
    await _owned_task(db, current_user, task_id)

    head = await file.read(16)
    if not matches_magic(file.content_type, head) and file.content_type not in {
        "text/csv",
        "text/plain",
    }:
        raise BadRequestError("File content does not match its content type")
    await file.seek(0)

    original_name = Path(file.filename or "upload").name[:255] or "upload"
    suffix = Path(original_name).suffix.lower()[:10]
    key = f"{current_user.id}/attachments/{uuid.uuid4()}{suffix}"

    async def chunks():
        while chunk := await file.read(64 * 1024):
            yield chunk

    stored = await storage.save(chunks(), key, settings.max_upload_bytes)
    if stored.size == 0:
        await storage.delete(key)
        raise BadRequestError("File is empty")

    attachment = Attachment(
        owner_id=current_user.id,
        task_id=task_id,
        original_name=original_name,
        content_type=file.content_type or "application/octet-stream",
        size_bytes=stored.size,
        storage_key=key,
        checksum_sha256=stored.checksum,
        status="ready",
        validated_at=datetime.now(UTC),
    )
    db.add(attachment)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        await storage.delete(key)
        raise
    await db.refresh(attachment)
    return _read(attachment, request, storage)


@router.post(
    "/presign",
    response_model=PresignedUpload,
    status_code=status.HTTP_201_CREATED,
    summary="Create an S3 presigned upload",
)
async def presign_upload(
    payload: PresignRequest,
    db: DbSession,
    storage: StorageDep,
    settings: SettingsDep,
    current_user: CurrentUser,
) -> PresignedUpload:
    if not isinstance(storage, S3Storage):
        raise BadRequestError("Presigned uploads require STORAGE_BACKEND=s3")
    ensure_upload_type(payload.content_type, settings.allowed_upload_types)
    if not has_magic(payload.content_type):
        raise BadRequestError("Presigned uploads require a binary file type")
    if payload.size_bytes > settings.max_upload_bytes:
        raise BadRequestError("File is too large")

    suffix = Path(payload.filename).suffix.lower()[:10]
    key = f"{current_user.id}/attachments/{uuid.uuid4()}{suffix}"
    attachment = Attachment(
        owner_id=current_user.id,
        original_name=Path(payload.filename).name[:255],
        content_type=payload.content_type,
        size_bytes=payload.size_bytes,
        storage_key=key,
        checksum_sha256="",
        status="pending",
    )
    db.add(attachment)
    await db.commit()
    await db.refresh(attachment)
    return PresignedUpload(
        attachment_id=attachment.id,
        key=key,
        upload_url=storage.upload_url(
            key, payload.content_type, settings.presign_expiry_seconds
        ),
        expires_in=settings.presign_expiry_seconds,
    )


@router.post(
    "/{attachment_id}/complete",
    response_model=AttachmentRead,
    summary="Finalize a presigned upload",
)
async def complete_upload(
    attachment_id: UUID,
    request: Request,
    db: DbSession,
    storage: StorageDep,
    current_user: CurrentUser,
) -> AttachmentRead:
    attachment = await db.scalar(
        select(Attachment).where(Attachment.id == attachment_id).with_for_update()
    )
    if attachment is None:
        raise NotFoundError("Attachment not found")
    if attachment.owner_id != current_user.id and not is_admin(current_user.role):
        raise NotFoundError("Attachment not found")
    if attachment.status == "ready":
        return _read(attachment, request, storage)
    if attachment.status == "rejected":
        raise BadRequestError(attachment.rejected_reason or "Upload was rejected")

    try:
        s3_storage = cast(S3Storage, storage)
        info = await anyio.to_thread.run_sync(
            s3_storage.head, attachment.storage_key
        )
        head = await storage.read_prefix(attachment.storage_key, 32)
    except Exception as exc:
        raise BadRequestError("Uploaded object was not found") from exc

    size = int(info["ContentLength"])
    reason: str | None = None
    if size != attachment.size_bytes:
        reason = "Uploaded object size does not match the declared size"
    elif info.get("ContentType") != attachment.content_type:
        reason = "Uploaded object type does not match"
    elif not has_magic(attachment.content_type):
        reason = "Presigned uploads require a binary file type"
    elif not matches_magic(attachment.content_type, head):
        reason = "Uploaded object content does not match its declared type"
    if reason is not None:
        try:
            await storage.delete(attachment.storage_key)
        except Exception as exc:  # noqa: BLE001 - cleanup must not mask rejection
            logger.warning(
                "failed to delete rejected upload",
                extra={"key": attachment.storage_key, "error": str(exc)},
            )
        attachment.status = "rejected"
        attachment.rejected_reason = reason
        attachment.validated_at = datetime.now(UTC)
        await db.commit()
        raise BadRequestError(reason)

    attachment.size_bytes = size
    attachment.status = "ready"
    attachment.validated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(attachment)
    return _read(attachment, request, storage)


@router.get(
    "/by-key/{key:path}",
    summary="Download an attachment by storage key",
)
async def download_by_key(
    key: str,
    db: DbSession,
    storage: StorageDep,
    current_user: CurrentUser,
):
    attachment = await db.scalar(
        select(Attachment).where(Attachment.storage_key == key)
    )
    if attachment is None:
        raise NotFoundError("Attachment not found")
    if attachment.status != "ready":
        raise NotFoundError("Attachment not found")
    if attachment.owner_id != current_user.id and not is_admin(current_user.role):
        raise NotFoundError("Attachment not found")
    if isinstance(storage, S3Storage):
        return RedirectResponse(storage.download_url(key, 300))
    return FileResponse(
        storage.path_for(key),
        media_type=attachment.content_type,
        filename=safe_download_name(attachment.original_name),
    )


@router.get(
    "/{attachment_id}/metadata",
    response_model=AttachmentRead,
    summary="Get attachment metadata",
)
async def get_attachment_metadata(
    attachment_id: UUID,
    request: Request,
    db: DbSession,
    storage: StorageDep,
    current_user: CurrentUser,
) -> AttachmentRead:
    attachment = await db.get(Attachment, attachment_id)
    if attachment is None:
        raise NotFoundError("Attachment not found")
    if attachment.owner_id != current_user.id and not is_admin(current_user.role):
        raise NotFoundError("Attachment not found")
    return _read(attachment, request, storage)


@router.get(
    "/{attachment_id}",
    summary="Download an attachment",
    response_model=None,
)
async def download_attachment(
    attachment_id: UUID,
    db: DbSession,
    storage: StorageDep,
    settings: SettingsDep,
    current_user: CurrentUser,
):
    attachment = await db.get(Attachment, attachment_id)
    if attachment is None or attachment.status != "ready":
        raise NotFoundError("Attachment not found")
    if attachment.owner_id != current_user.id and not is_admin(current_user.role):
        raise NotFoundError("Attachment not found")
    if isinstance(storage, S3Storage):
        return RedirectResponse(
            storage.download_url(
                attachment.storage_key, settings.presign_expiry_seconds
            ),
            status_code=302,
        )
    return FileResponse(
        storage.path_for(attachment.storage_key),
        media_type=attachment.content_type,
        filename=safe_download_name(attachment.original_name),
        content_disposition_type="attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.delete(
    "/{attachment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an attachment",
)
async def delete_attachment(
    attachment_id: UUID,
    db: DbSession,
    storage: StorageDep,
    current_user: CurrentUser,
) -> None:
    attachment = await db.get(Attachment, attachment_id)
    if attachment is None:
        raise NotFoundError("Attachment not found")
    if attachment.owner_id != current_user.id and not is_admin(current_user.role):
        raise NotFoundError("Attachment not found")
    await storage.delete(attachment.storage_key)
    await db.delete(attachment)
    await db.commit()
