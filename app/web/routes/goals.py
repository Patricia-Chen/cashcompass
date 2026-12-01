"""Goals (S7).

A goal is created from a target and a deadline; the recommended monthly
contribution is computed by `app/engines/goals.py` and stored on the row, so the
Goals screen, the `manage_goal` tool and the affordability engine all quote the
same figure. Contributions recompute it, because what is left has changed.
"""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from app.web.json import JsonResponse

from app import clock
from app.auth.deps import CurrentUser, CsrfDep, ScopedDep
from app.data.models import GoalStatus
from app.engines import goals as goals_engine
from app.engines.money import money
from app.web import viewmodels
from app.web.render import render
from app.web.routes._forms import amount, error_redirect, future_date, limited

log = logging.getLogger(__name__)
router = APIRouter(prefix="/goals", tags=["goals"])


@router.get("", response_class=HTMLResponse)
def goals_page(request: Request, user: CurrentUser, scoped: ScopedDep,
               error: Optional[str] = None) -> Any:
    every = scoped.goals.all()
    return render(
        request, "goals.html", active="goals", scoped=scoped,
        goals=viewmodels.goals_view(scoped),
        archived=[goal for goal in every if goal.status is not GoalStatus.active],
        safe=viewmodels.safe_to_spend_view(scoped),
        today=clock.today(), error=error,
    )


@router.post("")
def create_goal(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    name: str = Form(min_length=1, max_length=160),
    target_amount_hkd: str = Form(min_length=1, max_length=20),
    deadline: str = Form(min_length=10, max_length=10),
    priority: int = Form(default=100, ge=1, le=1000),
) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    target = amount(target_amount_hkd)
    if target is None or target <= 0:
        return RedirectResponse(
            error_redirect("/goals", "Target must be a positive number."), status_code=303)
    due = future_date(deadline)
    if due is None:
        return RedirectResponse(error_redirect("/goals", "Deadline must be a date."), status_code=303)
    if due <= clock.today():
        return RedirectResponse(
            error_redirect("/goals", "Deadline must be in the future."), status_code=303)

    scoped.goals.create(
        name=name.strip(), target_amount_hkd=target, saved_amount_hkd=money(0),
        deadline=due, priority=priority, status=GoalStatus.active,
        suggested_monthly_hkd=goals_engine.suggested_monthly(
            target, money(0), due, today=clock.today()),
        actor="user",
    )
    scoped.commit()
    log.info("goal created user=%s target=%s deadline=%s", user.id, target, due)
    return RedirectResponse("/goals", status_code=303)


@router.post("/{goal_id:int}/contribute")
def contribute(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep, goal_id: int,
    amount_hkd: str = Form(min_length=1, max_length=20),
    contributed_on: Optional[str] = Form(default=None),
) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    value = amount(amount_hkd)
    if value is None or value <= 0:
        return RedirectResponse(
            error_redirect("/goals", "Contribution must be positive."), status_code=303)
    if scoped.goals.get(goal_id) is None:
        return JsonResponse({"ok": False, "error": "no such goal"}, status_code=404)
    on = future_date(contributed_on) or clock.today()

    scoped.goals.contribute(goal_id, value, on)
    goal = scoped.goals.require(goal_id)
    if goal.status is GoalStatus.active and goal.deadline > clock.today():
        goal.suggested_monthly_hkd = goals_engine.suggested_monthly(
            Decimal(str(goal.target_amount_hkd)), Decimal(str(goal.saved_amount_hkd)),
            goal.deadline, today=clock.today(),
        )
    scoped.commit()
    return RedirectResponse("/goals", status_code=303)


@router.post("/{goal_id:int}/status")
def change_status(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep, goal_id: int,
    status: str = Form(min_length=4, max_length=20),
) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    goal = scoped.goals.get(goal_id)
    if goal is None:
        return JsonResponse({"ok": False, "error": "no such goal"}, status_code=404)
    try:
        goal.status = GoalStatus(status)
    except ValueError:
        return RedirectResponse(error_redirect("/goals", "Unknown goal status."), status_code=303)
    scoped.db.flush()
    scoped.commit()
    return RedirectResponse("/goals", status_code=303)
