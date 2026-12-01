"""The bounded agent loop (PRD section 9.1, doc 04 section 3.1).

```
build context -> model -> tools -> append -> ... -> final answer
              -> verifier -> deliver (one event, no token streaming) -> persist
```

Bounds are enforced here and nowhere else: an iteration cap, a per-turn token cap,
a hard wall-clock deadline, duplicate-call detection and a per-user daily token
budget. When a bound is hit the loop stops and the answer says what it could not
finish, rather than looping or silently truncating.

The loop is a **generator of events**. The web layer turns those into SSE frames,
which keeps the stream non-blocking (A7) and lets the same loop be driven by a
test harness with no HTTP at all.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Iterator, Optional, Sequence

from app.agent import confirm as confirm_store
from app.agent import context as context_builder
from app.agent import degraded as degraded_mode
from app.agent import textcalls
from app.agent import verifier
from app.agent.prompts import CURRENT_VERSION
from app.agent.schemas import Envelope, ToolContext
from app.agent.tools import registry
from app.config import get_settings
from app.guards.limits import TokenBudget
from app.llm import client as llm

log = logging.getLogger(__name__)
settings = get_settings()

FINAL_MAX_TOKENS = 900
DUPLICATE_HINT = (
    "You already called this tool with these exact arguments in this turn and got "
    "the result above. Do not call it again; use that result, or call a different "
    "tool if you need something else."
)


@dataclass(slots=True)
class Event:
    """One SSE frame. `event` is the frame name, `data` is JSON-serialisable."""

    event: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TurnOutcome:
    answer: str
    trace_id: str
    envelopes: list[dict[str, Any]]
    pending_writes: list[dict[str, Any]]
    tool_calls: list[dict[str, Any]]
    verifier: dict[str, Any]
    degraded: bool
    iterations: int
    model: str
    prompt_version: str
    input_tokens: int
    output_tokens: int
    latency_ms: int
    first_token_ms: Optional[int]
    truncated: bool
    memory: list[dict[str, Any]]
    message_id: Optional[int] = None


def _canonical(arguments: Any) -> str:
    try:
        return json.dumps(arguments, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(arguments)


def _envelope_summary(envelope: Envelope) -> str:
    """One line for the tool-activity panel. Never a full dump."""
    if envelope.error:
        return envelope.error[:180]
    data = envelope.data
    if isinstance(data, dict):
        for key in ("safe_to_spend_display", "verdict", "amount_hkd", "transaction_id",
                    "first_shortfall", "count", "month", "name"):
            if key in data:
                value = data[key]
                if isinstance(value, dict):
                    value = value.get("date") or value.get("label") or "…"
                return f"{key}={value}"
        return f"{len(data)} field(s)"
    if isinstance(data, list):
        return f"{len(data)} row(s)"
    return "ok"


def stream_turn(
    ctx: ToolContext,
    *,
    text: str,
    history: Sequence[Any] = (),
    untrusted: Optional[dict[str, str]] = None,
    persist: bool = True,
) -> Iterator[Event]:
    """Run one user turn to completion, yielding events as they happen."""
    started = time.monotonic()
    deadline = started + settings.turn_timeout_seconds
    trace_id = uuid.uuid4().hex
    prompt_version = CURRENT_VERSION

    envelopes: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    pending_writes: list[dict[str, Any]] = []
    seen_calls: dict[str, Envelope] = {}
    memory_events: list[dict[str, Any]] = []

    def elapsed_ms() -> int:
        return int((time.monotonic() - started) * 1000)

    yield Event("start", {"trace_id": trace_id, "prompt_version": prompt_version})

    user = ctx.scoped.user
    budget = TokenBudget(ctx.user_id, int(user.daily_token_budget or settings.daily_token_budget))
    if budget.exhausted():
        yield Event("error", {
            "code": "token_budget_exhausted",
            "message": (
                f"You have used your daily model budget of {budget.used()} tokens. "
                "The Dashboard, Transactions and Forecast screens still work, because "
                "they are computed without a model."
            ),
        })
        return

    model_available = llm.is_available()
    yield Event("status", {
        "model_available": model_available,
        "model": llm.model_for("main") if model_available else None,
        "remaining_tokens_today": budget.remaining(),
    })

    messages = context_builder.build_messages(
        ctx.scoped, user_text=text, history=history,
        prompt_version=prompt_version, degraded=not model_available, untrusted=untrusted,
    )

    answer = ""
    degraded = False
    iterations = 0
    tokens_in = tokens_out = 0
    first_token_ms: Optional[int] = None
    truncated = False
    model_name = ""

    if not model_available:
        degraded = True
    else:
        for envelope_event in _model_iterations(
            ctx, messages=messages, envelopes=envelopes, tool_calls=tool_calls,
            pending_writes=pending_writes, seen_calls=seen_calls, deadline=deadline,
        ):
            kind = envelope_event.event
            if kind == "delta_state":
                iterations = envelope_event.data["iterations"]
                tokens_in = envelope_event.data["input_tokens"]
                tokens_out = envelope_event.data["output_tokens"]
                first_token_ms = envelope_event.data["first_token_ms"]
                model_name = envelope_event.data["model"]
                truncated = envelope_event.data["truncated"]
                answer = envelope_event.data["answer"]
                degraded = envelope_event.data["degraded"]
                continue
            yield envelope_event

    if degraded:
        yield Event("degraded", {
            "reason": "model unavailable" if not model_available else "model call failed",
            "mode": "rule_based",
        })
        turn = degraded_mode.run(ctx, text)
        answer = turn.answer
        envelopes.extend(turn.envelopes)
        pending_writes.extend(turn.pending_writes)
        tool_calls.extend(turn.tool_calls)
        for pending_write in turn.pending_writes:
            confirm_store.remember_call(
                ctx.user_id, pending_write["confirm_token"],
                pending_write["tool"], pending_write.get("arguments") or {},
            )
            yield Event("confirm", {
                "tool": pending_write["tool"],
                "confirm_token": pending_write["confirm_token"],
                "diff": pending_write.get("diff"),
            })
        yield Event("tool", {"name": "rule_based_intent", "status": "ok",
                             "summary": f"intent={turn.intent}"})

    # ── verification ──────────────────────────────────────────────────────
    verdict = verifier.reconcile(answer, envelopes) if answer else None
    if verdict is not None and not verdict.ok and not degraded and model_available:
        yield Event("verifier", {
            "ok": False, "unmatched": [c.raw for c in verdict.unmatched],
            "action": "regenerate",
        })
        messages.append({"role": "assistant", "content": answer})
        messages.append({"role": "user", "content": verifier.regeneration_instruction(verdict)})
        try:
            retry = llm.complete(messages=messages, tools=None, tier="main",
                                 temperature=0.0, max_tokens=FINAL_MAX_TOKENS,
                                 timeout=max(5.0, deadline - time.monotonic()))
            tokens_in += retry.input_tokens
            tokens_out += retry.output_tokens
            budget.consume(retry.total_tokens)
            model_name = retry.model or model_name
            # The retry is model text like any other: a relay route that writes
            # tool calls as text will do so here too, and an imitated
            # "<toolcall>" block must not survive into the delivered answer.
            retry_text = textcalls.sanitize(retry.content or "").strip()
            second = verifier.reconcile(retry_text, envelopes)
            second.regenerated = True
            if second.ok:
                answer, verdict = second.text, second
            else:
                verdict = second
                verdict.note = "reduced"
                answer = verifier.reduce(second)
                yield Event("verifier", {
                    "ok": False, "unmatched": [c.raw for c in second.unmatched],
                    "action": "reduced",
                })
        except llm.ModelUnavailable:
            verdict.note = "verifier could not regenerate; the draft was reduced"
            answer = verifier.reduce(verdict)
    elif verdict is not None and not verdict.ok:
        # Degraded answers are templated from envelope fields, so an unmatched
        # figure here is a bug in a template. Reduce rather than show it.
        answer = verifier.reduce(verdict)
        verdict.note = "reduced"

    # Last line of defence (NFR-19): whichever path produced the answer -- first
    # draft, regeneration, reduction or a degraded template -- tool markup and
    # replayed tool blobs must reach neither the user nor the persisted row.
    answer = textcalls.sanitize(answer).strip()

    if not answer:
        answer = _partial_answer(envelopes, truncated)

    # No token streaming: the model call returns a complete answer, the verifier
    # has already reconciled it, so it is delivered as one event.
    yield Event("delta", {"text": answer})

    outcome = TurnOutcome(
        answer=answer, trace_id=trace_id, envelopes=envelopes,
        pending_writes=[
            {key: value for key, value in item.items() if key != "arguments"}
            for item in pending_writes
        ],
        tool_calls=tool_calls,
        verifier=verifier.summarise(verdict) if verdict else {"ok": True, "claims": 0},
        degraded=degraded, iterations=iterations, model=model_name,
        prompt_version=prompt_version, input_tokens=tokens_in, output_tokens=tokens_out,
        latency_ms=elapsed_ms(), first_token_ms=first_token_ms, truncated=truncated,
        memory=memory_events,
    )

    # ── memory extraction (PRD section 9.4), best effort ──────────────────
    try:
        from app.agent import memory as memory_pipeline

        extracted = memory_pipeline.apply(ctx, text, session_id=ctx.session_id)
        memory_events.extend(extracted)
        outcome.memory = extracted
        for fact in extracted:
            yield Event("memory", fact)
    except Exception:  # noqa: BLE001 - memory must never fail a turn
        log.exception("memory extraction failed for trace %s", trace_id)

    if persist:
        try:
            outcome.message_id = _persist(ctx, text=text, outcome=outcome)
        except Exception:  # noqa: BLE001
            log.exception("could not persist turn %s", trace_id)
            yield Event("warning", {"message": "The conversation could not be saved."})

    yield Event("done", {
        "trace_id": trace_id,
        "answer": answer,
        "message_id": outcome.message_id,
        "verifier": outcome.verifier,
        "degraded": degraded,
        "iterations": iterations,
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "latency_ms": outcome.latency_ms,
        "first_token_ms": first_token_ms,
        "pending_writes": outcome.pending_writes,
        "tool_calls": [call["name"] for call in tool_calls],
        "model": model_name,
        "prompt_version": prompt_version,
    })


def _model_iterations(
    ctx: ToolContext,
    *,
    messages: list[dict[str, Any]],
    envelopes: list[dict[str, Any]],
    tool_calls: list[dict[str, Any]],
    pending_writes: list[dict[str, Any]],
    seen_calls: dict[str, Envelope],
    deadline: float,
) -> Iterator[Event]:
    """The model/tool cycle. Mutates the lists it is given and reports progress
    through a final `delta_state` event, because a generator cannot return a value
    to its consumer in a way the caller can read mid-stream."""
    iterations = 0
    tokens_in = tokens_out = 0
    first_token_ms: Optional[int] = None
    model_name = ""
    answer = ""
    truncated = False
    degraded = False
    started = time.monotonic()

    while iterations < settings.max_tool_iterations:
        if time.monotonic() > deadline:
            truncated = True
            break
        iterations += 1
        try:
            result = llm.complete(
                messages=messages, tools=registry.openai_tools(), tier="main",
                temperature=0.2, max_tokens=1000,
                # The turn deadline governs; a second hardcoded cap here silently
                # overrode TURN_TIMEOUT_SECONDS and killed slow-but-healthy calls.
                # client.complete still bounds each attempt via TIER_TIMEOUT.
                timeout=max(5.0, deadline - time.monotonic()),
            )
        except llm.ModelUnavailable as exc:
            log.warning("model unavailable, degrading: %s", exc)
            degraded = True
            truncated = True
            break

        tokens_in += result.input_tokens
        tokens_out += result.output_tokens
        model_name = result.model or model_name
        if first_token_ms is None:
            first_token_ms = int((time.monotonic() - started) * 1000)

        yield Event("model", {
            "iteration": iterations, "model": result.model,
            "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
            "latency_ms": result.latency_ms, "finish_reason": result.finish_reason,
            "tool_calls": [call["name"] for call in result.tool_calls],
        })

        calls = list(result.tool_calls)
        content = result.content or ""
        if not calls:
            recovered = textcalls.extract_calls(content, registry.names())
            if recovered:
                # The model wrote its tool call as text (some relay routes do
                # this): recover it into a real call instead of showing markup.
                calls = recovered
                content = textcalls.sanitize(content)
        if not calls:
            answer = textcalls.sanitize(content).strip()
            if not answer and result.finish_reason == "tool_calls":
                truncated = True
            break

        messages.append({
            "role": "assistant",
            "content": content,
            "tool_calls": [
                {"id": call["id"], "type": "function",
                 "function": {"name": call["name"], "arguments": call["arguments"]}}
                for call in calls
            ],
        })

        for call in calls:
            name = call["name"]
            raw_arguments = call["arguments"]
            dedupe_key = f"{name}:{_canonical(raw_arguments)}"
            duplicate = dedupe_key in seen_calls

            if duplicate:
                envelope = seen_calls[dedupe_key]
                payload: dict[str, Any] = {
                    "status": envelope.status.value,
                    "error": DUPLICATE_HINT,
                    "meta": {"duplicate_call": True, "tool": name},
                }
            else:
                envelope = registry.execute(name, raw_arguments, ctx)
                seen_calls[dedupe_key] = envelope
                payload = envelope.to_dict()

            parsed_arguments = _safe_json(raw_arguments)
            envelopes.append(payload)
            tool_calls.append({
                "name": name, "arguments": parsed_arguments,
                "status": envelope.status.value, "duplicate": duplicate,
            })
            yield Event("tool", {
                "name": name, "status": envelope.status.value,
                "arguments": parsed_arguments,
                "summary": _envelope_summary(envelope),
                "duplicate": duplicate,
                "writes": bool((envelope.meta or {}).get("writes")),
                "duration_ms": (envelope.meta or {}).get("duration_ms"),
            })

            pending_write = _pending_write(envelope)
            if pending_write is not None and not duplicate:
                arguments = dict(parsed_arguments) if isinstance(parsed_arguments, dict) else {}
                pending_writes.append({**pending_write, "arguments": arguments})
                confirm_store.remember_call(
                    ctx.user_id, pending_write["confirm_token"], name, arguments
                )
                yield Event("confirm", {
                    "tool": pending_write["tool"],
                    "confirm_token": pending_write["confirm_token"],
                    "diff": pending_write.get("diff"),
                    "idempotency_key": pending_write.get("idempotency_key"),
                })

            hint = _meta_hint(envelope)
            messages.append({
                "role": "tool", "tool_call_id": call["id"],
                "content": json.dumps(payload, ensure_ascii=False, default=str)
                + (f"\n\n[system note] {hint}" if hint else ""),
            })
    else:
        truncated = True

    yield Event("delta_state", {
        "iterations": iterations, "input_tokens": tokens_in, "output_tokens": tokens_out,
        "first_token_ms": first_token_ms, "model": model_name, "truncated": truncated,
        "answer": answer, "degraded": degraded,
    })


def _safe_json(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"_raw": raw}


def _pending_write(envelope: Envelope) -> Optional[dict[str, Any]]:
    if not isinstance(envelope.data, dict):
        return None
    candidate = envelope.data.get("pending_write")
    return candidate if isinstance(candidate, dict) and candidate.get("confirm_token") else None


def _meta_hint(envelope: Envelope) -> Optional[str]:
    meta = envelope.meta or {}
    if meta.get("offer_affordability_check") and meta.get("affordability_hint"):
        return str(meta["affordability_hint"])
    if meta.get("confirm_hint"):
        return str(meta["confirm_hint"])
    if meta.get("system_note"):
        return str(meta["system_note"])
    return None


def _partial_answer(envelopes: list[dict[str, Any]], truncated: bool) -> str:
    reason = (
        "I reached the limit on how many steps I can take in one turn"
        if truncated else "I did not produce an answer"
    )
    if not envelopes:
        return f"{reason}, and I have no result to show you. Please try rephrasing."
    names = ", ".join(
        str((item.get("meta") or {}).get("tool", "?")) for item in envelopes
    )
    return (
        f"{reason}. Here is what I did retrieve, uninterpreted: {names}. "
        "The Dashboard and Forecast screens show the same figures directly from "
        "your ledger."
    )


def _persist(ctx: ToolContext, *, text: str, outcome: TurnOutcome) -> Optional[int]:
    """Append the user turn and the assistant turn. Messages are append-only."""
    scoped = ctx.scoped
    session_id = ctx.session_id
    if session_id is None:
        row = scoped.chat_sessions.start(title=text[:80])
        session_id = row.id
        ctx.session_id = session_id

    from app.data.models import MessageRole

    # user_id is never passed: MessageRepo is scoped to the authenticated user and
    # injects it itself, so a caller cannot write into someone else's thread (I4).
    scoped.messages.add(
        session_id=session_id, role=MessageRole.user, content=text,
        trace_id=outcome.trace_id,
    )
    message = scoped.messages.add(
        session_id=session_id, role=MessageRole.assistant,
        content=outcome.answer, tool_calls=outcome.tool_calls,
        tool_envelopes=outcome.envelopes, prompt_version=outcome.prompt_version,
        model=outcome.model or None, input_tokens=outcome.input_tokens,
        output_tokens=outcome.output_tokens, latency_ms=outcome.latency_ms,
        first_token_ms=outcome.first_token_ms, trace_id=outcome.trace_id,
    )
    scoped.commit()
    return message.id


def run_turn(ctx: ToolContext, *, text: str, history: Sequence[Any] = (),
             untrusted: Optional[dict[str, str]] = None) -> TurnOutcome:
    """Non-streaming entry point used by the evaluation harness and tests."""
    outcome: Optional[TurnOutcome] = None
    for event in stream_turn(ctx, text=text, history=history, untrusted=untrusted):
        if event.event == "done":
            outcome = _outcome_from_done(event.data)
    if outcome is None:
        raise RuntimeError("the agent loop ended without a done event")
    return outcome


def _outcome_from_done(data: dict[str, Any]) -> TurnOutcome:
    return TurnOutcome(
        answer=data.get("answer", ""), trace_id=data.get("trace_id", ""),
        envelopes=[], pending_writes=data.get("pending_writes", []),
        tool_calls=[{"name": name} for name in data.get("tool_calls", [])],
        verifier=data.get("verifier", {}), degraded=data.get("degraded", False),
        iterations=data.get("iterations", 0), model=data.get("model", ""),
        prompt_version=data.get("prompt_version", ""),
        input_tokens=data.get("input_tokens", 0), output_tokens=data.get("output_tokens", 0),
        latency_ms=data.get("latency_ms", 0), first_token_ms=data.get("first_token_ms"),
        truncated=False, memory=[], message_id=data.get("message_id"),
    )
