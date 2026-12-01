from fastapi import APIRouter, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.api.deps import DbSession, PaginationDep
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
    summary="Register a user",
    description="Creates a user. Chapter 08 adds authentication and email verification.",
)
def create_user(payload: UserCreate, db: DbSession) -> User:
    user = User(
        email=str(payload.email),
        hashed_password=hash_password(payload.password),
        display_name=payload.display_name,
        full_name=payload.full_name,
        is_active=True,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ConflictError("A user with this email already exists") from None
    db.refresh(user)
    return user


@router.get("", response_model=Page[UserRead], summary="List users")
def list_users(pagination: PaginationDep, db: DbSession) -> Page[UserRead]:
    total = db.scalar(select(func.count()).select_from(User)) or 0
    users = db.scalars(
        select(User)
        .order_by(User.created_at.desc())
        .limit(pagination.limit)
        .offset(pagination.offset)
    ).all()
    return Page[UserRead](
        items=[UserRead.model_validate(user) for user in users],
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )
