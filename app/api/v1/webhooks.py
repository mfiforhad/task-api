import json
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import CurrentUser, DbSession, SettingsDep
from app.core.crypto import encrypt_secret
from app.core.exceptions import BadRequestError, ForbiddenError, NotFoundError
from app.core.rbac import is_admin
from app.models import InboundWebhookEvent, WebhookDelivery, WebhookEndpoint
from app.schemas.webhook import (
    InboundWebhookAck,
    WebhookDeliveryRead,
    WebhookEndpointCreate,
    WebhookEndpointCreated,
    WebhookEndpointRead,
    WebhookSecretRotated,
)
from app.services.webhook_delivery import (
    SIGNATURE_HEADER,
    assert_safe_url,
    new_secret,
    verify_signature,
)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def _owned(endpoint: WebhookEndpoint, current_user: CurrentUser) -> None:
    if endpoint.owner_id != current_user.id and not is_admin(current_user.role):
        raise ForbiddenError("You may only access your own webhook endpoints")


@router.post(
    "/endpoints",
    response_model=WebhookEndpointCreated,
    status_code=status.HTTP_201_CREATED,
    summary="Register a webhook endpoint",
)
async def create_endpoint(
    payload: WebhookEndpointCreate,
    db: DbSession,
    current_user: CurrentUser,
    settings: SettingsDep,
) -> WebhookEndpointCreated:
    assert_safe_url(payload.url)
    secret = new_secret()
    endpoint = WebhookEndpoint(
        owner_id=current_user.id,
        url=payload.url,
        secret_ciphertext=encrypt_secret(settings, secret),
        active=True,
    )
    db.add(endpoint)
    await db.commit()
    await db.refresh(endpoint)
    return WebhookEndpointCreated(
        id=endpoint.id,
        url=endpoint.url,
        active=endpoint.active,
        created_at=endpoint.created_at,
        secret=secret,
    )


@router.post(
    "/endpoints/{endpoint_id}/secret",
    response_model=WebhookSecretRotated,
    summary="Rotate a webhook signing secret",
)
async def rotate_secret(
    endpoint_id: UUID,
    db: DbSession,
    current_user: CurrentUser,
    settings: SettingsDep,
) -> WebhookSecretRotated:
    endpoint = await db.get(WebhookEndpoint, endpoint_id)
    if endpoint is None:
        raise NotFoundError("Webhook endpoint not found")
    _owned(endpoint, current_user)
    secret = new_secret()
    expires_at = datetime.now(UTC) + timedelta(
        seconds=settings.webhook_secret_rotation_grace_seconds
    )
    endpoint.previous_secret_ciphertext = endpoint.secret_ciphertext
    endpoint.previous_secret_expires_at = expires_at
    endpoint.secret_ciphertext = encrypt_secret(settings, secret)
    await db.commit()
    return WebhookSecretRotated(
        id=endpoint.id, secret=secret, previous_secret_expires_at=expires_at
    )


@router.get(
    "/endpoints",
    response_model=list[WebhookEndpointRead],
    summary="List webhook endpoints",
)
async def list_endpoints(
    db: DbSession, current_user: CurrentUser
) -> list[WebhookEndpoint]:
    query = select(WebhookEndpoint).order_by(WebhookEndpoint.created_at.desc())
    if not is_admin(current_user.role):
        query = query.where(WebhookEndpoint.owner_id == current_user.id)
    return list((await db.scalars(query)).all())


@router.get(
    "/endpoints/{endpoint_id}/deliveries",
    response_model=list[WebhookDeliveryRead],
    summary="List deliveries for an endpoint",
)
async def list_deliveries(
    endpoint_id: UUID,
    db: DbSession,
    current_user: CurrentUser,
) -> list[WebhookDelivery]:
    endpoint = await db.get(WebhookEndpoint, endpoint_id)
    if endpoint is None:
        raise NotFoundError("Webhook endpoint not found")
    _owned(endpoint, current_user)
    return list(
        (
            await db.scalars(
                select(WebhookDelivery)
                .where(WebhookDelivery.endpoint_id == endpoint_id)
                .order_by(WebhookDelivery.created_at.desc())
                .limit(100)
            )
        ).all()
    )


@router.post(
    "/endpoints/{endpoint_id}/deliveries/{delivery_id}/replay",
    response_model=WebhookDeliveryRead,
    summary="Replay a webhook delivery",
)
async def replay_delivery(
    endpoint_id: UUID,
    delivery_id: UUID,
    db: DbSession,
    current_user: CurrentUser,
) -> WebhookDelivery:
    endpoint = await db.get(WebhookEndpoint, endpoint_id)
    if endpoint is None:
        raise NotFoundError("Webhook endpoint not found")
    _owned(endpoint, current_user)
    delivery = await db.get(WebhookDelivery, delivery_id)
    if delivery is None or delivery.endpoint_id != endpoint_id:
        raise NotFoundError("Webhook delivery not found")
    delivery.status = "pending"
    delivery.attempts = 0
    delivery.next_attempt_at = datetime.now(UTC)
    delivery.dead_at = None
    delivery.delivered_at = None
    delivery.last_error = None
    delivery.response_status = None
    delivery.claim_token = None
    delivery.lease_expires_at = None
    delivery.last_attempt_at = None
    await db.commit()
    await db.refresh(delivery)
    return delivery


@router.post(
    "/inbound/{provider}",
    response_model=InboundWebhookAck,
    summary="Receive a signed inbound webhook",
)
async def inbound_webhook(
    provider: str,
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    signature: Annotated[str | None, Header(alias=SIGNATURE_HEADER)] = None,
) -> InboundWebhookAck:
    body = await request.body()
    secret = settings.inbound_webhook_secret.get_secret_value()
    if not verify_signature(
        secret, signature, body, settings.webhook_signature_tolerance_seconds
    ):
        raise BadRequestError("Invalid webhook signature")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise BadRequestError("Invalid JSON payload") from exc
    if not isinstance(payload, dict) or not payload.get("id"):
        raise BadRequestError("Webhook payload requires an id")

    event = InboundWebhookEvent(
        provider=provider[:50], event_id=str(payload["id"])[:200], payload=payload
    )
    db.add(event)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return InboundWebhookAck(received=True, duplicate=True)
    return InboundWebhookAck(received=True)
