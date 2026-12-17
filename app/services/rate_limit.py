import logging
from typing import Protocol

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.rate_limit import InMemoryRateLimiter

logger = logging.getLogger("app.rate_limit")


class Limiter(Protocol):
    async def hit(self, key: str, limit: int, window_seconds: int) -> int | None: ...


class RedisRateLimiter:
    """Fixed-window counter shared by every process.

    The counter is one Redis `INCR`; the first hit in a window sets the expiry.
    A fixed window can allow a short burst at a boundary. A sliding-window
    sorted set costs more memory but avoids that burst; see the chapter notes.
    """

    def __init__(self, client: Redis, fallback: Limiter | None = None) -> None:
        self._client = client
        self._fallback = fallback or InMemoryRateLimiter()

    async def hit(self, key: str, limit: int, window_seconds: int) -> int | None:
        redis_key = f"rl:{key}:{window_seconds}"
        try:
            count = await self._client.incr(redis_key)
            if count == 1:
                await self._client.expire(redis_key, window_seconds)
            if count <= limit:
                return None
            ttl = await self._client.ttl(redis_key)
            return max(1, ttl)
        except RedisError:
            logger.warning(
                "redis rate limiter unavailable; using in-process fallback",
                exc_info=True,
            )
            return await self._fallback.hit(key, limit, window_seconds)

    async def reset(self) -> None:
        try:
            keys = [key async for key in self._client.scan_iter(match="rl:*")]
            if keys:
                await self._client.delete(*keys)
        except RedisError:
            logger.warning("redis rate limiter reset failed", exc_info=True)
