from fastapi import APIRouter, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app.api.deps import AdminUser, DbSession, PaginationDep
from app.core.exceptions import ConflictError
from app.core.security import hash_password
from app.models import User
from app.schemas.common import Page
from app.schemas.user import UserCreate, UserRead

router = APIRouter(prefix="/users", tags=["users"])


@router.post(
    "",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create a pre-verified user (admin only)",
    description=(
        "Public self-service registration lives at /auth/register and requires "
        "email verification. This admin path creates a trusted, pre-verified account."
    ),
)
async def create_user(payload: UserCreate, db: DbSession, admin: AdminUser) -> User:
    user = User(
        email=str(payload.email),
        hashed_password=await run_in_threadpool(hash_password, payload.password),
        display_name=payload.display_name,
        full_name=payload.full_name,
        is_active=True,
        is_verified=True,
        role="member",
    )
    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ConflictError("A user with this email already exists") from None
    await db.refresh(user)
    return user


@router.get("", response_model=Page[UserRead], summary="List users (admin only)")
async def list_users(
    pagination: PaginationDep, db: DbSession, admin: AdminUser
) -> Page[UserRead]:
    total = await db.scalar(select(func.count()).select_from(User)) or 0
    users = (
        await db.scalars(
            select(User)
            .order_by(User.created_at.desc())
            .limit(pagination.limit)
            .offset(pagination.offset)
        )
    ).all()
    return Page[UserRead](
        items=[UserRead.model_validate(user) for user in users],
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )
