"""Root, onboarding and the reports screen (S9).

Onboarding exists because a brand-new account has no income schedule and no
recurring obligations, which means safe-to-spend and the projection both return
`insufficient_data`. That is the correct answer, but it is a dead end for a first
run, so one short form collects the four facts the engines need. The demo accounts
are populated by the persona generator instead and skip straight through.
"""
from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import clock
from app.auth.deps import CurrentUser, CsrfDep, ScopedDep
from app.data.models import Frequency
from app.web import viewmodels
from app.web.render import render

log = logging.getLogger(__name__)
router = APIRouter(tags=["pages"])


@router.get("/")
def root(request: Request) -> Any:
    return RedirectResponse("/dashboard", status_code=303)


@router.get("/onboarding", response_class=HTMLResponse)
def onboarding(request: Request, user: CurrentUser, scoped: ScopedDep) -> Any:
    needs_setup = not scoped.income_sources.all()
    if not needs_setup:
        return RedirectResponse("/dashboard", status_code=303)
    return render(
        request, "onboarding.html", active="", scoped=scoped,
        frequencies=[item.value for item in Frequency],
        accounts=scoped.accounts.all(),
    )


@router.post("/onboarding")
def onboarding_submit(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    income_name: str = Form(default="Monthly stipend", max_length=120),
    income_amount: str = Form(min_length=1, max_length=20),
    income_currency: str = Form(default="HKD", max_length=3),
    payday: int = Form(default=1, ge=1, le=28),
    rent_amount: Optional[str] = Form(default=None, max_length=20),
    rent_day: int = Form(default=1, ge=1, le=28),
    monthly_budget: Optional[str] = Form(default=None, max_length=20),
    safety_buffer: Optional[str] = Form(default=None, max_length=20),
) -> Any:
    errors: list[str] = []
    income = _decimal(income_amount, "income amount", errors)
    rent = _decimal(rent_amount, "rent amount", errors) if rent_amount else None
    budget = _decimal(monthly_budget, "monthly budget", errors) if monthly_budget else None
    buffer = _decimal(safety_buffer, "safety buffer", errors) if safety_buffer else None
    if errors:
        return render(
            request, "onboarding.html", active="", scoped=scoped, error="; ".join(errors),
            frequencies=[item.value for item in Frequency], accounts=scoped.accounts.all(),
        )

    currency = (income_currency or "HKD").strip().upper()
    if currency not in {"HKD", "CNY", "USD"}:
        currency = "HKD"

    scoped.income_sources.create(
        name=income_name.strip() or "Income", amount=income, currency=currency,
        frequency=Frequency.monthly, expected_day=payday, active=True, actor="user",
    )
    if rent is not None and rent > 0:
        scoped.recurring.create(
            label="Rent", amount=rent, currency="HKD", frequency=Frequency.monthly,
            day_of_month=rent_day, is_committed=True, active=True, actor="user",
            category_id=_category_id(scoped, "Housing & Utilities"),
        )
    if budget is not None and budget > 0:
        scoped.budgets.set_amount(clock.today().replace(day=1), budget)
    if buffer is not None and buffer >= 0:
        user.safety_buffer_hkd = buffer
    scoped.commit()
    log.info("onboarding complete for user %s", user.id)
    return RedirectResponse("/dashboard", status_code=303)


@router.get("/reports", response_class=HTMLResponse)
def reports(request: Request, user: CurrentUser, scoped: ScopedDep) -> Any:
    """S9: in-application reading only. No PDF, no export, no email [D12]."""
    rows = scoped.reports.list(limit=50)
    return render(
        request, "reports.html", active="reports", scoped=scoped, reports=rows,
        generated_from="report table",
    )


def _decimal(raw: Optional[str], label: str, errors: list[str]) -> Optional[Decimal]:
    if raw is None or not raw.strip():
        return None
    try:
        value = Decimal(raw.replace(",", "").strip())
    except (InvalidOperation, ValueError):
        errors.append(f"{label} must be a number")
        return None
    if value < 0:
        errors.append(f"{label} cannot be negative")
        return None
    return value.quantize(Decimal("0.01"))


def _category_id(scoped: Any, name: str) -> Optional[int]:
    found = scoped.categories.by_name(name)
    return found.id if found else None
