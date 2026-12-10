import asyncio
from datetime import UTC, datetime
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.exceptions import BadRequestError
from app.models import WebhookDelivery
from app.services.webhook_delivery import (
    SIGNATURE_HEADER,
    assert_safe_url,
    canonical_json,
    create_deliveries,
    deliver_one,
    signature_header,
    verify_signature,
)


def test_signature_round_trip_and_tolerance() -> None:
    body = canonical_json({"id": "evt_1", "type": "task.created"})
    header = signature_header("secret", body, timestamp=1000)
    assert verify_signature("secret", header, body, 300, now=1100)
    assert not verify_signature("secret", header, body, 300, now=2000)
    assert not verify_signature("other", header, body, 300, now=1000)
    assert not verify_signature("secret", header, body + b"x", 300, now=1000)


def test_ssrf_guard() -> None:
    for url in [
        "http://example.com/hook",
        "https://localhost/hook",
        "https://127.0.0.1/hook",
        "https://169.254.169.254/latest/meta-data",
    ]:
        with pytest.raises(BadRequestError):
            assert_safe_url(url)


def test_inbound_webhook_is_signed_and_idempotent(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = cast(FastAPI, client.app).state.settings.inbound_webhook_secret.get_secret_value()
    body = b'{"id":"evt_1","type":"payment.succeeded"}'
    header = signature_header(secret, body)

    first = client.post(
        "/api/v1/webhooks/inbound/stripe",
        content=body,
        headers={SIGNATURE_HEADER: header, "Content-Type": "application/json"},
    )
    assert first.status_code == 200, first.text
    assert first.json() == {"received": True, "duplicate": False}

    duplicate = client.post(
        "/api/v1/webhooks/inbound/stripe",
        content=body,
        headers={SIGNATURE_HEADER: header, "Content-Type": "application/json"},
    )
    assert duplicate.json() == {"received": True, "duplicate": True}

    tampered = client.post(
        "/api/v1/webhooks/inbound/stripe",
        content=body + b" ",
        headers={SIGNATURE_HEADER: header, "Content-Type": "application/json"},
    )
    assert tampered.status_code == 400


def _create_endpoint(client: TestClient, url: str = "https://93.184.216.34/hook") -> dict:
    response = client.post("/api/v1/webhooks/endpoints", json={"url": url})
    assert response.status_code == 201, response.text
    return response.json()


def _create_delivery(client: TestClient, endpoint_id: str) -> str:
    async def run() -> str:
        async with cast(FastAPI, client.app).state.session_factory() as db:
            deliveries = await create_deliveries(
                db, "task.created", {"task_id": "123", "title": "Deploy"}
            )
            await db.commit()
            return str(deliveries[0].id)

    return asyncio.run(run())


def _deliver(
    client: TestClient,
    delivery_id: str,
    transport: httpx.MockTransport,
    settings=None,
) -> WebhookDelivery:
    async def run() -> WebhookDelivery:
        async with cast(FastAPI, client.app).state.session_factory() as db:
            delivery = await db.get(WebhookDelivery, delivery_id)
            assert delivery is not None
            async with httpx.AsyncClient(transport=transport) as http:
                await deliver_one(
                    db, delivery, http, settings or cast(FastAPI, client.app).state.settings
                )
            await db.commit()
            await db.refresh(delivery)
            return delivery

    return asyncio.run(run())


def test_delivery_signs_payload_and_succeeds(client: TestClient) -> None:
    endpoint = _create_endpoint(client)
    delivery_id = _create_delivery(client, endpoint["id"])
    seen: dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content
        header = request.headers[SIGNATURE_HEADER]
        assert verify_signature(endpoint["secret"], header, request.content, 300)
        return httpx.Response(200)

    delivery = _deliver(client, delivery_id, httpx.MockTransport(handler))
    assert delivery.status == "delivered"
    assert delivery.attempts == 1
    assert delivery.response_status == 200
    assert b"Deploy" in seen["body"]


def test_delivery_retries_then_dies(client: TestClient) -> None:
    endpoint = _create_endpoint(client)
    delivery_id = _create_delivery(client, endpoint["id"])
    transport = httpx.MockTransport(lambda request: httpx.Response(500))

    first = _deliver(client, delivery_id, transport)
    assert first.status == "pending"
    assert first.attempts == 1
    assert first.next_attempt_at > datetime.now(UTC)

    dead_settings = cast(FastAPI, client.app).state.settings.model_copy(
        update={"webhook_max_attempts": 1}
    )
    second = _deliver(client, delivery_id, transport, dead_settings)
    assert second.status == "dead"
    assert second.dead_at is not None


def test_delivery_handles_connection_error(client: TestClient) -> None:
    endpoint = _create_endpoint(client)
    delivery_id = _create_delivery(client, endpoint["id"])

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    delivery = _deliver(client, delivery_id, httpx.MockTransport(fail))
    assert delivery.status == "pending"
    assert delivery.attempts == 1
    assert "boom" in (delivery.last_error or "")


def test_replay_resets_dead_delivery(client: TestClient) -> None:
    endpoint = _create_endpoint(client)
    delivery_id = _create_delivery(client, endpoint["id"])
    transport = httpx.MockTransport(lambda request: httpx.Response(500))
    dead_settings = cast(FastAPI, client.app).state.settings.model_copy(
        update={"webhook_max_attempts": 1}
    )
    assert _deliver(client, delivery_id, transport, dead_settings).status == "dead"

    replayed = client.post(
        f"/api/v1/webhooks/endpoints/{endpoint['id']}/deliveries/{delivery_id}/replay"
    )
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["status"] == "pending"
    assert replayed.json()["attempts"] == 0
