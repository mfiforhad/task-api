import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import (
    APIRouter,
    Header,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from redis.exceptions import RedisError
from starlette.websockets import WebSocketState

from app.api.deps import CurrentUser, DbSession, authenticate_access_token
from app.core.config import Settings
from app.core.exceptions import (
    BadRequestError,
    ForbiddenError,
    NotFoundError,
    UnauthorizedError,
)
from app.schemas.chat import (
    ChatHistoryPage,
    ChatMembershipRead,
    ChatMessageCreate,
    ChatMessageRead,
    ChatRoomCreate,
    ChatRoomRead,
    PresenceRead,
    PresenceUser,
)
from app.services.chat import (
    create_room,
    insert_message,
    join_room,
    leave_room,
    list_messages,
    list_rooms,
    message_event,
    presence_users,
    publish_message,
    require_room_member,
)
from app.services.realtime import Realtime

logger = logging.getLogger("app.chat")

router = APIRouter(prefix="/chat", tags=["chat"])


def _sse_event(event: str, data: dict, event_id: int | None = None) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(data)}")
    return "\n".join(lines) + "\n\n"


async def _publish_presence(realtime: Realtime, room_id: UUID) -> None:
    await realtime.publish_presence(room_id)


async def _reject_websocket(websocket: WebSocket, code: int, reason: str) -> None:
    # Close codes only reach a browser after the handshake is accepted.
    await websocket.accept()
    await websocket.close(code=code, reason=reason)


@router.post(
    "/rooms",
    response_model=ChatRoomRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create a chat room",
)
async def create_chat_room(
    payload: ChatRoomCreate, db: DbSession, current_user: CurrentUser
) -> ChatRoomRead:
    room = await create_room(db, payload.name, current_user.id)
    return ChatRoomRead.model_validate(room)


@router.get(
    "/rooms", response_model=list[ChatRoomRead], summary="List joined chat rooms"
)
async def list_chat_rooms(
    db: DbSession, current_user: CurrentUser
) -> list[ChatRoomRead]:
    rooms = await list_rooms(db, current_user.id)
    return [ChatRoomRead.model_validate(room) for room in rooms]


@router.post(
    "/rooms/{room_id}/join",
    response_model=ChatMembershipRead,
    summary="Join a chat room",
)
async def join_chat_room(
    room_id: UUID, db: DbSession, current_user: CurrentUser
) -> ChatMembershipRead:
    joined = await join_room(db, room_id, current_user.id)
    return ChatMembershipRead(room_id=room_id, joined=joined)


@router.post(
    "/rooms/{room_id}/leave",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Leave a chat room",
)
async def leave_chat_room(
    room_id: UUID, db: DbSession, current_user: CurrentUser
) -> Response:
    await leave_room(db, room_id, current_user.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/rooms/{room_id}/messages",
    response_model=ChatHistoryPage,
    summary="Read chat history after a sequence number",
)
async def chat_history(
    room_id: UUID,
    db: DbSession,
    current_user: CurrentUser,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> ChatHistoryPage:
    await require_room_member(db, room_id, current_user.id)
    messages = await list_messages(db, room_id, after_seq=after_seq, limit=limit)
    next_after_seq = messages[-1].seq if messages else after_seq
    return ChatHistoryPage(
        items=[ChatMessageRead.model_validate(message) for message in messages],
        next_after_seq=next_after_seq,
    )


@router.post(
    "/rooms/{room_id}/messages",
    response_model=ChatMessageRead,
    status_code=status.HTTP_201_CREATED,
    summary="Post a chat message over HTTP",
)
async def post_chat_message(
    room_id: UUID,
    payload: ChatMessageCreate,
    request: Request,
    response: Response,
    db: DbSession,
    current_user: CurrentUser,
) -> ChatMessageRead:
    await require_room_member(db, room_id, current_user.id)
    message, created = await insert_message(
        db, room_id=room_id, sender_id=current_user.id, payload=payload
    )
    if created:
        delivered = await publish_message(request.app.state.realtime, message)
        if not delivered:
            response.headers["X-Realtime-Delivery"] = "unavailable"
    else:
        response.status_code = status.HTTP_200_OK
    return ChatMessageRead.model_validate(message)


@router.get(
    "/rooms/{room_id}/presence",
    response_model=PresenceRead,
    summary="List users currently connected to a room",
)
async def room_presence(
    room_id: UUID, request: Request, db: DbSession, current_user: CurrentUser
) -> PresenceRead:
    await require_room_member(db, room_id, current_user.id)
    user_ids = await request.app.state.realtime.presence_user_ids(room_id)
    users = await presence_users(db, room_id, user_ids)
    return PresenceRead(
        room_id=room_id,
        users=[
            PresenceUser(id=user.id, display_name=user.display_name) for user in users
        ],
    )


@router.websocket("/rooms/{room_id}/ws")
async def chat_websocket(
    websocket: WebSocket,
    room_id: UUID,
    token: Annotated[str | None, Query()] = None,
) -> None:
    settings = websocket.app.state.settings
    factory = websocket.app.state.session_factory

    async with factory() as db:
        try:
            user = await authenticate_access_token(token, db, settings)
            await require_room_member(db, room_id, user.id)
        except UnauthorizedError as exc:
            await _reject_websocket(websocket, 4401, exc.detail)
            return
        except ForbiddenError as exc:
            await _reject_websocket(websocket, 4403, exc.detail)
            return
        except NotFoundError as exc:
            await _reject_websocket(websocket, 4404, exc.detail)
            return
        user_id = user.id

    realtime: Realtime = websocket.app.state.realtime
    connection_id = realtime.new_connection_id()

    await websocket.accept()
    try:
        pubsub = await realtime.subscribe(room_id)
    except RedisError:
        logger.warning(
            "websocket subscribe failed", extra={"room_id": str(room_id)}, exc_info=True
        )
        await websocket.close(code=1011, reason="Real-time fan-out is unavailable")
        return

    sender_task: asyncio.Task[None] | None = None
    heartbeat_task: asyncio.Task[None] | None = None

    async def sender() -> None:
        try:
            while True:
                raw = await pubsub.get_message(
                    ignore_subscribe_messages=True,
                    timeout=settings.chat_sse_keepalive_seconds,
                )
                if raw is None:
                    if websocket.client_state is WebSocketState.CONNECTED:
                        await websocket.send_json({"type": "heartbeat"})
                    continue
                if websocket.client_state is WebSocketState.CONNECTED:
                    await websocket.send_text(raw["data"])
        except (asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
            return

    async def heartbeat() -> None:
        try:
            while True:
                await asyncio.sleep(settings.chat_presence_heartbeat_seconds)
                await realtime.touch_presence(room_id, user_id, connection_id)
        except asyncio.CancelledError:
            return

    try:
        await realtime.touch_presence(room_id, user_id, connection_id)
        await websocket.send_json(
            {
                "type": "ready",
                "room_id": str(room_id),
                "connection_id": connection_id,
            }
        )
        await _publish_presence(realtime, room_id)
        sender_task = asyncio.create_task(sender())
        heartbeat_task = asyncio.create_task(heartbeat())
        while True:
            try:
                data = await websocket.receive_json()
            except json.JSONDecodeError:
                await websocket.send_json(
                    {
                        "type": "error",
                        "code": "invalid_json",
                        "detail": "Send a JSON object.",
                    }
                )
                continue

            message_type = data.get("type") if isinstance(data, dict) else None
            if message_type == "ping":
                await realtime.touch_presence(room_id, user_id, connection_id)
                await websocket.send_json({"type": "pong"})
                continue
            if message_type != "message":
                await websocket.send_json(
                    {
                        "type": "error",
                        "code": "unsupported_type",
                        "detail": "Use type=message or type=ping.",
                    }
                )
                continue

            try:
                payload = ChatMessageCreate.model_validate(data)
            except ValidationError as exc:
                await websocket.send_json(
                    {
                        "type": "error",
                        "code": "invalid_message",
                        "detail": "content and client_message_id are required.",
                        "errors": exc.errors(include_url=False),
                    }
                )
                continue

            async with factory() as db:
                try:
                    await require_room_member(db, room_id, user_id)
                except ForbiddenError as exc:
                    await websocket.send_json(
                        {"type": "error", "code": "forbidden", "detail": exc.detail}
                    )
                    await websocket.close(code=4403, reason=exc.detail)
                    return
                except NotFoundError as exc:
                    await websocket.send_json(
                        {"type": "error", "code": "not_found", "detail": exc.detail}
                    )
                    await websocket.close(code=4404, reason=exc.detail)
                    return
                message, created = await insert_message(
                    db, room_id=room_id, sender_id=user_id, payload=payload
                )

            if created:
                if not await publish_message(realtime, message):
                    await websocket.send_json(
                        {
                            "type": "error",
                            "code": "fanout_unavailable",
                            "detail": (
                                "Message saved, but live delivery is unavailable. "
                                "Reconnect and read history."
                            ),
                        }
                    )
            else:
                await websocket.send_json(
                    {
                        "type": "ack",
                        "client_message_id": message.client_message_id,
                        "message_id": str(message.id),
                        "seq": message.seq,
                        "duplicate": True,
                    }
                )
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("websocket handler failed", extra={"room_id": str(room_id)})
    finally:
        tasks = [task for task in (sender_task, heartbeat_task) if task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=1.0)
        try:
            await pubsub.unsubscribe()
            await pubsub.aclose()
        except RedisError:
            logger.warning("websocket pubsub close failed", exc_info=True)
        await realtime.leave_presence(room_id, user_id, connection_id)
        await _publish_presence(realtime, room_id)
        if websocket.client_state is WebSocketState.CONNECTED:
            await websocket.close()


async def _event_stream(
    request: Request,
    room_id: UUID,
    user_id: UUID,
    settings: Settings,
    last_seq: int,
) -> AsyncIterator[str]:
    factory = request.app.state.session_factory
    realtime: Realtime = request.app.state.realtime
    connection_id = realtime.new_connection_id()
    pubsub = None
    last_sent = last_seq
    last_presence_touch = time.monotonic()
    try:
        try:
            pubsub = await realtime.subscribe(room_id)
        except RedisError:
            logger.warning(
                "sse subscribe failed", extra={"room_id": str(room_id)}, exc_info=True
            )
            yield _sse_event(
                "error",
                {
                    "type": "error",
                    "code": "fanout_unavailable",
                    "detail": "Real-time fan-out is unavailable.",
                },
            )
            return

        await realtime.touch_presence(room_id, user_id, connection_id)
        await _publish_presence(realtime, room_id)

        cursor = last_seq
        while True:
            async with factory() as replay_db:
                replay = await list_messages(
                    replay_db,
                    room_id,
                    after_seq=cursor,
                    limit=settings.chat_replay_limit,
                )
            if not replay:
                break
            for message in replay:
                yield _sse_event(
                    "message", message_event(message), event_id=message.seq
                )
                last_sent = max(last_sent, message.seq)
            cursor = replay[-1].seq
            now = time.monotonic()
            if now - last_presence_touch >= settings.chat_presence_heartbeat_seconds:
                await realtime.touch_presence(room_id, user_id, connection_id)
                last_presence_touch = now
            if len(replay) < settings.chat_replay_limit:
                break

        while True:
            if await request.is_disconnected():
                break
            now = time.monotonic()
            if now - last_presence_touch >= settings.chat_presence_heartbeat_seconds:
                await realtime.touch_presence(room_id, user_id, connection_id)
                last_presence_touch = now
            try:
                raw = await pubsub.get_message(
                    ignore_subscribe_messages=True,
                    timeout=settings.chat_sse_keepalive_seconds,
                )
            except RedisError:
                logger.warning(
                    "sse pubsub read failed",
                    extra={"room_id": str(room_id)},
                    exc_info=True,
                )
                break

            if raw is None:
                yield ": keepalive\n\n"
                continue

            try:
                event = json.loads(raw["data"])
            except (json.JSONDecodeError, TypeError):
                continue
            if event.get("type") == "message":
                seq = event.get("message", {}).get("seq")
                if not isinstance(seq, int) or seq <= last_sent:
                    continue
                last_sent = seq
                yield _sse_event("message", event, event_id=seq)
            else:
                yield _sse_event(str(event.get("type", "event")), event)
    finally:
        if pubsub is not None:
            try:
                await pubsub.unsubscribe()
                await pubsub.aclose()
            except RedisError:
                logger.warning("sse pubsub close failed", exc_info=True)
        await realtime.leave_presence(room_id, user_id, connection_id)
        await _publish_presence(realtime, room_id)


@router.get(
    "/rooms/{room_id}/events",
    summary="Stream chat events with Server-Sent Events",
    response_class=StreamingResponse,
)
async def chat_events(
    room_id: UUID,
    request: Request,
    token: Annotated[str | None, Query()] = None,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    """SSE authenticates with `?token=` because browser EventSource cannot set headers."""
    settings: Settings = request.app.state.settings
    factory = request.app.state.session_factory
    async with factory() as db:
        user = await authenticate_access_token(token, db, settings)
        await require_room_member(db, room_id, user.id)

    try:
        last_seq = int(last_event_id) if last_event_id else 0
    except ValueError as exc:
        raise BadRequestError(
            "Last-Event-ID must be a message sequence number"
        ) from exc
    if last_seq < 0:
        raise BadRequestError("Last-Event-ID must be non-negative")

    return StreamingResponse(
        _event_stream(request, room_id, user.id, settings, last_seq),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
