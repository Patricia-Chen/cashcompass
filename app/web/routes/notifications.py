"""Notifications (S10) and the user's own alert settings.

Nothing is ever sent anywhere (invariant I5, [D12]): scheduled jobs and alert
evaluation write rows, and the user sees them on next arrival. This module is the
inbox for those rows plus the switches that decide whether they get written.

All three event alerts default to disabled [D5]; toggling one is the user's own
setting, so it needs no confirmation beyond CSRF.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from app.web.json import JsonResponse

from app.auth.deps import CurrentUser, CsrfDep, ScopedDep
from app.data.models import AlertType
from app.web.render import render

router = APIRouter(prefix="/notifications", tags=["notifications"])

ALERT_COPY = {
    AlertType.budget_threshold: (
        "Budget threshold",
        "Tell me when this month's spending reaches a percentage of my budget.",
    ),
    AlertType.shortfall_7d: (
        "Projected shortfall",
        "Tell me when the projection shows my balance falling below my safety buffer.",
    ),
    AlertType.unusual_transaction: (
        "Unusual transaction",
        "Tell me about a possible duplicate charge or an unusually large amount.",
    ),
}


@router.get("", response_class=HTMLResponse)
def inbox(
    request: Request, user: CurrentUser, scoped: ScopedDep,
    unread_only: bool = Query(default=False),
) -> Any:
    rules = {rule.type: rule for rule in scoped.alert_rules.ensure_defaults()}
    return render(
        request, "notifications.html", active="notifications", scoped=scoped,
        items=scoped.notifications.list(unread_only=unread_only, limit=100),
        unread_only=unread_only,
        alert_types=[
            {"type": kind.value, "label": copy[0], "description": copy[1],
             "enabled": rules[kind].enabled if kind in rules else False,
             "threshold_percent": rules[kind].threshold_percent if kind in rules else None,
             "horizon_days": rules[kind].horizon_days if kind in rules else 7,
             "cooldown_hours": rules[kind].cooldown_hours if kind in rules else 24}
            for kind, copy in ALERT_COPY.items()
        ],
        quiet_hours_start=user.quiet_hours_start.strftime("%H:%M") if user.quiet_hours_start else "",
        quiet_hours_end=user.quiet_hours_end.strftime("%H:%M") if user.quiet_hours_end else "",
    )


@router.post("/read")
def mark_read(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    notification_id: Optional[int] = Form(default=None),
) -> Any:
    scoped.notifications.mark_read(notification_id)
    scoped.commit()
    if request.headers.get("HX-Request"):
        return JsonResponse({"ok": True, "unread": scoped.notifications.unread_count()})
    return RedirectResponse("/notifications", status_code=303)


@router.post("/alerts")
def toggle_alert(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    alert_type: str = Form(min_length=3, max_length=40),
    enabled: Optional[str] = Form(default=None),
    threshold_percent: Optional[int] = Form(default=None, ge=1, le=1000),
    horizon_days: Optional[int] = Form(default=None, ge=1, le=90),
    cooldown_hours: Optional[int] = Form(default=None, ge=1, le=168),
) -> Any:
    try:
        kind = AlertType(alert_type)
    except ValueError:
        return JsonResponse({"ok": False, "error": "unknown alert type"}, status_code=422)
    scoped.alert_rules.ensure_defaults()
    rule = scoped.alert_rules.set_enabled(kind, enabled == "on")
    if threshold_percent is not None:
        rule.threshold_percent = threshold_percent
    if horizon_days is not None:
        rule.horizon_days = horizon_days
    if cooldown_hours is not None:
        rule.cooldown_hours = cooldown_hours
    scoped.db.flush()
    scoped.commit()
    if request.headers.get("HX-Request"):
        return JsonResponse({"ok": True, "type": kind.value, "enabled": rule.enabled})
    return RedirectResponse("/notifications", status_code=303)