from datetime import UTC, datetime
from uuid import UUID

from starlette.concurrency import run_in_threadpool
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import verify_password
from app.models.security import MfaChallenge, MfaRecoveryCode
from app.models.user import User


async def consume_totp_step(
    db: AsyncSession, user_id: UUID, step: int
) -> bool:
    consumed_id = await db.scalar(
        update(User)
        .where(
            User.id == user_id,
            or_(
                User.totp_last_used_step.is_(None),
                User.totp_last_used_step < step,
            ),
        )
        .values(totp_last_used_step=step)
        .returning(User.id)
    )
    return consumed_id is not None


async def consume_recovery_code(
    db: AsyncSession, user_id: UUID, raw_code: str
) -> bool:
    rows = (
        await db.scalars(
            select(MfaRecoveryCode).where(
                MfaRecoveryCode.user_id == user_id,
                MfaRecoveryCode.used_at.is_(None),
            )
        )
    ).all()
    for row in rows:
        if await run_in_threadpool(verify_password, raw_code, row.code_hash):
            consumed_id = await db.scalar(
                update(MfaRecoveryCode)
                .where(
                    MfaRecoveryCode.id == row.id,
                    MfaRecoveryCode.user_id == user_id,
                    MfaRecoveryCode.used_at.is_(None),
                )
                .values(used_at=func.now())
                .returning(MfaRecoveryCode.id)
            )
            return consumed_id is not None
    return False


async def consume_mfa_challenge(
    db: AsyncSession, user_id: UUID, token_jti: str
) -> bool:
    now = datetime.now(UTC)
    consumed_id = await db.scalar(
        update(MfaChallenge)
        .where(
            MfaChallenge.token_jti == token_jti,
            MfaChallenge.user_id == user_id,
            MfaChallenge.consumed_at.is_(None),
            MfaChallenge.expires_at > now,
        )
        .values(consumed_at=now)
        .returning(MfaChallenge.id)
    )
    return consumed_id is not None
