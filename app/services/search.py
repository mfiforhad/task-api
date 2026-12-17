from typing import Any
from uuid import UUID

from sqlalchemy import Select, func, select

from app.models import Task


def build_search(
    q: str, *, owner_id: UUID | None = None, limit: int = 20
) -> Select[Any]:
    tsquery = func.websearch_to_tsquery("english", q)
    rank = func.ts_rank_cd(Task.search_vector, tsquery).label("rank")
    snippet = func.ts_headline(
        "english",
        func.coalesce(Task.description, Task.title),
        tsquery,
        "StartSel=<mark>, StopSel=</mark>, MaxFragments=2",
    ).label("snippet")
    stmt = (
        select(Task, rank, snippet)
        .where(Task.deleted_at.is_(None), Task.search_vector.op("@@")(tsquery))
        .order_by(rank.desc(), Task.created_at.desc())
        .limit(limit)
    )
    if owner_id is not None:
        stmt = stmt.where(Task.owner_id == owner_id)
    return stmt


def build_fuzzy(
    q: str, *, owner_id: UUID | None = None, limit: int = 20
) -> Select[Any]:
    rank = func.similarity(Task.title, q).label("rank")
    stmt = (
        select(Task, rank, Task.title.label("snippet"))
        .where(Task.deleted_at.is_(None), func.similarity(Task.title, q) > 0.2)
        .order_by(rank.desc(), Task.created_at.desc())
        .limit(limit)
    )
    if owner_id is not None:
        stmt = stmt.where(Task.owner_id == owner_id)
    return stmt
