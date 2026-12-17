from fastapi import APIRouter
from sqlalchemy import text

from app.api.deps import DbSession, SettingsDep

router = APIRouter(tags=["health"])


@router.get(
    "/health", summary="Health check", description="Checks the API and database."
)
async def health(db: DbSession, settings: SettingsDep) -> dict[str, str]:
    await db.execute(text("SELECT 1"))
    return {"status": "ok", "environment": settings.environment, "version": "1.3.0"}
