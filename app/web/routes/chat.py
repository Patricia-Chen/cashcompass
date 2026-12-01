"""Chat, quick capture, write confirmation and undo (S2, doc 04 sections 3.1-3.2).

The conversation endpoint streams Server-Sent Events (A4). The agent loop is a
plain generator of events, so the HTTP layer only has to serialise them -- the same
loop drives the evaluation harness with no web server involved.

The session used for streaming is opened **inside** the generator, not taken from a
`yield` dependency. FastAPI closes yielded dependencies before the response body is
sent, which would pull the database session out from under a stream that is still
running.

Write confirmation posts back a token only (A8). The tool re-executes from the
payload the server stored when it issued the token, so the confirmed content cannot
be altered between the diff and the commit.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Iterator, Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from app.web.json import JsonResponse
from pydantic import BaseModel, Field

from app.agent import confirm as confirm_store
from app.agent.loop import Event, stream_turn
from app.agent.schemas import ToolContext
from app.agent.tools import registry
from app.auth.deps import CurrentUser, CsrfDep, ScopedDep
from app.config import get_settings
from app.data import undo as undo_service
from app.data.repositories import Scoped
from app.data.session import SessionFactory
from app.guards import limits
from app.web.render import render

log = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(tags=["chat"])

QUICK_ACTIONS = [
    ("Record", "spent 45 on lunch"),
    ("Can I afford…", "can I afford a HKD 4,000 flight to Tokyo in December?"),
    ("This month", "how much can I safely spend this month?"),
    ("Run out?", "when will I run out of money?"),
    ("Review", "review my last month"),
]


# ── pages ─────────────────────────────────────────────────────────────────
@router.get("/chat", response_class=HTMLResponse)
def chat_page(request: Request, user: CurrentUser, scoped: ScopedDep) -> Any:
    chat = scoped.chat_sessions.latest()
    sessions = scoped.chat_sessions.list(limit=20)
    messages = scoped.messages.for_session(chat.id, limit=60) if chat else []
    return render(
        request, "chat.html", active="chat", scoped=scoped,
        chat=chat, sessions=sessions, messages=_serialise_messages(messages),
        quick_actions=QUICK_ACTIONS, undoable=_undoable(scoped),
    )


@router.get("/chat/{session_id:int}", response_class=HTMLResponse)
def chat_page_for_session(
    request: Request, user: CurrentUser, scoped: ScopedDep, session_id: int
) -> Any:
    chat = scoped.chat_sessions.get(session_id)
    if chat is None:
        return RedirectResponse("/chat", status_code=303)
    return render(
        request, "chat.html", active="chat", scoped=scoped, chat=chat,
        sessions=scoped.chat_sessions.list(limit=20),
        messages=_serialise_messages(scoped.messages.for_session(chat.id, limit=60)),
        quick_actions=QUICK_ACTIONS, undoable=_undoable(scoped),
    )


@router.post("/chat/sessions")
def new_session(request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep) -> Any:
    scoped.chat_sessions.start()
    scoped.commit()
    return RedirectResponse("/chat", status_code=303)


def _serialise_messages(rows: Any) -> list[dict[str, Any]]:
    """Message rows to template-ready dicts. Envelopes are already JSON-safe."""
    out: list[dict[str, Any]] = []
    for row in rows:
        out.append({
            "id": row.id,
            "role": row.role.value if hasattr(row.role, "value") else str(row.role),
            "content": row.content,
            "created_at": row.created_at,
            "tool_calls": row.tool_calls or [],
            "degraded": bool(row.model in (None, "")),
            "feedback_score": row.feedback_score,
        })
    return out


def _undoable(scoped: Scoped) -> list[dict[str, Any]]:
    try:
        return [
            {
                "audit_id": entry.id, "action": entry.action,
                "entity_type": entry.entity_type, "entity_id": entry.entity_id,
                "created_at": entry.created_at,
                "reversible_until": entry.reversible_until,
                "label": (entry.after_image or {}).get("merchant")
                or (entry.after_image or {}).get("name")
                or entry.entity_type,
            }
            for entry in undo_service.reversible(scoped.db, scoped.user_id, limit=8)
        ]
    except Exception:  # noqa: BLE001 - the undo tray must never break the page
        log.exception("could not list undoable operations")
        return []


# ── turn transport (SSE events; the answer arrives complete, no token streaming) ──
def _sse(events: Iterator[Event]) -> Iterator[str]:
    for event in events:
        payload = json.dumps(event.data, ensure_ascii=False, default=str)
        yield f"event: {event.event}\ndata: {payload}\n\n"


def _turn_events(user_id: int, text: str, session_id: Optional[int]) -> Iterator[Event]:
    with SessionFactory() as db:
        scoped = Scoped(db, user_id)
        try:
            chat = scoped.chat_sessions.get(session_id) if session_id else None
            if chat is None:
                chat = scoped.chat_sessions.latest() or scoped.chat_sessions.start(title=text[:80])
                db.flush()
            history = scoped.messages.for_session(chat.id, limit=40)
            ctx = ToolContext(scoped, user_id=user_id, session_id=chat.id)
            yield Event("session", {"session_id": chat.id})
            for event in stream_turn(ctx, text=text, history=history):
                yield event
        except Exception as exc:  # noqa: BLE001 - a broken stream must still say why
            db.rollback()
            log.exception("turn failed for user %s", user_id)
            yield Event("error", {
                "code": "turn_failed",
                "message": f"The turn failed: {type(exc).__name__}. Nothing was written.",
            })


@router.post("/chat/messages")
def post_message(
    request: Request, user: CurrentUser, _csrf: CsrfDep, text: str = Form(min_length=1, max_length=4000),
    session_id: Optional[int] = Form(default=None),
) -> Any:
    client_ip = request.client.host if request.client else "unknown"
    limit = limits.check_rate_limit(
        user_id=user.id, ip=client_ip, bucket="model",
        limit=limits.MODEL_LIMIT, window=60,
    )
    if not limit.allowed:
        return JsonResponse(
            {"error": "rate_limited", "retry_after_seconds": limit.retry_after_seconds},
            status_code=429,
        )
    headers = {
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    return StreamingResponse(
        _sse(_turn_events(user.id, text.strip(), session_id)),
        media_type="text/event-stream", headers=headers,
    )


class ConfirmRequest(BaseModel):
    confirm_token: str = Field(min_length=8, max_length=128)


@router.post("/chat/confirm")
def confirm_write(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    body: ConfirmRequest,
) -> Any:
    """Re-run the write tool with the server-stored arguments plus the token."""
    pending = confirm_store.peek(user.id, body.confirm_token)
    if pending is None:
        return JsonResponse(
            {"ok": False, "error": "That confirmation has expired or was already used."},
            status_code=410,
        )
    remembered = confirm_store.recall_call(user.id, body.confirm_token)
    arguments: dict[str, Any] = dict(remembered[1]) if remembered else {}
    arguments["confirm_token"] = body.confirm_token

    ctx = ToolContext(scoped, user_id=user.id, session_id=None)
    envelope = registry.execute(pending.tool, arguments, ctx)
    payload = envelope.to_dict()
    return JsonResponse({
        "ok": envelope.status.value == "ok" and bool((envelope.meta or {}).get("committed")),
        "tool": pending.tool,
        "status": envelope.status.value,
        "diff": pending.diff,
        "result": payload.get("data"),
        "error": payload.get("error"),
        "meta": payload.get("meta"),
        "undoable": _undoable(scoped),
    })


@router.post("/chat/confirm/cancel")
def cancel_write(request: Request, user: CurrentUser, _csrf: CsrfDep,
                 body: ConfirmRequest) -> Any:
    """Discard a pending write. The token is single-use, so consuming it here
    makes the confirmation impossible to replay later."""
    consumed = confirm_store.consume(user.id, body.confirm_token)
    return JsonResponse({"ok": True, "cancelled": consumed is not None})


class FeedbackRequest(BaseModel):
    message_id: int = Field(gt=0)
    score: int = Field(ge=-1, le=1)
    text: Optional[str] = Field(default=None, max_length=2000)


@router.post("/chat/feedback")
def feedback(request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
             body: FeedbackRequest) -> Any:
    row = scoped.messages.get(body.message_id)
    if row is None:
        return JsonResponse({"ok": False, "error": "no such message"}, status_code=404)
    row.feedback_score = body.score
    row.feedback_text = body.text
    scoped.commit()
    return JsonResponse({"ok": True, "message_id": row.id, "score": body.score})


# ── global quick capture [D11] ────────────────────────────────────────────
@router.post("/capture/quick")
def quick_capture(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    text: str = Form(min_length=1, max_length=2000),
) -> Any:
    """The persistent quick-capture box on every screen. It goes through the same
    parse tool the agent uses, so quick capture and conversation cannot disagree
    about what a sentence means."""
    client_ip = request.client.host if request.client else "unknown"
    limit = limits.check_rate_limit(
        user_id=user.id, ip=client_ip, bucket="mutating",
        limit=limits.MUTATING_LIMIT, window=60,
    )
    if not limit.allowed:
        return JsonResponse({"error": "rate_limited"}, status_code=429)

    ctx = ToolContext(scoped, user_id=user.id, session_id=None)
    parsed = registry.execute("parse_natural_transaction", {"text": text.strip()}, ctx)
    if parsed.status.value != "ok":
        return JsonResponse({
            "ok": False, "status": parsed.status.value, "error": parsed.error,
            "needs_clarification": (parsed.meta or {}).get("needs_clarification", []),
            "draft": (parsed.meta or {}).get("draft"),
        }, status_code=422)

    draft = (parsed.data or {}).get("draft") or {}
    write = registry.execute("record_transaction", {"draft": draft}, ctx)
    pending_write = (write.data or {}).get("pending_write") if isinstance(write.data, dict) else None
    if pending_write is None:
        return JsonResponse({
            "ok": False, "status": write.status.value, "error": write.error,
        }, status_code=422)
    confirm_store.remember_call(
        user.id, pending_write["confirm_token"], "record_transaction", {"draft": draft}
    )
    return JsonResponse({
        "ok": True, "status": "needs_confirmation",
        "confirm_token": pending_write["confirm_token"],
        "diff": pending_write["diff"],
        "categorisation": (parsed.data or {}).get("categorisation"),
        "field_confidence": (parsed.data or {}).get("field_confidence"),
    })


# ── undo (A9, NFR-16) ─────────────────────────────────────────────────────
@router.post("/undo/{audit_id:int}")
def undo_write(request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
               audit_id: int) -> Any:
    limit = limits.check_rate_limit(
        user_id=user.id, ip=request.client.host if request.client else "unknown",
        bucket="mutating", limit=limits.MUTATING_LIMIT, window=60,
    )
    if not limit.allowed:
        return JsonResponse({"error": "rate_limited"}, status_code=429)
    try:
        report = undo_service.undo(scoped.db, user.id, audit_id)
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status_code=409)
    scoped.commit()
    return JsonResponse({"ok": True, **report, "undoable": _undoable(scoped)})
