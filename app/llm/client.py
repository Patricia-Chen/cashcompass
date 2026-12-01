"""Model access through LiteLLM (PRD §14).

Two responsibilities:
  * **model layering** -- an inexpensive model for parsing and classification,
    a stronger model for reasoning and narrative;
  * **provider fallback** and honest failure -- a model outage degrades the
    product to rule-based operation (NFR-08); it never fabricates an answer.

Every call returns token usage so the cost ceiling (NFR-14) and metric M13 can
be accounted per user and per turn.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from app.config import get_settings

log = logging.getLogger(__name__)
settings = get_settings()

Tier = Literal["main", "parse"]


class ModelUnavailable(RuntimeError):
    """Raised when every provider attempt failed. Callers must degrade, not guess."""


@dataclass(slots=True)
class ModelResult:
    content: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    finish_reason: str = ""
    raw: Any = None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


def _client_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if settings.llm_api_key:
        kwargs["api_key"] = settings.llm_api_key
    if settings.llm_base_url:
        kwargs["api_base"] = settings.llm_base_url
    return kwargs


def model_for(tier: Tier) -> str:
    return _routable(settings.model_main if tier == "main" else settings.model_parse)


def _routable(name: str) -> str:
    """Give litellm a model name it can route.

    litellm picks the provider from the model name, so a name it does not recognise
    fails with "LLM Provider NOT provided" before it ever dials `LLM_BASE_URL`.
    Against a custom OpenAI-compatible relay the explicit `openai/` route is what
    tells litellm to speak plain OpenAI to that base. A name that already carries a
    provider prefix is left alone, so pointing MODEL_MAIN at a first-party model
    still works, and with no relay configured nothing is rewritten.
    """
    if not settings.llm_base_url or "/" in name:
        return name
    return f"openai/{name}"


# ── circuit breaker ────────────────────────────────────────────────────────
# A dead provider must not cost every request its full retry budget. The first
# exhausted call opens the breaker for BREAKER_COOLDOWN_SECONDS, during which
# callers degrade immediately (NFR-08) instead of each waiting out two timeouts.
# Without this, one unreachable endpoint turns a 3 s page into a 60 s page.
BREAKER_COOLDOWN_SECONDS = 180.0
ATTEMPTS = 2
# Per-attempt read timeout, per-tier wall-clock deadline, and per-tier attempt
# count.  The parse tier gets one attempt because it has a complete rule-based
# fallback (NFR-08): retrying a deterministic extraction task buys nothing and
# costs the user seconds.
# The main tier's per-attempt bound is configured rather than hardcoded, because
# how long a healthy provider takes is a deployment fact (see config.py).
# The parse tier stays tighter than main because a rule parser is waiting behind it
# and quick capture should feel immediate, but 10 s was below what the configured
# relay needs on a cold first call (litellm import, TLS, provider warm-up), so every
# capture silently fell back to rules and MODEL_PARSE was never exercised.
TIER_TIMEOUT: dict[str, float] = {"main": settings.model_attempt_timeout_seconds, "parse": 20.0}
# Two attempts on the main tier, so an unbounded call is still capped at twice one.
TIER_DEADLINE: dict[str, float] = {
    "main": settings.model_attempt_timeout_seconds * 2, "parse": 24.0,
}
TIER_ATTEMPTS: dict[str, int] = {"main": 2, "parse": 1}
CONNECT_TIMEOUT = 5.0

# Whether a tier's failure is allowed to declare the provider down. The parse tier
# has a complete rule-based fallback, so when it times out the product keeps
# working exactly as designed -- that is not an outage, and treating it as one let
# a single slow capture open the breaker and push every chat turn into reduced mode
# for the whole cooldown. Only the main tier, whose failure the user actually
# experiences, trips it.
TIER_TRIPS_BREAKER: dict[str, bool] = {"main": True, "parse": False}

_lock = threading.Lock()
_open_until = 0.0
_failures = 0


def _trip() -> None:
    global _open_until, _failures
    with _lock:
        _failures += 1
        _open_until = time.monotonic() + BREAKER_COOLDOWN_SECONDS


def _reset() -> None:
    global _open_until, _failures
    with _lock:
        _failures = 0
        _open_until = 0.0


def breaker_open_seconds() -> float:
    """How much longer the provider will be skipped; 0.0 when it is healthy."""
    with _lock:
        return max(0.0, _open_until - time.monotonic())


def consecutive_failures() -> int:
    with _lock:
        return _failures


def is_configured() -> bool:
    """A provider is wired up *and* we intend to use it."""
    return settings.llm_enabled and bool(settings.llm_api_key)


def is_available() -> bool:
    """Configured *and* not currently failing. This is the gate callers use."""
    return is_configured() and breaker_open_seconds() <= 0.0




class DeadlineExceeded(Exception):
    """The provider did not answer inside the wall-clock budget we gave it."""


def _guarded(fn: Callable[[], Any], seconds: float) -> Any:
    """Run fn on a daemon thread and abandon it if it overruns its budget.

    This is the only bound in the file that does not depend on the provider stack
    co-operating.  litellm and the OpenAI SDK both accept a timeout and both
    happily exceed it when the failure is a black-holed TCP connect, so the
    deadline is enforced here instead.  The thread is a daemon: an abandoned call
    can never hold the interpreter open at shutdown.
    """
    box: dict[str, Any] = {}
    done = threading.Event()

    def runner() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - carried back to the caller
            box["error"] = exc
        finally:
            done.set()

    worker = threading.Thread(target=runner, name="llm-call", daemon=True)
    worker.start()
    if not done.wait(seconds):
        raise DeadlineExceeded(f"model call exceeded its {seconds:.0f}s budget")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _provider_client(seconds: float) -> Any:
    """An OpenAI SDK client whose *connect* phase is bounded too.

    litellm's own timeout only covers the read phase, so an endpoint that
    black-holes TCP connect blocks for the operating system's retry budget
    (~41 s on Windows) no matter what timeout it was given.  A hung provider
    must never become a hung request (NFR-04).  Retries are disabled here as
    well: the loop below owns the retry policy, and litellm multiplying it
    internally is what turned a 12 s budget into a 41 s wait.
    """
    import httpx
    from openai import OpenAI

    kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(seconds, connect=min(CONNECT_TIMEOUT, seconds)),
        "max_retries": 0,
    }
    if settings.llm_api_key:
        kwargs["api_key"] = settings.llm_api_key
    if settings.llm_base_url:
        kwargs["base_url"] = settings.llm_base_url
    return OpenAI(**kwargs)


def complete(
    *,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    tier: Tier = "main",
    temperature: float = 0.2,
    max_tokens: int = 1200,
    response_format: Optional[dict[str, Any]] = None,
    timeout: Optional[float] = None,
) -> ModelResult:
    """One model call inside a hard wall-clock deadline (§9.6).

    Raises ModelUnavailable when the deadline passes or every attempt fails, so
    the caller degrades explicitly instead of silently inventing content.
    """
    if not is_configured():
        raise ModelUnavailable("no model API key configured (LLM_API_KEY)")
    remaining = breaker_open_seconds()
    if remaining > 0:
        raise ModelUnavailable(
            f"model circuit open for another {remaining:.0f}s after "
            f"{consecutive_failures()} consecutive failure(s)"
        )

    try:
        import litellm
        from litellm import completion as litellm_completion
    except ImportError as exc:  # pragma: no cover
        raise ModelUnavailable(f"litellm not installed: {exc}") from exc
    litellm.num_retries = 0  # this function owns the retry policy
    litellm.suppress_debug_info = True

    model = model_for(tier)
    attempts = TIER_ATTEMPTS.get(tier, ATTEMPTS)
    deadline = time.monotonic() + (
        timeout if timeout is not None else TIER_DEADLINE.get(tier, 45.0)
    )

    kwargs: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        **_client_kwargs(),
    }
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"
    if response_format is not None:
        kwargs["response_format"] = response_format

    last_error: Exception | None = None
    client: Any = None
    try:
        for attempt in range(attempts):
            budget = deadline - time.monotonic()
            if budget <= 0:
                last_error = last_error or TimeoutError("deadline reached before this attempt")
                break
            per_attempt = min(TIER_TIMEOUT.get(tier, 25.0), budget)
            started = time.monotonic()
            try:
                if client is not None:
                    client.close()
                client = _provider_client(per_attempt)
                response = _guarded(
                    lambda: litellm_completion(**kwargs, timeout=per_attempt, client=client),
                    per_attempt,
                )
                choice = response.choices[0]
                message = choice.message
                usage = getattr(response, "usage", None)
                _reset()
                return ModelResult(
                    content=message.content or "",
                    tool_calls=[
                        {
                            "id": call.id,
                            "name": call.function.name,
                            "arguments": call.function.arguments,
                        }
                        for call in (message.tool_calls or [])
                    ],
                    model=getattr(response, "model", model) or model,
                    input_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
                    output_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
                    latency_ms=int((time.monotonic() - started) * 1000),
                    finish_reason=getattr(choice, "finish_reason", "") or "",
                    raw=response,
                )
            except Exception as exc:  # noqa: BLE001 - provider errors are heterogeneous
                last_error = exc
                log.warning(
                    "model call attempt %d/%d failed after %dms: %s",
                    attempt + 1, attempts,
                    int((time.monotonic() - started) * 1000), exc,
                )
                if attempt < attempts - 1:
                    time.sleep(min(0.5 * (2 ** attempt),
                                   max(0.0, deadline - time.monotonic())))
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - closing is best effort
                pass

    if TIER_TRIPS_BREAKER.get(tier, True):
        _trip()
    raise ModelUnavailable(f"all {attempts} model attempts failed: {last_error}")
