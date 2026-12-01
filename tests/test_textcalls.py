"""Regression: text-format tool calls are recovered, never shown (2026-11-02)."""
from __future__ import annotations

from types import SimpleNamespace

from app.agent import context as context_builder
from app.agent import textcalls

KNOWN = ["get_budget_status", "record_transaction"]

JSON_FORM = '<toolcall> {"toolname": "getbudgetstatus", "arguments": {}} </toolcall>'
FUNC_FORM = '<toolcall> <function=get_budget_status> {"month": "2026-11"} </function> </toolcall>'
IMITATED = (
    JSON_FORM
    + ' [tool results from that turn] [{"data": {"month": "2026-11-01"}}] '
    + "Your balance is HKD 6,987.66."
)


UNDERSCORE_FORM = '<tool_call>\n{"name": "get_budget_status", "arguments": {}}\n</tool_call>'


def test_json_form_resolves_despite_missing_separators():
    calls = textcalls.extract_calls(JSON_FORM, KNOWN)
    assert [c["name"] for c in calls] == ["get_budget_status"]
    assert calls[0]["arguments"] == "{}"


def test_underscore_tag_with_json_body():
    calls = textcalls.extract_calls(UNDERSCORE_FORM, KNOWN)
    assert [c["name"] for c in calls] == ["get_budget_status"]
    assert calls[0]["arguments"] == "{}"
    assert textcalls.sanitize(UNDERSCORE_FORM + " Your balance is HKD 6,987.66.") == (
        "Your balance is HKD 6,987.66.")


def test_function_form_keeps_arguments():
    calls = textcalls.extract_calls(FUNC_FORM, KNOWN)
    assert [c["name"] for c in calls] == ["get_budget_status"]
    assert '"month": "2026-11"' in calls[0]["arguments"]


def test_unknown_tool_names_are_dropped():
    assert textcalls.extract_calls('<toolcall> {"toolname": "nosuch"} </toolcall>', KNOWN) == []


def test_sanitize_removes_markup_and_imitated_results():
    assert textcalls.sanitize(IMITATED) == "Your balance is HKD 6,987.66."


def test_sanitize_leaves_clean_answers_untouched():
    clean = "Safe to spend: HKD 12,582.00 — nothing is over-committed."
    assert textcalls.sanitize(clean) == clean


def test_history_replay_never_carries_markup():
    row = SimpleNamespace(role="assistant", content=IMITATED, tool_envelopes=None)
    messages = context_builder.history_messages([row])
    assert messages == [] or all("<toolcall" not in m["content"] for m in messages)
    row2 = SimpleNamespace(role="assistant", content=IMITATED, tool_envelopes=[])
    for message in context_builder.history_messages([row2]):
        assert "[tool results from that turn]" not in message["content"]


def test_history_replay_puts_tool_echoes_in_a_system_reference():
    row = SimpleNamespace(
        role="assistant", content="Your balance is HKD 6,987.66.",
        tool_envelopes=[{"data": {"month": "2026-11-01"}}],
    )
    messages = context_builder.history_messages([row])
    assert messages[0] == {"role": "assistant", "content": "Your balance is HKD 6,987.66."}
    assert messages[1]["role"] == "system"
    assert messages[1]["content"].startswith("[reference]")
    assert "2026-11-01" in messages[1]["content"]


def test_history_replay_gives_an_empty_prose_turn_a_placeholder():
    row = SimpleNamespace(role="assistant", content="", tool_envelopes=[{"data": {"x": 1}}])
    messages = context_builder.history_messages([row])
    assert messages[0]["role"] == "assistant"
    assert messages[0]["content"].startswith("(answered from")
    assert messages[1]["role"] == "system"
