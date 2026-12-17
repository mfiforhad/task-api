import json
import logging
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger("app.cache")


class Cache:
    """Small JSON cache with a deliberate fail-open policy.

    A cache is an optimisation, not a source of truth. If Redis is unavailable
    the request still succeeds; the database answers and the cache is skipped.
    """

    def __init__(self, client: Redis) -> None:
        self._client = client

    async def ping(self) -> bool:
        try:
            return bool(await self._client.ping())
        except RedisError:
            logger.warning("cache ping failed", exc_info=True)
            return False

    async def get_json(self, key: str) -> Any | None:
        try:
            raw = await self._client.get(key)
        except RedisError:
            logger.warning("cache get failed", extra={"key": key}, exc_info=True)
            return None
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("cache value is not valid json", extra={"key": key})
            return None

    async def set_json(self, key: str, value: Any, ttl_seconds: int) -> None:
        try:
            await self._client.set(key, json.dumps(value), ex=ttl_seconds)
        except RedisError:
            logger.warning("cache set failed", extra={"key": key}, exc_info=True)

    async def delete(self, *keys: str) -> None:
        if not keys:
            return
        try:
            await self._client.delete(*keys)
        except RedisError:
            logger.warning(
                "cache delete failed", extra={"keys": list(keys)}, exc_info=True
            )

    async def close(self) -> None:
        try:
            await self._client.aclose()
        except RedisError:
            logger.warning("cache close failed", exc_info=True)


async def invalidate_task_stats(cache: Cache, owner_id: UUID | None) -> None:
    keys = ["tasks:stats:all"]
    if owner_id is not None:
        keys.append(f"tasks:stats:{owner_id}")
    await cache.delete(*keys)
