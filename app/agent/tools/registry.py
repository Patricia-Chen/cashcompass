"""Tool registry and dispatch (PRD §9.2).

A tool is a Pydantic argument schema plus an executor returning an Envelope.
`json_schema()` is derived from the same Pydantic model that validates the call,
so the schema the model sees can never drift from the validation we perform.

The permission allowlist (L3-02) is the registry itself: a name that is not
registered cannot be called, and every executor receives a ToolContext that is
already bound to one user (I4).
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

from app.agent.schemas import Envelope, ToolArgs, ToolContext, ToolError, ToolSpec

log = logging.getLogger(__name__)

Executor = Callable[[ToolContext, ToolArgs], Envelope]

_REGISTRY: dict[str, ToolSpec] = {}


def tool(
    name: str,
    description: str,
    *,
    args: type[ToolArgs],
    kind: str,
    writes: bool = False,
    model_tier: str = "main",
) -> Callable[[Executor], Executor]:
    """Register an executor: @tool("name", "desc", args=MyArgs, kind="read").

    The same Pydantic model validates incoming arguments and generates the schema
    the model sees, so the two can never drift apart.
    """

    def wrap(fn: Executor) -> Executor:
        if name in _REGISTRY:
            raise ValueError(f"tool '{name}' is registered twice")
        _REGISTRY[name] = ToolSpec(
            name=name, description=description, args_model=args, executor=fn,
            kind=kind, writes=writes, model_tier=model_tier,
        )
        return fn

    return wrap


def get(name: str) -> ToolSpec | None:
    return _REGISTRY.get(name)


def names() -> list[str]:
    return sorted(_REGISTRY)


def specs() -> list[ToolSpec]:
    return [_REGISTRY[name] for name in sorted(_REGISTRY)]


def openai_tools() -> list[dict[str, Any]]:
    return [spec.json_schema() for spec in specs()]


def execute(name: str, raw_arguments: str | dict[str, Any] | None, ctx: ToolContext) -> Envelope:
    """Validate, run, and always return an Envelope.

    A tool that raises is a `failed` envelope, never an exception escaping into
    the loop: the agent must be able to say what went wrong (§9.6).
    """
    spec = _REGISTRY.get(name)
    if spec is None:
        # An unregistered name is either a hallucination or a stale prompt.
        return Envelope.failed(
            f"Unknown tool '{name}'.", available_tools=names()
        )

    if isinstance(raw_arguments, str):
        if not raw_arguments.strip():
            arguments: dict[str, Any] = {}
        else:
            try:
                arguments = json.loads(raw_arguments)
            except json.JSONDecodeError as exc:
                return Envelope.failed(f"Tool arguments were not valid JSON: {exc}")
    elif raw_arguments is None:
        arguments = {}
    else:
        arguments = raw_arguments

    try:
        args = spec.args_model.model_validate(arguments)
    except Exception as exc:  # pydantic.ValidationError and anything it wraps
        return Envelope.failed(
            f"Tool arguments failed validation for '{name}': {exc}",
            schema=spec.json_schema()["function"]["parameters"],
        )

    started = time.monotonic()
    try:
        envelope = spec.executor(ctx, args)
    except ToolError as exc:
        envelope = Envelope.failed(str(exc))
    except KeyError as exc:
        # Repositories raise KeyError for "not in your scope" -- a 404, not a 500.
        envelope = Envelope.insufficient(f"No such record: {exc}")
    except Exception as exc:  # noqa: BLE001 - a tool must never take down the turn
        log.exception("tool %s failed", name)
        envelope = Envelope.failed(f"Tool '{name}' failed: {type(exc).__name__}: {exc}")

    envelope.meta.setdefault("tool", name)
    envelope.meta.setdefault("kind", spec.kind)
    envelope.meta.setdefault("writes", spec.writes)
    envelope.meta.setdefault("duration_ms", int((time.monotonic() - started) * 1000))
    return envelope