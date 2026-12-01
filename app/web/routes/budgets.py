"""Budgets (S6). [D2]: one monthly total in HKD, no rollover, no envelopes."""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.auth.deps import CurrentUser, CsrfDep, ScopedDep
from app.engines.money import add_months, money
from app.web import viewmodels
from app.web.render import render
from app.web.routes._forms import amount, error_redirect, limited, month

router = APIRouter(prefix="/budgets", tags=["budgets"])


@router.get("", response_class=HTMLResponse)
def budgets_page(
    request: Request, user: CurrentUser, scoped: ScopedDep,
    month_param: Optional[str] = Query(default=None, alias="month"),
    error: Optional[str] = Query(default=None),
) -> Any:
    target = month(month_param)
    current = viewmodels.month_view(scoped, month=target)
    history: list[dict[str, Any]] = []
    for offset in range(0, 12):
        cursor = add_months(target, -offset)
        row = scoped.budgets.for_month(cursor)
        view = viewmodels.month_view(scoped, month=cursor)
        history.append({
            "month": cursor, "label": cursor.strftime("%B %Y"),
            "amount": money(Decimal(str(row.amount_hkd))) if row else None,
            "amount_display": view["budget_display"],
            "spent": view["spent"], "spent_display": view["spent_display"],
            "used_percent": view["used_percent"],
            "is_current": cursor == target,
        })
    return render(
        request, "budgets.html", active="budgets", scoped=scoped,
        month=current, history=history, safe=viewmodels.safe_to_spend_view(scoped),
        month_param=target.strftime("%Y-%m"), error=error,
    )


@router.post("")
def set_budget(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    amount_hkd: str = Form(min_length=1, max_length=20),
    period_month: Optional[str] = Form(default=None),
) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    value = amount(amount_hkd)
    if value is None or value <= 0:
        return RedirectResponse(
            error_redirect("/budgets", "Budget must be a positive number."), status_code=303
        )
    scoped.budgets.set_amount(month(period_month), value)
    scoped.commit()
    return RedirectResponse("/budgets", status_code=303)