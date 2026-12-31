"""Fixed-window rate limiting, backed by Redis (or memory for dev and tests)."""

import asyncio
import time
from dataclasses import dataclass
from typing import Protocol

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.errors import RateLimited, ServiceUnavailable
from app.core.logging import get_logger

logger = get_logger(__name__)


class RateLimiterUnavailable(Exception):
    pass


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    remaining: int
    retry_after: int


class RateLimiter(Protocol):
    async def hit(self, key: str, limit: int, window_seconds: int) -> RateLimitDecision: ...
    async def ping(self) -> None: ...
    async def close(self) -> None: ...


class MemoryRateLimiter:
    """Single-process limiter. Not shared between workers; not for production."""

    def __init__(self) -> None:
        self._windows: dict[str, tuple[int, float]] = {}
        self._lock = asyncio.Lock()

    async def hit(self, key: str, limit: int, window_seconds: int) -> RateLimitDecision:
        now = time.monotonic()
        async with self._lock:
            count, expires = self._windows.get(key, (0, now + window_seconds))
            if expires <= now:
                count, expires = 0, now + window_seconds
            count += 1
            self._windows[key] = (count, expires)
            if len(self._windows) > 10_000:
                self._windows = {k: v for k, v in self._windows.items() if v[1] > now}
        retry_after = max(1, int(expires - now + 0.999))
        return RateLimitDecision(count <= limit, max(0, limit - count), retry_after)

    async def ping(self) -> None:
        return None

    async def close(self) -> None:
        return None


class RedisRateLimiter:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    @classmethod
    def from_url(cls, url: str) -> "RedisRateLimiter":
        return cls(Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2))

    async def hit(self, key: str, limit: int, window_seconds: int) -> RateLimitDecision:
        redis_key = f"ratelimit:{key}"
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incr(redis_key)
                # NX: only the first hit in a window sets the expiry.
                pipe.expire(redis_key, window_seconds, nx=True)
                pipe.ttl(redis_key)
                count, _, ttl = await pipe.execute()
        except (RedisError, OSError) as exc:
            raise RateLimiterUnavailable(str(exc)) from exc
        retry_after = ttl if ttl and ttl > 0 else window_seconds
        return RateLimitDecision(count <= limit, max(0, limit - count), retry_after)

    async def ping(self) -> None:
        try:
            await self._redis.ping()
        except (RedisError, OSError) as exc:
            raise RateLimiterUnavailable(str(exc)) from exc

    async def close(self) -> None:
        await self._redis.aclose()


async def enforce_rate_limit(
    limiter: RateLimiter, key: str, limit: int, *, window_seconds: int = 60, fail_open: bool
) -> None:
    """Raise ``RateLimited`` when over the limit.

    ``fail_open`` decides what a limiter outage means. Read-only traffic fails
    open (availability); logins and tool executions fail closed, because an
    attacker who can take Redis down must not thereby remove the limits.
    """
    try:
        decision = await limiter.hit(key, limit, window_seconds)
    except RateLimiterUnavailable as exc:
        logger.error("rate_limiter_unavailable", error=str(exc), fail_open=fail_open)
        if fail_open:
            return
        raise ServiceUnavailable("Rate limiting is unavailable; request refused") from exc
    if not decision.allowed:
        raise RateLimited("Rate limit exceeded", retry_after=decision.retry_after)
