import asyncio
import time

import httpx
from fastapi.testclient import TestClient

from app.api.deps import get_app_settings, get_http_client
from app.core.config import Settings
from app.main import app
from app.services.integrations import fetch_statuses


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_integration_fan_out_runs_concurrently() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.15)
        return httpx.Response(200, json={"ok": True})

    async def scenario() -> tuple[float, list]:
        async with _mock_client(handler) as mock:
            started = time.perf_counter()
            statuses = await fetch_statuses(
                mock, Settings().integration_targets, timeout=2.0, max_concurrency=5
            )
            return time.perf_counter() - started, statuses

    elapsed, statuses = asyncio.run(scenario())
    assert [item.name for item in statuses] == ["payments", "inventory", "shipping"]
    assert all(item.ok for item in statuses)
    assert elapsed < 0.35, f"expected a concurrent fan-out, took {elapsed:.3f}s"


def test_integration_timeout_becomes_a_partial_failure(client: TestClient) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/payments"):
            await asyncio.sleep(0.2)
        return httpx.Response(200, json={"ok": True})

    fast_settings = app.state.settings.model_copy(
        update={"integration_timeout_seconds": 0.05}
    )
    mock = _mock_client(handler)
    app.dependency_overrides[get_http_client] = lambda: mock
    app.dependency_overrides[get_app_settings] = lambda: fast_settings
    try:
        response = client.get("/api/v1/integrations/status")
    finally:
        app.dependency_overrides.pop(get_http_client, None)
        app.dependency_overrides.pop(get_app_settings, None)

    assert response.status_code == 200, response.text
    by_name = {item["name"]: item for item in response.json()}
    assert by_name["payments"]["ok"] is False
    assert by_name["payments"]["error"] == "timeout"
    assert by_name["inventory"]["ok"] is True
