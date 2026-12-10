import json
import logging
import time
from uuid import UUID, uuid4

from redis.asyncio import Redis
from redis.asyncio.client import PubSub
from redis.exceptions import RedisError

from app.core.config import Settings

logger = logging.getLogger("app.realtime")


def room_channel(room_id: UUID) -> str:
    return f"chat:room:{room_id}"


def presence_key(room_id: UUID) -> str:
    return f"chat:presence:{room_id}"


class Realtime:
    """Redis Pub/Sub fan-out and presence for chat connections.

    Each connection owns one Pub/Sub subscription and one presence member. A
    connection id keeps two tabs for the same user from deleting each other's
    presence when one closes.
    """

    def __init__(self, client: Redis, settings: Settings) -> None:
        self._client = client
        self._presence_ttl = settings.chat_presence_ttl_seconds

    async def publish_event(self, room_id: UUID, event: dict) -> bool:
        try:
            await self._client.publish(room_channel(room_id), json.dumps(event))
        except RedisError:
            logger.warning(
                "realtime publish failed",
                extra={"room_id": str(room_id)},
                exc_info=True,
            )
            return False
        return True

    async def subscribe(self, room_id: UUID) -> PubSub:
        pubsub = self._client.pubsub()
        await pubsub.subscribe(room_channel(room_id))
        return pubsub

    async def touch_presence(
        self, room_id: UUID, user_id: UUID, connection_id: str
    ) -> None:
        now = time.time()
        cutoff = now - self._presence_ttl
        key = presence_key(room_id)
        member = f"{user_id}:{connection_id}"
        try:
            pipe = self._client.pipeline()
            pipe.zadd(key, {member: now})
            pipe.zremrangebyscore(key, "-inf", cutoff)
            pipe.expire(key, self._presence_ttl * 2)
            await pipe.execute()
        except RedisError:
            logger.warning(
                "presence touch failed", extra={"room_id": str(room_id)}, exc_info=True
            )

    async def leave_presence(
        self, room_id: UUID, user_id: UUID, connection_id: str
    ) -> None:
        key = presence_key(room_id)
        member = f"{user_id}:{connection_id}"
        try:
            await self._client.zrem(key, member)
        except RedisError:
            logger.warning(
                "presence remove failed", extra={"room_id": str(room_id)}, exc_info=True
            )

    async def presence_user_ids(self, room_id: UUID) -> list[UUID]:
        now = time.time()
        cutoff = now - self._presence_ttl
        key = presence_key(room_id)
        try:
            pipe = self._client.pipeline()
            pipe.zremrangebyscore(key, "-inf", cutoff)
            pipe.zrangebyscore(key, cutoff, "+inf")
            results = await pipe.execute()
        except RedisError:
            logger.warning(
                "presence read failed", extra={"room_id": str(room_id)}, exc_info=True
            )
            return []

        members: list[UUID] = []
        seen: set[UUID] = set()
        for raw in results[1]:
            user_id_text = raw.rsplit(":", 1)[0]
            try:
                user_id = UUID(user_id_text)
            except ValueError:
                continue
            if user_id not in seen:
                seen.add(user_id)
                members.append(user_id)
        return members

    async def presence_event(self, room_id: UUID) -> dict:
        users = await self.presence_user_ids(room_id)
        return {
            "type": "presence",
            "room_id": str(room_id),
            "users": [str(user_id) for user_id in users],
        }

    async def publish_presence(self, room_id: UUID) -> None:
        await self.publish_event(room_id, await self.presence_event(room_id))

    @staticmethod
    def new_connection_id() -> str:
        return uuid4().hex
