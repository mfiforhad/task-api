import threading
import time
from collections import defaultdict, deque


class InMemoryRateLimiter:
    """A per-process sliding-window limiter.

    This is intentionally small: it stops a single instance from being hammered
    and makes the concept concrete. Multi-worker deployments need a shared store
    such as Redis (chapter 10).
    """

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    async def hit(self, key: str, limit: int, window_seconds: float) -> int | None:
        """Record one hit. Return retry-after seconds when the limit is exceeded."""
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            hits = self._hits[key]
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= limit:
                return max(1, int(hits[0] + window_seconds - now) + 1)
            hits.append(now)
            return None

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


login_limiter = InMemoryRateLimiter()
