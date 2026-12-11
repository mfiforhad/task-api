import hashlib
import hmac
import ipaddress
import json
import logging
import random
import secrets
import socket
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.crypto import decrypt_secret
from app.core.exceptions import BadRequestError
from app.models import WebhookDelivery, WebhookEndpoint

SIGNATURE_HEADER = "X-Webhook-Signature"
MAX_BACKOFF_SECONDS = 3600
logger = logging.getLogger("app.webhooks")


def canonical_json(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def sign(secret: str, timestamp: int, body: bytes) -> str:
    message = f"{timestamp}.".encode() + body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def signature_header(secret: str, body: bytes, timestamp: int | None = None) -> str:
    ts = timestamp if timestamp is not None else int(time.time())
    return f"t={ts},v1={sign(secret, ts, body)}"


def signature_header_for_secrets(
    secrets: list[str], body: bytes, timestamp: int | None = None
) -> str:
    ts = timestamp if timestamp is not None else int(time.time())
    signatures = [f"v1={sign(secret, ts, body)}" for secret in secrets]
    return ",".join([f"t={ts}", *signatures])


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
    return any(
        hmac.compare_digest(expected, candidate) for candidate in parts.get("v1", [])
    )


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


@dataclass(frozen=True)
class DeliveryClaim:
    delivery_id: uuid.UUID
    claim_token: uuid.UUID


async def claim_due_deliveries(
    db: AsyncSession,
    worker_id: str,
    settings: Settings,
    *,
    limit: int = 20,
) -> list[DeliveryClaim]:
    """Claim due work in a short transaction, before any network I/O."""
    now = datetime.now(UTC)
    lease_until = now + timedelta(seconds=settings.webhook_lease_seconds)
    due = or_(
        and_(
            WebhookDelivery.status == "pending",
            WebhookDelivery.next_attempt_at <= now,
        ),
        and_(
            WebhookDelivery.status == "processing",
            WebhookDelivery.lease_expires_at.is_not(None),
            WebhookDelivery.lease_expires_at < now,
        ),
    )
    deliveries = (
        await db.scalars(
            select(WebhookDelivery)
            .where(due)
            .order_by(WebhookDelivery.next_attempt_at.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    ).all()
    claims: list[DeliveryClaim] = []
    for delivery in deliveries:
        token = uuid.uuid4()
        delivery.status = "processing"
        delivery.claim_token = token
        delivery.lease_expires_at = lease_until
        delivery.last_attempt_at = now
        delivery.attempts += 1
        claims.append(DeliveryClaim(delivery.id, token))
    if deliveries:
        await db.commit()
        logger.info(
            "claimed webhook deliveries",
            extra={"worker_id": worker_id, "count": len(claims)},
        )
    return claims


def _body(delivery: WebhookDelivery) -> bytes:
    return canonical_json(
        {
            "id": str(delivery.event_id),
            "type": delivery.event_type,
            "data": delivery.payload,
        }
    )


async def deliver_claim(
    session_factory: async_sessionmaker[AsyncSession],
    claim: DeliveryClaim,
    client: httpx.AsyncClient,
    settings: Settings,
) -> bool:
    """Perform one HTTP attempt outside any database transaction."""
    async with session_factory() as db:
        delivery = await db.scalar(
            select(WebhookDelivery).where(
                WebhookDelivery.id == claim.delivery_id,
                WebhookDelivery.status == "processing",
                WebhookDelivery.claim_token == claim.claim_token,
            )
        )
        if delivery is None:
            return False
        endpoint = await db.get(WebhookEndpoint, delivery.endpoint_id)
        if endpoint is None or not endpoint.active:
            await db.rollback()
            await _record_result(
                session_factory,
                claim,
                settings,
                success=False,
                response_status=None,
                error="Endpoint is inactive",
                force_dead=True,
            )
            return True
        url = endpoint.url
        try:
            secrets = [decrypt_secret(settings, endpoint.secret_ciphertext)]
            if (
                endpoint.previous_secret_ciphertext
                and endpoint.previous_secret_expires_at
                and endpoint.previous_secret_expires_at > datetime.now(UTC)
            ):
                secrets.append(
                    decrypt_secret(settings, endpoint.previous_secret_ciphertext)
                )
        except RuntimeError as exc:
            await db.rollback()
            await _record_result(
                session_factory,
                claim,
                settings,
                success=False,
                response_status=None,
                error=str(exc),
                force_dead=True,
            )
            return True
        body = _body(delivery)
        event_type = delivery.event_type
        delivery_id = delivery.id
        await db.rollback()

    timestamp = int(time.time())
    try:
        assert_safe_url(url, resolve=True)
        response = await client.post(
            url,
            content=body,
            headers={
                "Content-Type": "application/json",
                SIGNATURE_HEADER: signature_header_for_secrets(
                    secrets, body, timestamp
                ),
                "X-Webhook-Event": event_type,
                "X-Webhook-Delivery": str(delivery_id),
            },
            timeout=httpx.Timeout(
                settings.webhook_timeout_seconds,
                connect=settings.webhook_connect_timeout_seconds,
            ),
            follow_redirects=False,
        )
    except Exception as exc:  # noqa: BLE001 - delivery failures are retried
        await _record_result(
            session_factory,
            claim,
            settings,
            success=False,
            response_status=None,
            error=str(exc),
        )
        return True

    success = 200 <= response.status_code < 300
    retry_after = _parse_retry_after(response.headers.get("Retry-After"))
    permanent = (
        not success
        and 400 <= response.status_code < 500
        and response.status_code not in {408, 429}
    )
    await _record_result(
        session_factory,
        claim,
        settings,
        success=success,
        response_status=response.status_code,
        error=None if success else f"HTTP {response.status_code}",
        force_dead=permanent,
        retry_after=retry_after,
    )
    return True


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=UTC)
    return max(0.0, (target - datetime.now(UTC)).total_seconds())


def _retry_delay(settings: Settings, attempts: int) -> float:
    base = min(
        MAX_BACKOFF_SECONDS,
        settings.webhook_backoff_seconds * (2 ** max(0, attempts - 1)),
    )
    jittered = base * random.uniform(0.8, 1.2)
    return min(MAX_BACKOFF_SECONDS, max(0.1, jittered))


def _schedule_retry(
    delivery: WebhookDelivery,
    settings: Settings,
    error: str,
    retry_after: float | None = None,
) -> None:
    delivery.last_error = error[:1000]
    if delivery.attempts >= settings.webhook_max_attempts:
        delivery.status = "dead"
        delivery.dead_at = datetime.now(UTC)
        return
    delivery.status = "pending"
    delay = (
        min(MAX_BACKOFF_SECONDS, max(0.1, retry_after))
        if retry_after is not None
        else _retry_delay(settings, delivery.attempts)
    )
    delivery.next_attempt_at = datetime.now(UTC) + timedelta(
        seconds=delay
    )


async def _record_result(
    session_factory: async_sessionmaker[AsyncSession],
    claim: DeliveryClaim,
    settings: Settings,
    *,
    success: bool,
    response_status: int | None,
    error: str | None,
    force_dead: bool = False,
    retry_after: float | None = None,
) -> bool:
    async with session_factory() as db:
        delivery = await db.scalar(
            select(WebhookDelivery).where(
                WebhookDelivery.id == claim.delivery_id,
                WebhookDelivery.status == "processing",
                WebhookDelivery.claim_token == claim.claim_token,
            )
        )
        if delivery is None:
            logger.warning(
                "discarded stale webhook result",
                extra={"delivery_id": str(claim.delivery_id)},
            )
            return False
        delivery.claim_token = None
        delivery.lease_expires_at = None
        delivery.response_status = response_status
        if success:
            delivery.status = "delivered"
            delivery.delivered_at = datetime.now(UTC)
            delivery.last_error = None
        elif force_dead:
            delivery.status = "dead"
            delivery.dead_at = datetime.now(UTC)
            delivery.last_error = (error or "delivery failed")[:1000]
        else:
            _schedule_retry(
                delivery, settings, error or "delivery failed", retry_after
            )
        await db.commit()
        return True


async def deliver_due(
    session_factory: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    settings: Settings,
    *,
    worker_id: str = "worker",
    limit: int = 20,
) -> int:
    processed = 0
    while True:
        async with session_factory() as db:
            claims = await claim_due_deliveries(db, worker_id, settings, limit=limit)
        if not claims:
            return processed
        for claim in claims:
            await deliver_claim(session_factory, claim, client, settings)
        processed += len(claims)
        if len(claims) < limit:
            return processed


async def drain_webhooks(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    worker_id: str = "worker",
    client: httpx.AsyncClient | None = None,
) -> int:
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient()
    processed = 0
    try:
        while True:
            count = await deliver_due(
                session_factory, client, settings, worker_id=worker_id
            )
            processed += count
            if count == 0:
                return processed
    finally:
        if owns_client:
            await client.aclose()
