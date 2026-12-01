from fastapi import APIRouter
from sqlalchemy import text

from app.api.deps import DbSession, SettingsDep

router = APIRouter(tags=["health"])


@router.get("/health", summary="Health check", description="Checks the API and database.")
def health(db: DbSession, settings: SettingsDep) -> dict[str, str]:
    db.execute(text("SELECT 1"))
    return {"status": "ok", "environment": settings.environment, "version": "1.1.0"}
