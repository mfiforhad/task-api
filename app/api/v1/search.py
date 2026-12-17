from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import text

from app.api.deps import CurrentUser, DbSession
from app.core.exceptions import BadRequestError
from app.core.rbac import is_admin
from app.schemas.search import SearchHit
from app.services.search import build_fuzzy, build_search

router = APIRouter(prefix="/search", tags=["search"])


@router.get(
    "/tasks",
    response_model=list[SearchHit],
    summary="Search tasks with PostgreSQL full-text search",
)
async def search_tasks(
    db: DbSession,
    current_user: CurrentUser,
    q: Annotated[str, Query(min_length=2, max_length=200)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> list[SearchHit]:
    query_text = q.strip()
    if not query_text:
        raise BadRequestError("Search query cannot be blank")
    owner_id = None if is_admin(current_user.role) else current_user.id

    rows = (
        await db.execute(build_search(query_text, owner_id=owner_id, limit=limit))
    ).all()
    if rows:
        return [
            SearchHit(
                id=task.id,
                title=task.title,
                status=task.status,
                snippet=snippet or task.title,
                rank=float(rank),
            )
            for task, rank, snippet in rows
        ]

    await db.execute(text("SET LOCAL pg_trgm.similarity_threshold = 0.2"))
    fuzzy = (
        await db.execute(build_fuzzy(query_text, owner_id=owner_id, limit=limit))
    ).all()
    return [
        SearchHit(
            id=task.id,
            title=task.title,
            status=task.status,
            snippet=task.title,
            rank=float(rank),
        )
        for task, rank, _ in fuzzy
    ]
