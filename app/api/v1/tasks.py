from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response, status
from sqlalchemy import func, or_, select
from sqlalchemy.sql.elements import ColumnElement

from app.api.deps import DbSession, PaginationDep, TaskDep
from app.core.exceptions import BadRequestError, NotFoundError
from app.models import Task, User
from app.schemas.common import Page
from app.schemas.task import TaskCreate, TaskRead, TaskStatus, TaskUpdate

router = APIRouter(prefix="/tasks", tags=["tasks"])

SORT_COLUMNS = {
    "created_at": Task.created_at,
    "updated_at": Task.updated_at,
    "title": Task.title,
}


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


@router.post(
    "",
    response_model=TaskRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create a task",
)
def create_task(payload: TaskCreate, db: DbSession) -> Task:
    if db.get(User, payload.owner_id) is None:
        raise NotFoundError("Owner not found")

    task = Task(
        owner_id=payload.owner_id,
        title=payload.title,
        description=payload.description,
        status=payload.status,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


@router.get("", response_model=Page[TaskRead], summary="List tasks")
def list_tasks(
    pagination: PaginationDep,
    db: DbSession,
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
    conditions = _conditions(owner_id, status_filter, q)
    total = db.scalar(select(func.count()).select_from(Task).where(*conditions)) or 0
    tasks = db.scalars(
        select(Task)
        .where(*conditions)
        .order_by(_order_by(sort), Task.id.desc())
        .limit(pagination.limit)
        .offset(pagination.offset)
    ).all()
    return Page[TaskRead](
        items=[TaskRead.model_validate(task) for task in tasks],
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.get("/{task_id}", response_model=TaskRead, summary="Get one task")
def get_task(task: TaskDep) -> Task:
    return task


@router.patch("/{task_id}", response_model=TaskRead, summary="Update a task")
def update_task(payload: TaskUpdate, task: TaskDep, db: DbSession) -> Task:
    updates = payload.model_dump(exclude_unset=True)
    if updates.get("title") is None and "title" in updates:
        raise BadRequestError("title cannot be null")
    if updates.get("status") is None and "status" in updates:
        raise BadRequestError("status cannot be null")
    for field, value in updates.items():
        setattr(task, field, value)
    db.commit()
    db.refresh(task)
    return task


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Soft-delete a task")
def delete_task(task: TaskDep, db: DbSession) -> Response:
    task.deleted_at = datetime.now(UTC)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
