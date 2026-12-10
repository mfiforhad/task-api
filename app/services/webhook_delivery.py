import hashlib
import hmac
import ipaddress
import json
import secrets
import socket
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.exceptions import BadRequestError
from app.models import WebhookDelivery, WebhookEndpoint

SIGNATURE_HEADER = "X-Webhook-Signature"
MAX_BACKOFF_SECONDS = 3600


def canonical_json(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def sign(secret: str, timestamp: int, body: bytes) -> str:
    message = f"{timestamp}.".encode() + body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def signature_header(secret: str, body: bytes, timestamp: int | None = None) -> str:
    ts = timestamp if timestamp is not None else int(time.time())
    return f"t={ts},v1={sign(secret, ts, body)}"


def verify_signature(
    secret: str,
    header: str | None,
    body: bytes,
    tolerance_seconds: int,
    now: int | None = None,
) -> bool:
    if not header:
        return False
    parts: dict[str, list[str]] = {}
    for item in header.split(","):
        key, _, value = item.strip().partition("=")
        if key and value:
            parts.setdefault(key, []).append(value)
    try:
        timestamp = int(parts["t"][0])
    except (KeyError, IndexError, ValueError):
        return False
    current = now if now is not None else int(time.time())
    if abs(current - timestamp) > tolerance_seconds:
        return False
    expected = sign(secret, timestamp, body)
    return any(hmac.compare_digest(expected, candidate) for candidate in parts.get("v1", []))


def is_public_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def assert_safe_url(url: str, *, resolve: bool = False) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise BadRequestError("Webhook URLs must use https")
    if not parts.hostname or parts.username or parts.password:
        raise BadRequestError("Webhook URL must not contain credentials")
    host = parts.hostname.lower()
    if host in {"localhost", "metadata.google.internal"} or host.endswith(".local"):
        raise BadRequestError("Webhook URL must point to a public host")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not is_public_ip(host):
            raise BadRequestError("Webhook URL must point to a public host")
    if resolve:
        try:
            infos = socket.getaddrinfo(host, parts.port or 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise BadRequestError("Webhook host could not be resolved") from exc
        if any(not is_public_ip(str(info[4][0])) for info in infos):
            raise BadRequestError("Webhook URL resolves to a private address")


def new_secret() -> str:
    return secrets.token_urlsafe(32)


async def create_deliveries(
    db: AsyncSession,
    event_type: str,
    payload: dict[str, Any],
    *,
    owner_id: uuid.UUID | None = None,
) -> list[WebhookDelivery]:
    query = select(WebhookEndpoint).where(WebhookEndpoint.active.is_(True))
    if owner_id is not None:
        query = query.where(WebhookEndpoint.owner_id == owner_id)
    endpoints = (await db.scalars(query)).all()
    event_id = uuid.uuid4()
    deliveries: list[WebhookDelivery] = []
    for endpoint in endpoints:
        delivery = WebhookDelivery(
            endpoint_id=endpoint.id,
            event_id=event_id,
            event_type=event_type,
            payload=payload,
            status="pending",
            attempts=0,
            next_attempt_at=datetime.now(UTC),
        )
        deliveries.append(delivery)
    if deliveries:
        db.add_all(deliveries)
        await db.flush()
    return deliveries


async def deliver_one(
    db: AsyncSession,
    delivery: WebhookDelivery,
    client: httpx.AsyncClient,
    settings: Settings,
) -> None:
    endpoint = await db.get(WebhookEndpoint, delivery.endpoint_id)
    if endpoint is None or not endpoint.active:
        delivery.status = "dead"
        delivery.last_error = "Endpoint is inactive"
        delivery.dead_at = datetime.now(UTC)
        return

    body = canonical_json(
        {
            "id": str(delivery.event_id),
            "type": delivery.event_type,
            "data": delivery.payload,
        }
    )
    timestamp = int(time.time())
    delivery.attempts += 1
    try:
        assert_safe_url(endpoint.url, resolve=True)
        response = await client.post(
            endpoint.url,
            content=body,
            headers={
                "Content-Type": "application/json",
                SIGNATURE_HEADER: signature_header(endpoint.secret, body, timestamp),
                "X-Webhook-Event": delivery.event_type,
                "X-Webhook-Delivery": str(delivery.id),
            },
            timeout=settings.webhook_timeout_seconds,
        )
    except Exception as exc:  # noqa: BLE001 - delivery failures are retried
        _schedule_retry(delivery, settings, str(exc))
        return

    delivery.response_status = response.status_code
    if 200 <= response.status_code < 300:
        delivery.status = "delivered"
        delivery.delivered_at = datetime.now(UTC)
        delivery.last_error = None
        return
    _schedule_retry(delivery, settings, f"HTTP {response.status_code}")


def _schedule_retry(
    delivery: WebhookDelivery, settings: Settings, error: str
) -> None:
    delivery.last_error = error[:1000]
    if delivery.attempts >= settings.webhook_max_attempts:
        delivery.status = "dead"
        delivery.dead_at = datetime.now(UTC)
        return
    delay = min(
        MAX_BACKOFF_SECONDS,
        settings.webhook_backoff_seconds * (2 ** (delivery.attempts - 1)),
    )
    delivery.status = "pending"
    delivery.next_attempt_at = datetime.now(UTC) + timedelta(seconds=delay)


async def deliver_due(
    db: AsyncSession,
    client: httpx.AsyncClient,
    settings: Settings,
    *,
    limit: int = 20,
) -> int:
    due = (
        await db.scalars(
            select(WebhookDelivery)
            .where(
                WebhookDelivery.status == "pending",
                WebhookDelivery.next_attempt_at <= datetime.now(UTC),
            )
            .order_by(WebhookDelivery.next_attempt_at.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    ).all()
    for delivery in due:
        await deliver_one(db, delivery, client, settings)
    if due:
        await db.commit()
    return len(due)


async def drain_webhooks(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> int:
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient()
    processed = 0
    try:
        while True:
            async with session_factory() as db:
                count = await deliver_due(db, client, settings)
            processed += count
            if count == 0:
                return processed
    finally:
        if owns_client:
            await client.aclose()
