import base64
import csv
import hashlib
import io
import json
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Header, Query, Request, Response, status
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql.elements import ColumnElement

from app.api.deps import CurrentUser, DbSession, PaginationDep, SettingsDep, TaskDep
from app.core.exceptions import (
    BadRequestError,
    ForbiddenError,
    IdempotencyConflictError,
    NotFoundError,
    PayloadTooLargeError,
)
from app.core.rbac import is_admin
from app.models import IdempotencyRecord, Job, Task, User
from app.schemas.common import CursorPage, Page
from app.schemas.job import JobAccepted, TaskImport
from app.schemas.task import (
    BulkTaskCreate,
    TaskCreate,
    TaskRead,
    TaskStatus,
    TaskUpdate,
)
from app.services.jobs import run_import_job

router = APIRouter(prefix="/tasks", tags=["tasks"])

SORT_COLUMNS = {
    "created_at": Task.created_at,
    "updated_at": Task.updated_at,
    "title": Task.title,
}


def _effective_owner(current_user: User, owner_id: UUID | None) -> UUID | None:
    """Admins may act on any owner; members are pinned to themselves."""
    if is_admin(current_user.role):
        return owner_id
    if owner_id is not None and owner_id != current_user.id:
        raise ForbiddenError("You may only access your own tasks")
    return current_user.id


def _conditions(
    owner_id: UUID | None,
    status_filter: TaskStatus | None,
    q: str | None,
) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = [Task.deleted_at.is_(None)]
    if owner_id is not None:
        conditions.append(Task.owner_id == owner_id)
    if status_filter is not None:
        conditions.append(Task.status == status_filter)
    if q:
        pattern = f"%{q}%"
        conditions.append(or_(Task.title.ilike(pattern), Task.description.ilike(pattern)))
    return conditions


def _order_by(sort: str):
    descending = sort.startswith("-")
    field = sort.removeprefix("-")
    column = SORT_COLUMNS.get(field)
    if column is None:
        raise BadRequestError(
            "sort must be one of: title, created_at, updated_at; prefix with '-' for descending"
        )
    return column.desc() if descending else column.asc()


async def _offset_page(
    db: DbSession,
    conditions: list[ColumnElement[bool]],
    limit: int,
    offset: int,
    sort: str,
) -> Page[TaskRead]:
    total = await db.scalar(select(func.count()).select_from(Task).where(*conditions)) or 0
    tasks = (
        await db.scalars(
            select(Task)
            .where(*conditions)
            .order_by(_order_by(sort), Task.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return Page[TaskRead](
        items=[TaskRead.model_validate(task) for task in tasks],
        total=total,
        limit=limit,
        offset=offset,
    )


def _encode_cursor(task: Task) -> str:
    payload = json.dumps(
        {"created_at": task.created_at.isoformat(), "id": str(task.id)},
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        return datetime.fromisoformat(payload["created_at"]), UUID(payload["id"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise BadRequestError("Invalid cursor") from exc


def _request_hash(payload: TaskCreate) -> str:
    raw = json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


@router.post(
    "",
    response_model=TaskRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create a task",
)
async def create_task(
    payload: TaskCreate,
    db: DbSession,
    settings: SettingsDep,
    current_user: CurrentUser,
    idempotency_key: Annotated[
        str | None,
        Header(alias="Idempotency-Key", min_length=8, max_length=255),
    ] = None,
) -> Task | JSONResponse:
    owner_id = _effective_owner(current_user, payload.owner_id)
    assert owner_id is not None

    now = datetime.now(UTC)
    request_hash = _request_hash(payload)

    if idempotency_key:
        record = await db.get(IdempotencyRecord, idempotency_key)
        if record is not None:
            if record.expires_at <= now:
                await db.delete(record)
                await db.flush()
            elif record.request_hash != request_hash:
                raise IdempotencyConflictError(
                    "This Idempotency-Key was already used with a different request body"
                )
            else:
                return JSONResponse(
                    status_code=record.status_code,
                    content=record.response_body,
                    headers={"Idempotent-Replayed": "true"},
                )

    if await db.get(User, owner_id) is None:
        raise NotFoundError("Owner not found")

    task = Task(
        owner_id=owner_id,
        title=payload.title,
        description=payload.description,
        status=payload.status,
    )
    db.add(task)
    await db.flush()

    if idempotency_key:
        db.add(
            IdempotencyRecord(
                key=idempotency_key,
                request_hash=request_hash,
                status_code=status.HTTP_201_CREATED,
                response_body=TaskRead.model_validate(task).model_dump(mode="json"),
                expires_at=now + timedelta(seconds=settings.idempotency_ttl_seconds),
            )
        )

    try:
        await db.commit()
    except IntegrityError:
        # Two concurrent requests can both pass the read above and race to insert
        # the same primary key. The loser rolls back its task and replays the
        # winner's stored response instead of leaking a 500.
        await db.rollback()
        if idempotency_key is None:
            raise
        record = await db.get(IdempotencyRecord, idempotency_key)
        if record is None:
            raise
        if record.request_hash != request_hash:
            raise IdempotencyConflictError(
                "This Idempotency-Key was already used with a different request body"
            ) from None
        return JSONResponse(
            status_code=record.status_code,
            content=record.response_body,
            headers={"Idempotent-Replayed": "true"},
        )

    await db.refresh(task)
    return task


@router.get("", response_model=Page[TaskRead], summary="List tasks with offset pagination")
async def list_tasks(
    pagination: PaginationDep,
    db: DbSession,
    current_user: CurrentUser,
    owner_id: Annotated[UUID | None, Query(description="Filter by owner")] = None,
    status_filter: Annotated[
        TaskStatus | None, Query(alias="status", description="Filter by status")
    ] = None,
    q: Annotated[
        str | None, Query(max_length=100, description="Search title and description")
    ] = None,
    sort: Annotated[
        str, Query(description="created_at, -created_at, title, updated_at")
    ] = "created_at",
) -> Page[TaskRead]:
    return await _offset_page(
        db,
        _conditions(_effective_owner(current_user, owner_id), status_filter, q),
        pagination.limit,
        pagination.offset,
        sort,
    )


@router.get("/cursor", response_model=CursorPage[TaskRead], summary="List tasks with a cursor")
async def list_tasks_cursor(
    db: DbSession,
    current_user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(description="Opaque cursor from next_cursor")] = None,
    owner_id: Annotated[UUID | None, Query(description="Filter by owner")] = None,
    status_filter: Annotated[
        TaskStatus | None, Query(alias="status", description="Filter by status")
    ] = None,
    q: Annotated[
        str | None, Query(max_length=100, description="Search title and description")
    ] = None,
) -> CursorPage[TaskRead]:
    conditions = _conditions(_effective_owner(current_user, owner_id), status_filter, q)
    if cursor:
        created_at, task_id = _decode_cursor(cursor)
        conditions.append(
            or_(
                Task.created_at < created_at,
                and_(Task.created_at == created_at, Task.id < task_id),
            )
        )

    tasks = (
        await db.scalars(
            select(Task)
            .where(*conditions)
            .order_by(Task.created_at.desc(), Task.id.desc())
            .limit(limit + 1)
        )
    ).all()
    has_more = len(tasks) > limit
    items = tasks[:limit]
    next_cursor = _encode_cursor(items[-1]) if has_more and items else None
    return CursorPage[TaskRead](
        items=[TaskRead.model_validate(task) for task in items],
        next_cursor=next_cursor,
        has_more=has_more,
    )


@router.get("/export.csv", summary="Stream tasks as CSV")
async def export_tasks(
    request: Request,
    current_user: CurrentUser,
    owner_id: Annotated[UUID | None, Query(description="Filter by owner")] = None,
    status_filter: Annotated[
        TaskStatus | None, Query(alias="status", description="Filter by status")
    ] = None,
) -> StreamingResponse:
    conditions = _conditions(_effective_owner(current_user, owner_id), status_filter, None)
    session_factory = request.app.state.session_factory

    async def rows():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["id", "owner_id", "title", "status", "created_at"])
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)

        async with session_factory() as db:
            result = await db.stream_scalars(
                select(Task)
                .where(*conditions)
                .order_by(Task.created_at.asc())
                .execution_options(yield_per=100)
            )
            async for task in result:
                writer.writerow(
                    [task.id, task.owner_id, task.title, task.status, task.created_at]
                )
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate(0)

    return StreamingResponse(
        rows(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=tasks.csv"},
    )


@router.get(
    "/legacy",
    response_model=Page[TaskRead],
    deprecated=True,
    summary="Deprecated offset-paginated task list",
)
async def legacy_list_tasks(
    pagination: PaginationDep,
    db: DbSession,
    response: Response,
    current_user: CurrentUser,
    owner_id: Annotated[UUID | None, Query(description="Filter by owner")] = None,
    status_filter: Annotated[
        TaskStatus | None, Query(alias="status", description="Filter by status")
    ] = None,
) -> Page[TaskRead]:
    response.headers["Deprecation"] = "true"
    response.headers["Sunset"] = "Wed, 31 Dec 2026 23:59:59 GMT"
    response.headers["Link"] = '</api/v1/tasks>; rel="successor-version"'
    return await _offset_page(
        db,
        _conditions(_effective_owner(current_user, owner_id), status_filter, None),
        pagination.limit,
        pagination.offset,
        "created_at",
    )


@router.post(
    "/bulk",
    response_model=list[TaskRead],
    status_code=status.HTTP_201_CREATED,
    summary="Create up to 100 tasks in one transaction",
)
async def bulk_create_tasks(
    payload: BulkTaskCreate,
    db: DbSession,
    settings: SettingsDep,
    current_user: CurrentUser,
) -> list[Task]:
    if len(payload.tasks) > settings.max_bulk_tasks:
        raise PayloadTooLargeError(f"At most {settings.max_bulk_tasks} tasks per request")
    owner_id = _effective_owner(current_user, payload.owner_id)
    assert owner_id is not None
    if await db.get(User, owner_id) is None:
        raise NotFoundError("Owner not found")

    tasks = [
        Task(
            owner_id=owner_id,
            title=item.title,
            description=item.description,
            status=item.status,
        )
        for item in payload.tasks
    ]
    db.add_all(tasks)
    await db.commit()
    for task in tasks:
        await db.refresh(task)
    return tasks


@router.post(
    "/import",
    response_model=JobAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Start an asynchronous task import",
)
async def import_tasks(
    payload: TaskImport,
    background_tasks: BackgroundTasks,
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    current_user: CurrentUser,
) -> JobAccepted:
    if len(payload.titles) > settings.max_bulk_tasks:
        raise PayloadTooLargeError(f"At most {settings.max_bulk_tasks} titles per import")
    owner_id = _effective_owner(current_user, payload.owner_id)
    assert owner_id is not None
    if await db.get(User, owner_id) is None:
        raise NotFoundError("Owner not found")

    job = Job(
        owner_id=owner_id,
        kind="task_import",
        status="queued",
        total=len(payload.titles),
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(
        run_import_job,
        job.id,
        owner_id,
        payload.titles,
        request.app.state.session_factory,
        settings.job_step_delay_seconds,
    )
    return JobAccepted(
        job_id=job.id,
        status="queued",
        status_url=f"/api/v1/jobs/{job.id}",
    )


@router.get("/{task_id}", response_model=TaskRead, summary="Get one task")
async def get_task(task: TaskDep) -> Task:
    return task


@router.patch("/{task_id}", response_model=TaskRead, summary="Update a task")
async def update_task(payload: TaskUpdate, task: TaskDep, db: DbSession) -> Task:
    updates = payload.model_dump(exclude_unset=True)
    if updates.get("title") is None and "title" in updates:
        raise BadRequestError("title cannot be null")
    if updates.get("status") is None and "status" in updates:
        raise BadRequestError("status cannot be null")
    for field, value in updates.items():
        setattr(task, field, value)
    await db.commit()
    await db.refresh(task)
    return task


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Soft-delete a task")
async def delete_task(task: TaskDep, db: DbSession) -> Response:
    task.deleted_at = datetime.now(UTC)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
