from fastapi import APIRouter

from app.api.deps import CurrentUser, HttpClient, SettingsDep
from app.schemas.integration import ServiceStatus
from app.services.integrations import fetch_statuses

router = APIRouter(prefix="/integrations", tags=["integrations"])


@router.get(
    "/status",
    response_model=list[ServiceStatus],
    summary="Fan out to external services concurrently",
)
async def integration_status(
    client: HttpClient,
    settings: SettingsDep,
    current_user: CurrentUser,
) -> list[ServiceStatus]:
    return await fetch_statuses(
        client,
        settings.integration_targets,
        settings.integration_timeout_seconds,
        settings.integration_max_concurrency,
    )
