"""ToolArgs tolerates a structured argument sent as a JSON *string*.

Regression guard. qwen3.8-max (and a few other function-calling models)
sometimes serialise a nested tool argument as a JSON string instead of an
object, e.g. ``record_transaction(draft="{...}")`` rather than ``draft={...}``.
Pydantic used to reject that with "Input should be a valid dictionary", so the
write silently failed and the agent told the user the draft was never saved.
The base ``ToolArgs`` now decodes a JSON object/array back into the field -- but
only for fields that genuinely expect a model/dict/list, and only when the text
parses, so real string fields and malformed input behave exactly as before.
"""
from __future__ import annotations

import json

import pytest
from pydantic import Field

from app.agent.schemas import ToolArgs
from app.agent.tools.ledger import DraftModel, RecordArgs, UpdateArgs


class _Nested(ToolArgs):
    flag: bool = False
    items: list[int] = Field(default_factory=list)


class _Outer(ToolArgs):
    nested: _Nested
    optional_nested: _Nested | None = None
    label: str = ""


def test_string_object_is_decoded_into_a_nested_model() -> None:
    outer = _Outer.model_validate(
        {"nested": json.dumps({"flag": True, "items": [1, 2]}), "label": "x"}
    )
    assert isinstance(outer.nested, _Nested)
    assert outer.nested.flag is True
    assert outer.nested.items == [1, 2]
    assert outer.label == "x"


def test_optional_nested_field_is_decoded_too() -> None:
    outer = _Outer.model_validate(
        {"nested": {"flag": False}, "optional_nested": json.dumps({"flag": True})}
    )
    assert outer.optional_nested is not None
    assert outer.optional_nested.flag is True


def test_plain_string_field_is_never_coerced() -> None:
    outer = _Outer.model_validate(
        {"nested": {"flag": False}, "label": '{"not":"parsed"}'}
    )
    assert outer.label == '{"not":"parsed"}'


def test_unparseable_structured_string_still_raises() -> None:
    with pytest.raises(Exception):
        _Outer.model_validate({"nested": "{not json"})


def test_record_transaction_accepts_draft_as_json_string() -> None:
    draft = {
        "direction": "expense", "amount": "45.00", "currency": "HKD",
        "occurred_on": "2026-10-13", "merchant": "Canteen", "note": "lunch",
        "source": "nl", "category_id": 7, "category_name": "Dining",
        "auto_confidence": "0.950", "provisional": False,
    }
    args = RecordArgs.model_validate({"draft": json.dumps(draft)})
    assert isinstance(args.draft, DraftModel)
    assert args.draft.merchant == "Canteen"
    assert str(args.draft.amount) == "45.00"


def test_update_transaction_accepts_patch_as_json_string() -> None:
    args = UpdateArgs.model_validate(
        {"transaction_id": 3, "patch": json.dumps({"amount": "12.50"})}
    )
    assert args.patch == {"amount": "12.50"}
