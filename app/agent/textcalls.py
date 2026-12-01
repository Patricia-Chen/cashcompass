"""Lenient recovery for tool calls the model wrote as plain text.

Some provider/model routes (observed with qwen3.8-flash via the relay on
2026-11-02) return a tool call as message text -- ``<toolcall> ... </toolcall>``
-- instead of the native tool_calls channel, and later turns then imitate that
pattern from the session history.  Rather than show markup to the user, the
loop recovers what it can: parseable blocks become real calls, and everything
that looks like tool markup is stripped from user-visible text (NFR-19).
"""
from __future__ import annotations

import json
import re
from typing import Any

# Observed spellings: <toolcall>, <tool_call>, <tool-call> (2026-11-02, live).
_BLOCK_RE = re.compile(r"<tool[\-_]?call\b[^>]*>(.*?)</tool[\-_]?call\s*>", re.IGNORECASE | re.DOTALL)
_STRAY_RE = re.compile(r"</?tool[\-_]?call\b[^>]*>", re.IGNORECASE)
_FUNC_RE = re.compile(r"<function\s*=\s*([A-Za-z0-9_.-]+)\s*>(.*)", re.IGNORECASE | re.DOTALL)
_RESULTS_RE = re.compile(r"\[tool results from that turn\]", re.IGNORECASE)


def _normalise(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _resolve(name: str, known: list[str]) -> str | None:
    target = _normalise(name)
    for candidate in known:
        if _normalise(candidate) == target:
            return candidate
    return None


def _bracket_span(text: str, start: int) -> int:
    """End offset (exclusive, relative to start) of the bracketed blob at start."""
    open_ch = text[start]
    close_ch = "}" if open_ch == "{" else "]"
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i + 1 - start
    return len(text) - start


def _try_json(text: str) -> Any:
    text = text.strip()
    if not text or text[0] not in "[{":
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _json_blob(text: str) -> Any:
    match = re.search(r"[{\[]", text)
    if not match:
        return None
    span = _bracket_span(text, match.start())
    return _try_json(text[match.start():match.start() + span])


def extract_calls(content: str, known: list[str]) -> list[dict[str, Any]]:
    """Text-format tool calls -> native-shaped calls; unknown names dropped."""
    calls: list[dict[str, Any]] = []
    for index, block in enumerate(_BLOCK_RE.finditer(content)):
        inner = block.group(1).strip()
        name: str | None = None
        arguments: Any = {}
        parsed = _try_json(inner)
        if isinstance(parsed, dict):
            raw_name = parsed.get("toolname") or parsed.get("name") or parsed.get("function")
            if isinstance(raw_name, str):
                name = raw_name
            raw_args = parsed.get("arguments")
            if raw_args is None or isinstance(raw_args, (dict, list, str, int, float)):
                arguments = raw_args
        func = _FUNC_RE.match(inner)
        if name is None and func:
            name = func.group(1)
            arguments = _json_blob(func.group(2)) or {}
        if name is None:
            continue
        resolved = _resolve(name, known)
        if resolved is None:
            continue
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments, ensure_ascii=False)
        calls.append({"id": f"textcall-{index}", "name": resolved, "arguments": arguments})
    return calls


def sanitize(content: str) -> str:
    """Strip tool-call markup and imitated tool-result blobs from visible text."""
    out = _BLOCK_RE.sub(" ", content)
    out = _STRAY_RE.sub(" ", out)
    while True:
        match = _RESULTS_RE.search(out)
        if not match:
            break
        tail = out[match.end():]
        stripped = tail.lstrip()
        end = match.end() + (len(tail) - len(stripped))
        if stripped[:1] in ("[", "{"):
            end += _bracket_span(stripped, 0)
        out = out[:match.start()] + " " + out[end:]
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip()
