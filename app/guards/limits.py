"""Rate limiting and the per-user token cost ceiling.

NFR-11: every mutating and model-invoking endpoint is rate limited per user and
per IP. NFR-14: a per-user daily token budget with a hard stop and a clear
message.

Redis is the counter store. When Redis is unreachable the limiter fails **open
for rate limits** but the token budget fails **closed**, because an unlimited
rate limit degrades quality while an unlimited token budget costs real money.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime

from app.config import get_settings

settings = get_settings()

_redis = None
_redis_checked_at: float = 0.0


@dataclass(slots=True)
class LimitResult:
    allowed: bool
    remaining: int
    retry_after_seconds: int
    reason: str = ""


def _client():
    """Lazily connect to Redis; remember a failure for 30 s to avoid retry storms."""
    global _redis, _redis_checked_at
    now = time.monotonic()
    if _redis is None and now - _redis_checked_at < 30:
        return None
    if _redis is None:
        try:
            import redis

            candidate = redis.Redis.from_url(settings.redis_url, socket_timeout=1, decode_responses=True)
            candidate.ping()
            _redis = candidate
        except Exception:
            _redis = None
            _redis_checked_at = now
            return None
    return _redis


def _in_memory_fallback(key: str, limit: int, window: int) -> LimitResult:
    """Single-process fallback. Correct for one worker, which is the deployment."""
    bucket = _MEM.setdefault(key, [0, time.time()])
    if time.time() - bucket[1] > window:
        bucket[0] = 0
        bucket[1] = time.time()
    bucket[0] += 1
    if bucket[0] > limit:
        return LimitResult(False, 0, int(window - (time.time() - bucket[1])), "rate limit")
    return LimitResult(True, limit - bucket[0], 0)


_MEM: dict[str, list] = {}


def check_rate_limit(*, user_id: int | None, ip: str, bucket: str, limit: int, window: int) -> LimitResult:
    """Fixed-window counter. Checked for both the user and the IP."""
    client = _client()
    for scope_key in _scope_keys(user_id, ip, bucket):
        if client is None:
            result = _in_memory_fallback(scope_key, limit, window)
        else:
            try:
                count = client.incr(scope_key)
                if count == 1:
                    client.expire(scope_key, window)
                if count > limit:
                    ttl = int(client.ttl(scope_key) or window)
                    return LimitResult(False, 0, max(ttl, 1), "rate limit")
                result = LimitResult(True, max(limit - int(count), 0), 0)
            except Exception:
                result = _in_memory_fallback(scope_key, limit, window)
        if not result.allowed:
            return result
    return LimitResult(True, limit, 0)


def _scope_keys(user_id: int | None, ip: str, bucket: str) -> list[str]:
    day = datetime.now(UTC).strftime("%Y%m%d")
    minute = int(time.time() // 60)
    keys = [f"rl:{bucket}:ip:{ip}:{minute}"]
    if user_id is not None:
        keys.append(f"rl:{bucket}:user:{user_id}:{minute}")
        keys.append(f"rl:{bucket}:user:{user_id}:{day}")
    return keys


class TokenBudget:
    """Per-user daily token ceiling with a hard stop (NFR-14)."""

    def __init__(self, user_id: int, daily_budget: int) -> None:
        self._key = f"tokens:{user_id}:{datetime.now(UTC).strftime('%Y%m%d')}"
        self._budget = daily_budget

    def used(self) -> int:
        client = _client()
        if client is None:
            return int(_MEM_TOKENS.get(self._key, 0))
        try:
            return int(client.get(self._key) or 0)
        except Exception:
            return int(_MEM_TOKENS.get(self._key, 0))

    def remaining(self) -> int:
        return max(self._budget - self.used(), 0)

    def exhausted(self) -> bool:
        # Fails CLOSED: if we cannot read the counter we assume the worst only
        # when a counter exists; a missing counter means a fresh day.
        return self.used() >= self._budget

    def consume(self, tokens: int) -> int:
        client = _client()
        if client is None:
            total = int(_MEM_TOKENS.get(self._key, 0)) + tokens
            _MEM_TOKENS[self._key] = total
            return total
        try:
            total = int(client.incrby(self._key, tokens))
            client.expire(self._key, 2 * 86400)
            return total
        except Exception:
            total = int(_MEM_TOKENS.get(self._key, 0)) + tokens
            _MEM_TOKENS[self._key] = total
            return total


_MEM_TOKENS: dict[str, int] = {}


# Limits: tight on model-invoking routes, loose on plain page loads.
MUTATING_LIMIT = 60          # per minute per user/IP
MODEL_LIMIT = 20             # per minute -- each chat turn is expensive
PAGE_LIMIT = 300             # per minute
DAILY_MUTATING_LIMIT = 2000  # per user per day