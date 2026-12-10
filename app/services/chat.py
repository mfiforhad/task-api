from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ForbiddenError, NotFoundError
from app.models import ChatMessage, ChatRoom, ChatRoomMember, User
from app.schemas.chat import ChatMessageCreate, ChatMessageRead
from app.services.realtime import Realtime


async def get_room(db: AsyncSession, room_id: UUID) -> ChatRoom:
    room = await db.get(ChatRoom, room_id)
    if room is None:
        raise NotFoundError("Chat room not found")
    return room


async def is_member(db: AsyncSession, room_id: UUID, user_id: UUID) -> bool:
    member = await db.get(ChatRoomMember, (room_id, user_id))
    return member is not None


async def require_room_member(
    db: AsyncSession, room_id: UUID, user_id: UUID
) -> ChatRoom:
    room = await get_room(db, room_id)
    if not await is_member(db, room_id, user_id):
        raise ForbiddenError("Join the room before reading or posting messages")
    return room


async def create_room(db: AsyncSession, name: str, creator_id: UUID) -> ChatRoom:
    room = ChatRoom(name=name, created_by=creator_id)
    db.add(room)
    await db.flush()
    db.add(ChatRoomMember(room_id=room.id, user_id=creator_id))
    await db.commit()
    await db.refresh(room)
    return room


async def join_room(db: AsyncSession, room_id: UUID, user_id: UUID) -> bool:
    await get_room(db, room_id)
    if await is_member(db, room_id, user_id):
        return False
    db.add(ChatRoomMember(room_id=room_id, user_id=user_id))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return False
    return True


async def leave_room(db: AsyncSession, room_id: UUID, user_id: UUID) -> None:
    await get_room(db, room_id)
    member = await db.get(ChatRoomMember, (room_id, user_id))
    if member is not None:
        await db.delete(member)
        await db.commit()


async def list_rooms(db: AsyncSession, user_id: UUID) -> list[ChatRoom]:
    rows = await db.scalars(
        select(ChatRoom)
        .join(ChatRoomMember, ChatRoomMember.room_id == ChatRoom.id)
        .where(ChatRoomMember.user_id == user_id)
        .order_by(ChatRoom.created_at, ChatRoom.id)
    )
    return list(rows)


async def list_messages(
    db: AsyncSession, room_id: UUID, *, after_seq: int = 0, limit: int = 50
) -> list[ChatMessage]:
    rows = await db.scalars(
        select(ChatMessage)
        .where(ChatMessage.room_id == room_id, ChatMessage.seq > after_seq)
        .order_by(ChatMessage.seq)
        .limit(limit)
    )
    return list(rows)


async def insert_message(
    db: AsyncSession,
    *,
    room_id: UUID,
    sender_id: UUID,
    payload: ChatMessageCreate,
) -> tuple[ChatMessage, bool]:
    """Insert a message once per `(room, client_message_id)`.

    Returns `(message, created)`. A retry with the same client id returns the
    existing row instead of creating a duplicate or publishing a second event.
    """
    message = ChatMessage(
        room_id=room_id,
        sender_id=sender_id,
        client_message_id=payload.client_message_id,
        content=payload.content,
    )
    db.add(message)
    try:
        await db.commit()
        await db.refresh(message)
        return message, True
    except IntegrityError:
        await db.rollback()
        existing = await db.scalar(
            select(ChatMessage).where(
                ChatMessage.room_id == room_id,
                ChatMessage.client_message_id == payload.client_message_id,
            )
        )
        if existing is None:
            raise
        return existing, False


def message_event(message: ChatMessage) -> dict:
    data = ChatMessageRead.model_validate(message).model_dump(mode="json")
    return {"type": "message", "room_id": str(message.room_id), "message": data}


async def publish_message(realtime: Realtime, message: ChatMessage) -> bool:
    return await realtime.publish_event(message.room_id, message_event(message))


async def presence_users(
    db: AsyncSession, room_id: UUID, user_ids: list[UUID]
) -> list[User]:
    if not user_ids:
        return []
    rows = await db.scalars(
        select(User).where(User.id.in_(user_ids)).order_by(User.display_name, User.id)
    )
    return list(rows)
