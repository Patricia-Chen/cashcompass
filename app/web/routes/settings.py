"""Settings (S11): profile, accounts, income sources, recurring obligations,
the category taxonomy, learned rules and data export.

Two deliberate choices:

* Nothing here is hard-deleted. An income source that stops is closed with
  `valid_to` and `active = false`, an account is archived, a learned rule is
  revoked with a timestamp. History that fed a past projection has to stay
  readable, and PRD section 9.4 already requires that a fact tied to a closed
  context expires rather than disappearing.
* Learned rules are listed with their hit count and can be revoked individually
  (FR-10). They were only ever created after an explicit correction ([D8]), so
  this screen is the undo for that consent.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, time as dtime
from decimal import Decimal
from typing import Any, Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from app import clock
from app.web.json import JsonResponse

from app.auth.deps import CurrentUser, CsrfDep, ScopedDep
from app.config import BASE_CURRENCY, SUPPORTED_CURRENCIES, get_settings
from app.data.models import CategoryKind, Frequency, RuleSource
from app.engines.money import money
from app.web.render import render
from app.web.routes._forms import amount, error_redirect, future_date, limited

log = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(prefix="/settings", tags=["settings"])


def _page(request: Request, scoped: Any, user: Any, error: Optional[str] = None) -> Any:
    return render(
        request, "settings.html", active="settings", scoped=scoped, error=error,
        accounts=scoped.accounts.all(),
        income_sources=scoped.income_sources.all(),
        recurring=scoped.recurring.all(),
        categories=scoped.categories.all(),
        rules=[
            rule for rule in scoped.category_rules.all()
            if rule.source is not RuleSource.system
        ],
        memory=scoped.memory.current_rows(),
        frequencies=[item.value for item in Frequency],
        currencies=sorted(SUPPORTED_CURRENCIES),
        base_currency=BASE_CURRENCY,
        default_buffer=str(user.safety_buffer_hkd),
        default_threshold=str(user.large_purchase_threshold_hkd),
        token_budget=user.daily_token_budget,
    )


@router.get("", response_class=HTMLResponse)
def settings_page(request: Request, user: CurrentUser, scoped: ScopedDep,
                  error: Optional[str] = None) -> Any:
    return _page(request, scoped, user, error)


# ── profile ───────────────────────────────────────────────────────────────
@router.post("/profile")
def save_profile(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    display_name: Optional[str] = Form(default=None, max_length=120),
    safety_buffer_hkd: Optional[str] = Form(default=None),
    large_purchase_threshold_hkd: Optional[str] = Form(default=None),
    quiet_hours_start: Optional[str] = Form(default=None),
    quiet_hours_end: Optional[str] = Form(default=None),
    daily_token_budget: Optional[int] = Form(default=None, ge=1000, le=10_000_000),
) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    buffer_value = amount(safety_buffer_hkd) if safety_buffer_hkd else None
    if buffer_value is not None:
        if buffer_value < 0:
            return RedirectResponse(
                error_redirect("/settings", "Safety buffer cannot be negative."), status_code=303)
        user.safety_buffer_hkd = buffer_value
    threshold = amount(large_purchase_threshold_hkd) if large_purchase_threshold_hkd else None
    if threshold is not None and threshold > 0:
        user.large_purchase_threshold_hkd = threshold
    if display_name is not None:
        user.display_name = display_name.strip() or None
    user.quiet_hours_start = _time(quiet_hours_start)
    user.quiet_hours_end = _time(quiet_hours_end)
    if daily_token_budget is not None:
        user.daily_token_budget = daily_token_budget
    scoped.db.flush()
    scoped.commit()
    log.info("profile updated user=%s buffer=%s threshold=%s",
             user.id, user.safety_buffer_hkd, user.large_purchase_threshold_hkd)
    return RedirectResponse("/settings", status_code=303)


# ── accounts ──────────────────────────────────────────────────────────────
@router.post("/accounts")
def add_account(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    name: str = Form(min_length=1, max_length=120),
    type: str = Form(default="debit", max_length=20),
    currency: str = Form(default="HKD", max_length=3),
    opening_balance: Optional[str] = Form(default=None),
) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    code = (currency or BASE_CURRENCY).strip().upper()
    if code not in SUPPORTED_CURRENCIES:
        return RedirectResponse(
            error_redirect("/settings", f"Currency must be one of {sorted(SUPPORTED_CURRENCIES)}."),
            status_code=303)
    if type not in {"debit", "credit", "cash", "savings"}:
        type = "debit"
    scoped.accounts.create(
        name=name.strip(), type=type, currency=code,
        opening_balance=amount(opening_balance) or money(0), actor="user",
    )
    scoped.commit()
    return RedirectResponse("/settings", status_code=303)


@router.post("/accounts/{account_id:int}/archive")
def archive_account(request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
                    account_id: int) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    account = scoped.accounts.get(account_id)
    if account is None:
        return JsonResponse({"ok": False, "error": "no such account"}, status_code=404)
    account.archived_at = datetime.now()
    scoped.db.flush()
    scoped.commit()
    return RedirectResponse("/settings", status_code=303)


# ── income sources ────────────────────────────────────────────────────────
@router.post("/income")
def add_income(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    name: str = Form(min_length=1, max_length=120),
    amount_value: str = Form(alias="amount", min_length=1, max_length=20),
    currency: str = Form(default="HKD", max_length=3),
    frequency: str = Form(default="monthly", max_length=20),
    expected_day: Optional[int] = Form(default=None, ge=1, le=28),
) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    value = amount(amount_value)
    if value is None or value <= 0:
        return RedirectResponse(
            error_redirect("/settings", "Income amount must be positive."), status_code=303)
    code = (currency or BASE_CURRENCY).strip().upper()
    if code not in SUPPORTED_CURRENCIES:
        code = BASE_CURRENCY
    try:
        cycle = Frequency(frequency)
    except ValueError:
        cycle = Frequency.monthly
    scoped.income_sources.create(
        name=name.strip(), amount=value, currency=code, frequency=cycle,
        expected_day=expected_day, active=True, valid_from=clock.today(), actor="user",
    )
    scoped.commit()
    return RedirectResponse("/settings", status_code=303)


@router.post("/income/{source_id:int}/close")
def close_income(request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
                 source_id: int) -> Any:
    """Closing, not deleting: past projections were built from this row."""
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    source = scoped.income_sources.get(source_id)
    if source is None:
        return JsonResponse({"ok": False, "error": "no such income source"}, status_code=404)
    source.active = False
    source.valid_to = clock.today()
    scoped.db.flush()
    scoped.commit()
    return RedirectResponse("/settings", status_code=303)


# ── recurring obligations ─────────────────────────────────────────────────
@router.post("/recurring")
def add_recurring(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    label: str = Form(min_length=1, max_length=160),
    amount_value: str = Form(alias="amount", min_length=1, max_length=20),
    currency: str = Form(default="HKD", max_length=3),
    frequency: str = Form(default="monthly", max_length=20),
    day_of_month: Optional[int] = Form(default=None, ge=1, le=28),
    category_id: Optional[int] = Form(default=None),
    is_committed: Optional[str] = Form(default="on"),
) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    value = amount(amount_value)
    if value is None or value <= 0:
        return RedirectResponse(
            error_redirect("/settings", "Amount must be positive."), status_code=303)
    try:
        cycle = Frequency(frequency)
    except ValueError:
        cycle = Frequency.monthly
    code = (currency or BASE_CURRENCY).strip().upper()
    scoped.recurring.create(
        label=label.strip(), amount=value, currency=code if code in SUPPORTED_CURRENCIES else BASE_CURRENCY,
        frequency=cycle, day_of_month=day_of_month, category_id=category_id or None,
        is_committed=is_committed == "on", active=True, valid_from=clock.today(), actor="user",
    )
    scoped.commit()
    return RedirectResponse("/settings", status_code=303)


@router.post("/recurring/{rule_id:int}/close")
def close_recurring(request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
                    rule_id: int) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    rule = scoped.recurring.get(rule_id)
    if rule is None:
        return JsonResponse({"ok": False, "error": "no such obligation"}, status_code=404)
    rule.active = False
    rule.valid_to = clock.today()
    scoped.db.flush()
    scoped.commit()
    return RedirectResponse("/settings", status_code=303)


# ── taxonomy and learned rules ────────────────────────────────────────────
@router.post("/categories")
def add_category(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    name: str = Form(min_length=1, max_length=80),
    kind: str = Form(default="expense", max_length=10),
) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    try:
        category_kind = CategoryKind(kind)
    except ValueError:
        return RedirectResponse(error_redirect("/settings", "Unknown category kind."), status_code=303)
    if scoped.categories.by_name(name.strip(), category_kind) is not None:
        return RedirectResponse(error_redirect("/settings", "That category already exists."),
                                status_code=303)
    scoped.categories.create(name=name.strip(), kind=category_kind)
    scoped.commit()
    return RedirectResponse("/settings", status_code=303)


@router.post("/rules/{rule_id:int}/revoke")
def revoke_rule(request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
                rule_id: int) -> Any:
    """Revoking a learned rule (FR-10). The row is kept with a timestamp so the
    audit trail still shows that the consent was given and later withdrawn."""
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    try:
        scoped.category_rules.revoke(rule_id)
    except KeyError:
        return JsonResponse({"ok": False, "error": "no such rule"}, status_code=404)
    scoped.commit()
    if request.headers.get("HX-Request"):
        return JsonResponse({"ok": True, "revoked": rule_id})
    return RedirectResponse("/settings", status_code=303)


# ── memory ────────────────────────────────────────────────────────────────
@router.post("/memory/{key}/revoke")
def revoke_memory(request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
                  key: str) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    removed = scoped.memory.revoke(key)
    scoped.commit()
    return JsonResponse({"ok": bool(removed), "key": key})


# ── export ────────────────────────────────────────────────────────────────
@router.get("/export")
def export_data(request: Request, user: CurrentUser, scoped: ScopedDep) -> Response:
    """Everything this account holds, as JSON. HKD figures are exported as strings
    so a spreadsheet cannot silently turn money into a float (M11)."""
    payload = _export_payload(scoped)
    body = json.dumps(payload, indent=2, default=str, ensure_ascii=False)
    stamp = datetime.now().strftime("%Y%m%d")
    return Response(
        content=body, media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="cashcompass-{user.username}-{stamp}.json"'},
    )


def _export_payload(scoped: Any) -> dict[str, Any]:
    return {
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "base_currency": BASE_CURRENCY,
        "profile": {
            "username": scoped.user.username,
            "display_name": scoped.user.display_name,
            "timezone": scoped.user.timezone,
            "safety_buffer_hkd": str(scoped.user.safety_buffer_hkd),
            "large_purchase_threshold_hkd": str(scoped.user.large_purchase_threshold_hkd),
        },
        "accounts": [
            {"id": a.id, "name": a.name, "type": a.type.value, "currency": a.currency,
             "opening_balance": str(a.opening_balance),
             "archived_at": a.archived_at.isoformat() if a.archived_at else None}
            for a in scoped.accounts.all()
        ],
        "income_sources": [
            {"id": s.id, "name": s.name, "amount": str(s.amount), "currency": s.currency,
             "frequency": s.frequency.value, "expected_day": s.expected_day,
             "active": s.active}
            for s in scoped.income_sources.all()
        ],
        "recurring_obligations": [
            {"id": r.id, "label": r.label, "amount": str(r.amount), "currency": r.currency,
             "frequency": r.frequency.value, "day_of_month": r.day_of_month,
             "is_committed": r.is_committed, "active": r.active}
            for r in scoped.recurring.all()
        ],
        "transactions": [
            {"id": t.id, "occurred_on": t.occurred_on.isoformat(), "direction": t.direction.value,
             "amount": str(t.amount), "currency": t.currency, "fx_rate": str(t.fx_rate),
             "amount_hkd": str(t.amount_hkd), "merchant": t.merchant,
             "merchant_raw": t.merchant_raw, "note": t.note,
             "category_id": t.category_id, "account_id": t.account_id,
             "source": t.source.value, "provisional": t.provisional,
             "auto_confidence": str(t.auto_confidence) if t.auto_confidence is not None else None}
            for t in scoped.transactions.list(limit=100_000)
        ],
        "budgets": [
            {"period_month": scoped.budgets.for_month(month).period_month.isoformat(),
             "amount_hkd": str(scoped.budgets.for_month(month).amount_hkd)}
            for month in _months_with_budgets(scoped)
        ],
        "goals": [
            {"id": g.id, "name": g.name, "target_amount_hkd": str(g.target_amount_hkd),
             "saved_amount_hkd": str(g.saved_amount_hkd), "deadline": g.deadline.isoformat(),
             "suggested_monthly_hkd": (
                 str(g.suggested_monthly_hkd) if g.suggested_monthly_hkd is not None else None),
             "status": g.status.value}
            for g in scoped.goals.all()
        ],
        "memory_profile": [
            {"key": row.key, "value": row.value, "source": row.source.value,
             "valid_from": row.valid_from.isoformat()}
            for row in scoped.memory.current_rows()
        ],
        "learned_rules": [
            {"id": r.id, "match_merchant": r.match_merchant, "match_keyword": r.match_keyword,
             "category_id": r.category_id, "source": r.source.value, "hits": r.hits}
            for r in scoped.category_rules.all() if r.source is not RuleSource.system
        ],
    }


def _months_with_budgets(scoped: Any) -> list[date]:
    from sqlalchemy import select

    from app.data.models import Budget

    rows = scoped.db.scalars(
        select(Budget.period_month).where(Budget.user_id == scoped.user_id)
    ).all()
    return sorted({row for row in rows})


def _time(raw: Optional[str]) -> Optional[dtime]:
    if not raw or not raw.strip():
        return None
    try:
        return dtime.fromisoformat(raw.strip()[:5])
    except ValueError:
        return None
