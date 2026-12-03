import asyncio
import time

import httpx

from app.core.config import IntegrationTarget
from app.schemas.integration import ServiceStatus


async def _fetch_one(
    client: httpx.AsyncClient,
    target: IntegrationTarget,
    timeout: float,
) -> ServiceStatus:
    started = time.perf_counter()
    try:
        response = await asyncio.wait_for(client.get(target.url), timeout=timeout)
    except TimeoutError:
        return ServiceStatus(
            name=target.name,
            ok=False,
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            error="timeout",
        )
    except httpx.HTTPError as exc:
        return ServiceStatus(
            name=target.name,
            ok=False,
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            error=str(exc),
        )
    return ServiceStatus(
        name=target.name,
        ok=response.is_success,
        status_code=response.status_code,
        latency_ms=round((time.perf_counter() - started) * 1000, 2),
    )


async def fetch_statuses(
    client: httpx.AsyncClient,
    targets: list[IntegrationTarget],
    timeout: float,
    max_concurrency: int,
) -> list[ServiceStatus]:
    semaphore = asyncio.Semaphore(max_concurrency)

    async def guarded(target: IntegrationTarget) -> ServiceStatus:
        async with semaphore:
            return await _fetch_one(client, target, timeout)

    return list(await asyncio.gather(*(guarded(target) for target in targets)))
