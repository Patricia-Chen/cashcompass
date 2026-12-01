"""Human-in-the-loop write confirmation (FR-31, §9.6, decision A8).

A write tool called without a valid confirm token does NOT write. It returns the
diff it intends to apply plus a server-issued token. The client renders the diff,
the user confirms, and the client posts the token back. Only then does the write
execute.

The token -- not a re-sent payload -- is what authorises the commit, so the
confirmed content cannot be altered between the diff and the write.

Redis is the store. When Redis is unreachable an in-process dict is used, which
is correct for the single-worker deployment (NFR-07) and keeps the product
working rather than refusing all writes.
"""
from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass
from typing import Any, Optional

from app.config import get_settings

settings = get_settings()
TTL_SECONDS = 600  # 10 minutes to review a diff before it expires

_redis: Any = None
_redis_failed_at: float = 0.0
_local: dict[str, tuple[float, dict[str, Any]]] = {}


def _client() -> Any:
    global _redis, _redis_failed_at
    now = time.monotonic()
    if _redis is None and now - _redis_failed_at < 30:
        return None
    if _redis is None:
        try:
            import redis as redis_lib

            candidate = redis_lib.Redis.from_url(
                settings.redis_url, socket_timeout=1, decode_responses=True
            )
            candidate.ping()
            _redis = candidate
        except Exception:
            _redis = None
            _redis_failed_at = now
            return None
    return _redis


@dataclass(frozen=True, slots=True)
class PendingWrite:
    token: str
    tool: str
    payload: dict[str, Any]
    diff: dict[str, Any]
    idempotency_key: str
    user_id: int
    expires_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "tool": self.tool,
            "payload": self.payload,
            "diff": self.diff,
            "idempotency_key": self.idempotency_key,
            "user_id": self.user_id,
            "expires_at": self.expires_at,
        }


def issue(*, user_id: int, tool: str, payload: dict[str, Any], diff: dict[str, Any]) -> PendingWrite:
    token = secrets.token_urlsafe(24)
    idem = secrets.token_urlsafe(16)
    pending = PendingWrite(
        token=token, tool=tool, payload=payload, diff=diff, idempotency_key=idem,
        user_id=user_id, expires_at=time.time() + TTL_SECONDS,
    )
    client = _client()
    body = json.dumps(pending.to_dict())
    if client is not None:
        try:
            client.setex(f"confirm:{user_id}:{token}", TTL_SECONDS, body)
            return pending
        except Exception:
            pass
    _local[f"confirm:{user_id}:{token}"] = (pending.expires_at, pending.to_dict())
    _prune_local()
    return pending


def consume(user_id: int, token: str) -> Optional[PendingWrite]:
    """Read and delete. A token is single-use, so a double click cannot write twice."""
    key = f"confirm:{user_id}:{token}"
    raw: Optional[str] = None
    client = _client()
    if client is not None:
        try:
            pipe = client.pipeline()
            pipe.get(key)
            pipe.delete(key)
            raw, _ = pipe.execute()
        except Exception:
            raw = None
    if raw is None:
        entry = _local.pop(key, None)
        if entry is None:
            return None
        expires_at, data = entry
        if expires_at < time.time():
            return None
        raw = json.dumps(data)
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if data.get("user_id") != user_id:
        return None
    if float(data.get("expires_at", 0)) < time.time():
        return None
    return PendingWrite(
        token=data["token"], tool=data["tool"], payload=data["payload"], diff=data["diff"],
        idempotency_key=data["idempotency_key"], user_id=data["user_id"],
        expires_at=float(data["expires_at"]),
    )


def peek(user_id: int, token: str) -> Optional[PendingWrite]:
    """Non-consuming read, for rendering the confirmation card on page reload."""
    key = f"confirm:{user_id}:{token}"
    client = _client()
    raw: Optional[str] = None
    if client is not None:
        try:
            raw = client.get(key)
        except Exception:
            raw = None
    if raw is None:
        entry = _local.get(key)
        if entry is None:
            return None
        expires_at, data = entry
        if expires_at < time.time():
            return None
        raw = json.dumps(data)
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if data.get("user_id") != user_id:
        return None
    return PendingWrite(
        token=data["token"], tool=data["tool"], payload=data["payload"], diff=data["diff"],
        idempotency_key=data["idempotency_key"], user_id=data["user_id"],
        expires_at=float(data["expires_at"]),
    )


def _prune_local() -> None:
    now = time.time()
    for key in [k for k, (expires_at, _) in _local.items() if expires_at < now]:
        _local.pop(key, None)

# ── original call arguments ───────────────────────────────────────────────
# The confirm route has to re-invoke the write tool with the same arguments plus
# the token. Storing them here, server-side, means the client only ever sends a
# token: it cannot alter the payload between seeing the diff and confirming it
# (A8). The write itself still executes from `PendingWrite.payload`, so these
# arguments are belt-and-braces rather than the authorising value.
_args_local: dict[str, tuple[float, str, dict[str, Any]]] = {}


def remember_call(user_id: int, token: str, tool_name: str, arguments: dict[str, Any]) -> None:
    key = f"callargs:{user_id}:{token}"
    body = json.dumps(arguments, default=str)
    client = _client()
    if client is not None:
        try:
            client.setex(key, TTL_SECONDS, body)
            _args_local[key] = (time.time() + TTL_SECONDS, tool_name, arguments)
            return
        except Exception:
            pass
    _args_local[key] = (time.time() + TTL_SECONDS, tool_name, arguments)


def recall_call(user_id: int, token: str) -> Optional[tuple[str, dict[str, Any]]]:
    """Returns (tool_name, arguments) or None. Non-consuming: `consume` on the
    pending write is what makes the confirmation single-use."""
    key = f"callargs:{user_id}:{token}"
    entry = _args_local.get(key)
    if entry is not None:
        expires_at, tool_name, arguments = entry
        if expires_at >= time.time():
            return tool_name, arguments
        _args_local.pop(key, None)
    client = _client()
    if client is None:
        return None
    try:
        raw = client.get(key)
    except Exception:
        return None
    if not raw:
        return None
    try:
        return "unknown", json.loads(raw)
    except (TypeError, ValueError):
        return None