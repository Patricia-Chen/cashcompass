"""The tool envelope (PRD §9.2) and tool registration.

Every tool returns `{status, data, error?, meta}` where status is one of
ok | insufficient_data | ambiguous | out_of_scope | failed. This is what lets
the agent decline cleanly instead of inventing a figure (NFR-01, §9.6 abstention).
"""
from __future__ import annotations

import json
import types
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional, Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ToolStatus(str, Enum):
    ok = "ok"
    insufficient_data = "insufficient_data"
    ambiguous = "ambiguous"
    out_of_scope = "out_of_scope"
    failed = "failed"


@dataclass(slots=True)
class Envelope:
    status: ToolStatus
    data: Any = None
    error: Optional[str] = None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"status": self.status.value, "data": self.data}
        if self.error is not None:
            out["error"] = self.error
        if self.meta:
            out["meta"] = self.meta
        return out

    @classmethod
    def ok(cls, data: Any = None, **meta: Any) -> "Envelope":
        return cls(ToolStatus.ok, data=data, meta=meta)

    @classmethod
    def insufficient(cls, message: str, **meta: Any) -> "Envelope":
        return cls(ToolStatus.insufficient_data, error=message, meta=meta)

    @classmethod
    def ambiguous(cls, message: str, **meta: Any) -> "Envelope":
        return cls(ToolStatus.ambiguous, error=message, meta=meta)

    @classmethod
    def out_of_scope(cls, message: str, **meta: Any) -> "Envelope":
        return cls(ToolStatus.out_of_scope, error=message, meta=meta)

    @classmethod
    def failed(cls, message: str, **meta: Any) -> "Envelope":
        return cls(ToolStatus.failed, error=message, meta=meta)


def _member_types(annotation: Any) -> list[Any]:
    """Flatten ``Optional[X]`` / ``Union[...]`` into its member types."""
    origin = get_origin(annotation)
    union_type = getattr(types, "UnionType", None)
    if origin is Union or (union_type is not None and origin is union_type):
        return list(get_args(annotation))
    return [annotation]


def _wants_structured(annotation: Any) -> bool:
    """True when an annotation expects a BaseModel / dict / list, not a str."""
    for member in _member_types(annotation):
        if member is type(None):
            continue
        origin = get_origin(member)
        if origin in (dict, list, set, frozenset, tuple):
            return True
        target = origin if origin is not None else member
        if isinstance(target, type) and issubclass(target, BaseModel):
            return True
    return False


class ToolArgs(BaseModel):
    """Base for every tool argument schema. Strict by design (NFR-19, §9.6):
    an unexpected field is a bug, not something to ignore."""

    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, populate_by_name=True,
    )

    @model_validator(mode="before")
    @classmethod
    def _decode_json_encoded_structures(cls, data: Any) -> Any:
        """Tolerate models that emit a structured field as a JSON *string*.

        Some function-calling models (observed with qwen3.8-max) serialise a
        nested argument -- e.g. ``draft`` (a model) or ``patch`` (a dict) -- as
        a JSON string instead of an object. Pydantic would reject that with a
        confusing "input should be a valid dictionary" error, so coerce it back
        here. Deliberately narrow: only string values for fields whose
        annotation wants a model/dict/list, and only when the text looks like a
        JSON object/array. Fields that legitimately expect ``str`` are never
        touched, and unparseable text is left for normal validation to report.
        """
        if not isinstance(data, dict):
            return data
        fields = cls.model_fields
        for key, value in list(data.items()):
            if not isinstance(value, str):
                continue
            field_info = fields.get(key)
            if field_info is None or not _wants_structured(field_info.annotation):
                continue
            stripped = value.strip()
            if not stripped or stripped[0] not in "{[":
                continue
            try:
                data[key] = json.loads(stripped)
            except (ValueError, TypeError):
                continue
        return data


class ToolSpec:
    """A registered tool: its Pydantic argument schema plus an executor."""

    def __init__(
        self,
        name: str,
        description: str,
        args_model: type[ToolArgs],
        executor: Any,
        *,
        kind: str,
        writes: bool = False,
        model_tier: str = "main",
    ) -> None:
        self.name = name
        self.description = description
        self.args_model = args_model
        self.executor = executor
        self.kind = kind
        self.writes = writes
        self.model_tier = model_tier

    def json_schema(self) -> dict[str, Any]:
        """OpenAI function-calling shape, derived from the Pydantic model so the
        schema the model sees can never drift from the validation we perform."""
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        schema.pop("$defs", None)
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": schema,
            },
        }


class ToolContext:
    """Everything a tool may touch. Deliberately narrow: a tool gets the scoped
    repositories, the authenticated user, the request metadata and the model
    client. It never gets an unscoped session (I4)."""

    def __init__(self, scoped: Any, *, user_id: int, session_id: int | None = None,
                 trace_id: str | None = None, request_id: str | None = None) -> None:
        self.scoped = scoped
        self.user_id = user_id
        self.session_id = session_id
        self.trace_id = trace_id
        self.request_id = request_id


class ToolError(RuntimeError):
    """A tool-level failure that should surface as `status: failed`."""


def money_str(value: Any) -> str:
    """Money crosses the tool boundary as a string, so no float ever reaches the
    model or the client (NFR-01, M11)."""
    from decimal import Decimal

    if isinstance(value, Decimal):
        return f"{value:.2f}"
    return str(value)
