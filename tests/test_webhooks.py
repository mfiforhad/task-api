import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.crypto import decrypt_secret
from app.core.exceptions import BadRequestError
from app.models import WebhookDelivery, WebhookEndpoint
from app.services.webhook_delivery import (
    SIGNATURE_HEADER,
    DeliveryClaim,
    _record_result,
    assert_safe_url,
    canonical_json,
    claim_due_deliveries,
    create_deliveries,
    deliver_claim,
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
    secret = cast(
        FastAPI, client.app
    ).state.settings.inbound_webhook_secret.get_secret_value()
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


def _create_endpoint(
    client: TestClient, url: str = "https://93.184.216.34/hook"
) -> dict:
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


async def _claim(
    client: TestClient,
    delivery_id: str,
    settings,
) -> DeliveryClaim | None:
    async with cast(FastAPI, client.app).state.session_factory() as db:
        claims = await claim_due_deliveries(db, "test-worker", settings)
    for claim in claims:
        if str(claim.delivery_id) == delivery_id:
            return claim
    return None


async def _make_due(client: TestClient, delivery_id: str) -> None:
    async with cast(FastAPI, client.app).state.session_factory() as db:
        delivery = await db.get(WebhookDelivery, uuid.UUID(delivery_id))
        assert delivery is not None
        delivery.next_attempt_at = datetime.now(UTC)
        await db.commit()


async def _fetch(client: TestClient, delivery_id: str) -> WebhookDelivery:
    async with cast(FastAPI, client.app).state.session_factory() as db:
        delivery = await db.get(WebhookDelivery, uuid.UUID(delivery_id))
        assert delivery is not None
        await db.refresh(delivery)
        return delivery


def _deliver(
    client: TestClient,
    delivery_id: str,
    transport: httpx.MockTransport,
    settings=None,
) -> WebhookDelivery:
    settings = settings or cast(FastAPI, client.app).state.settings

    async def run() -> WebhookDelivery:
        claim = await _claim(client, delivery_id, settings)
        assert claim is not None, "delivery was not due"
        async with httpx.AsyncClient(transport=transport) as http:
            await deliver_claim(
                cast(FastAPI, client.app).state.session_factory,
                claim,
                http,
                settings,
            )
        return await _fetch(client, delivery_id)

    return asyncio.run(run())


def test_secret_is_encrypted_at_rest(client: TestClient) -> None:
    endpoint = _create_endpoint(client)

    async def read() -> tuple[str, str | None]:
        async with cast(FastAPI, client.app).state.session_factory() as db:
            row = await db.get(WebhookEndpoint, uuid.UUID(endpoint["id"]))
            assert row is not None
            return row.secret_ciphertext, row.previous_secret_ciphertext

    ciphertext, previous = asyncio.run(read())
    assert ciphertext != endpoint["secret"]
    assert previous is None
    assert (
        decrypt_secret(cast(FastAPI, client.app).state.settings, ciphertext)
        == endpoint["secret"]
    )


def test_rotation_returns_new_secret_once(client: TestClient) -> None:
    endpoint = _create_endpoint(client)
    rotated = client.post(f"/api/v1/webhooks/endpoints/{endpoint['id']}/secret")
    assert rotated.status_code == 200, rotated.text
    new_secret = rotated.json()["secret"]
    assert new_secret != endpoint["secret"]

    listing = client.get("/api/v1/webhooks/endpoints")
    assert "secret" not in listing.json()[0]

    delivery_id = _create_delivery(client, endpoint["id"])

    def handler(request: httpx.Request) -> httpx.Response:
        header = request.headers[SIGNATURE_HEADER]
        assert verify_signature(new_secret, header, request.content, 300)
        assert verify_signature(endpoint["secret"], header, request.content, 300)
        return httpx.Response(200)

    delivery = _deliver(client, delivery_id, httpx.MockTransport(handler))
    assert delivery.status == "delivered"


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
    assert delivery.claim_token is None
    assert delivery.lease_expires_at is None
    assert b"Deploy" in seen["body"]


def test_delivery_retries_then_dies(client: TestClient) -> None:
    endpoint = _create_endpoint(client)
    delivery_id = _create_delivery(client, endpoint["id"])
    transport = httpx.MockTransport(lambda request: httpx.Response(500))

    first = _deliver(client, delivery_id, transport)
    assert first.status == "pending"
    assert first.attempts == 1
    assert first.next_attempt_at > datetime.now(UTC)

    asyncio.run(_make_due(client, delivery_id))
    dead_settings = cast(FastAPI, client.app).state.settings.model_copy(
        update={"webhook_max_attempts": 1}
    )
    second = _deliver(client, delivery_id, transport, dead_settings)
    assert second.status == "dead"
    assert second.dead_at is not None


def test_delivery_does_not_retry_permanent_4xx(client: TestClient) -> None:
    endpoint = _create_endpoint(client)
    delivery_id = _create_delivery(client, endpoint["id"])
    transport = httpx.MockTransport(lambda request: httpx.Response(404))
    delivery = _deliver(client, delivery_id, transport)
    assert delivery.status == "dead"
    assert delivery.dead_at is not None
    assert delivery.response_status == 404


def test_delivery_handles_connection_error(client: TestClient) -> None:
    endpoint = _create_endpoint(client)
    delivery_id = _create_delivery(client, endpoint["id"])

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    delivery = _deliver(client, delivery_id, httpx.MockTransport(fail))
    assert delivery.status == "pending"
    assert delivery.attempts == 1
    assert "boom" in (delivery.last_error or "")


def test_lease_expiry_allows_reclaim_and_rejects_stale_result(
    client: TestClient,
) -> None:
    endpoint = _create_endpoint(client)
    delivery_id = _create_delivery(client, endpoint["id"])
    settings = cast(FastAPI, client.app).state.settings
    delivery_uuid = uuid.UUID(delivery_id)

    first = asyncio.run(_claim(client, delivery_id, settings))
    assert first is not None
    assert asyncio.run(_claim(client, delivery_id, settings)) is None

    async def expire() -> None:
        async with cast(FastAPI, client.app).state.session_factory() as db:
            delivery = await db.get(WebhookDelivery, delivery_uuid)
            assert delivery is not None
            delivery.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await db.commit()

    asyncio.run(expire())
    second = asyncio.run(_claim(client, delivery_id, settings))
    assert second is not None
    assert second.claim_token != first.claim_token

    async def stale() -> bool:
        return await _record_result(
            cast(FastAPI, client.app).state.session_factory,
            first,
            settings,
            success=True,
            response_status=200,
            error=None,
        )

    assert asyncio.run(stale()) is False
    current = asyncio.run(_fetch(client, delivery_id))
    assert current.status == "processing"
    assert current.claim_token == second.claim_token
    assert current.delivered_at is None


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
    body = replayed.json()
    assert body["status"] == "pending"
    assert body["attempts"] == 0
    assert body["response_status"] is None


def test_delivery_honours_retry_after(client: TestClient) -> None:
    endpoint = _create_endpoint(client)
    delivery_id = _create_delivery(client, endpoint["id"])
    transport = httpx.MockTransport(
        lambda request: httpx.Response(429, headers={"Retry-After": "120"})
    )
    before = datetime.now(UTC)
    delivery = _deliver(client, delivery_id, transport)
    assert delivery.status == "pending"
    assert delivery.next_attempt_at >= before + timedelta(seconds=100)
