"""View models: the single place a screen gets its numbers.

Every screen reads through here rather than calling an engine directly, so the
Dashboard, the Forecast page and the agent's `get_budget_status` tool cannot
disagree about what "safe to spend" means. The engines stay pure; this module is
the only code that turns their output into something a template can render.

Decimals are passed through as Decimals. Jinja renders `1234.56`, which is already
a valid JavaScript number literal, so a chart can be fed from the same value
without a float conversion anywhere (NFR-01, M11).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Optional

from app import clock
from app.config import get_settings
from app.data.repositories import Scoped
from app.engines import goals as goals_engine
from app.engines import projection as projection_engine
from app.engines import safe_to_spend as sts_engine
from app.engines import snapshot as snapshot_builder
from app.engines.money import ZERO, format_hkd, last_of_month, money

settings = get_settings()


def _snapshot(scoped: Scoped, *, horizon_days: Optional[int] = None):
    return snapshot_builder.build(
        scoped, horizon_days=horizon_days or settings.projection_horizon_days
    )


def safe_to_spend_view(scoped: Scoped, *, basis: Optional[str] = None,
                       snap: Any = None) -> dict[str, Any]:
    snapshot = snap if snap is not None else _snapshot(scoped)
    result = sts_engine.compute(snapshot, basis=basis)
    return {
        "value": result.value_hkd,
        "display": format_hkd(result.value_hkd),
        "as_of": result.as_of,
        "period_end": result.period_end,
        "period_basis": result.period_basis,
        "days_remaining": result.days_remaining,
        "daily_allowance": result.daily_allowance_hkd,
        "daily_allowance_display": format_hkd(result.daily_allowance_hkd),
        "is_over_committed": result.is_over_committed,
        "over_commitment_message": (
            sts_engine.over_commitment_message(result) if result.is_over_committed else None
        ),
        "breakdown": [
            {"key": term.key, "label": term.label, "sign": term.sign,
             "amount": term.amount_hkd, "display": format_hkd(term.signed_hkd),
             "detail": term.detail}
            for term in result.terms
        ],
        "safety_buffer": snapshot.safety_buffer,
        "safety_buffer_display": format_hkd(snapshot.safety_buffer),
    }


def projection_view(scoped: Scoped, *, horizon_days: Optional[int] = None,
                    snap: Any = None) -> dict[str, Any]:
    snapshot = snap if snap is not None else _snapshot(scoped, horizon_days=horizon_days)
    projection = projection_engine.project(
        snapshot, horizon_days=horizon_days or settings.projection_horizon_days
    )
    return {
        "as_of": projection.as_of,
        "horizon_days": projection.horizon_days,
        "opening_balance": projection.opening_balance_hkd,
        "opening_balance_display": format_hkd(projection.opening_balance_hkd),
        "closing_balance": projection.closing_balance_hkd,
        "closing_balance_display": format_hkd(projection.closing_balance_hkd),
        "min_balance": projection.min_balance_hkd,
        "min_balance_display": format_hkd(projection.min_balance_hkd),
        "min_balance_date": projection.min_balance_date,
        "first_shortfall_date": projection.first_shortfall_date,
        "first_zero_date": projection.first_zero_date,
        "daily_discretionary_estimate": projection.daily_discretionary_estimate,
        "daily_discretionary_display": format_hkd(projection.daily_discretionary_estimate),
        "days": [
            {"on": day.on, "balance": day.balance_hkd, "income": day.income_hkd,
             "obligations": day.obligations_hkd, "discretionary": day.discretionary_hkd}
            for day in projection.days
        ],
        "assumptions": [
            {"label": item.label, "value": item.value, "basis": item.basis}
            for item in projection.assumptions
        ],
        "safety_buffer": snapshot.safety_buffer,
        "safety_buffer_display": format_hkd(snapshot.safety_buffer),
    }


def month_view(scoped: Scoped, *, month: Optional[date] = None,
               snap: Any = None) -> dict[str, Any]:
    """Income, spending and budget progress for one calendar month."""
    from app.data.models import TxDirection

    target = (month or clock.today()).replace(day=1)
    start, end = target, last_of_month(target)
    snapshot = snap if snap is not None else _snapshot(scoped)

    income_rows = scoped.transactions.group_hkd(
        direction=TxDirection.income, since=start, until=end
    )
    expense_rows = scoped.transactions.group_hkd(
        direction=TxDirection.expense, since=start, until=end
    )
    income_total = money(sum((row[2] for row in income_rows), ZERO))
    expense_total = money(sum((row[2] for row in expense_rows), ZERO))

    budget = scoped.budgets.for_month(target)
    budget_amount = money(Decimal(str(budget.amount_hkd))) if budget else None
    spent = snapshot.budget_spent_hkd if target == clock.today().replace(day=1) else expense_total
    used_percent: Optional[Decimal] = None
    if budget_amount and budget_amount > ZERO:
        used_percent = (spent / budget_amount * 100).quantize(Decimal("0.1"))

    return {
        "month": target,
        "label": target.strftime("%B %Y"),
        "income_total": income_total,
        "income_display": format_hkd(income_total),
        "expense_total": expense_total,
        "expense_display": format_hkd(expense_total),
        "net": money(income_total - expense_total),
        "net_display": format_hkd(money(income_total - expense_total)),
        "by_category": [
            {"category_id": row[0], "name": row[1] or "Uncategorised",
             "total": money(row[2]), "display": format_hkd(money(row[2])), "count": row[3]}
            for row in expense_rows
        ],
        "income_by_source": [
            {"category_id": row[0], "name": row[1] or "Uncategorised",
             "total": money(row[2]), "display": format_hkd(money(row[2])), "count": row[3]}
            for row in income_rows
        ],
        "budget_amount": budget_amount,
        "budget_display": format_hkd(budget_amount) if budget_amount is not None else None,
        "spent": money(spent),
        "spent_display": format_hkd(money(spent)),
        "remaining": money(budget_amount - spent) if budget_amount is not None else None,
        "remaining_display": (
            format_hkd(money(budget_amount - spent)) if budget_amount is not None else None
        ),
        "used_percent": used_percent,
    }


def balances_view(scoped: Scoped) -> dict[str, Any]:
    per_account = scoped.accounts.balances_hkd()
    rows = []
    for account in scoped.accounts.all():
        rows.append({
            "id": account.id, "name": account.name, "currency": account.currency,
            "type": account.type.value if hasattr(account.type, "value") else str(account.type),
            "opening_balance": money(Decimal(str(account.opening_balance))),
            "balance_hkd": money(per_account.get(account.id, ZERO)),
            "balance_display": format_hkd(money(per_account.get(account.id, ZERO))),
        })
    total = money(sum((row["balance_hkd"] for row in rows), ZERO))
    return {"accounts": rows, "total": total, "total_display": format_hkd(total)}


def goals_view(scoped: Scoped) -> list[dict[str, Any]]:
    from app.engines.money import add_months, months_between

    out: list[dict[str, Any]] = []
    today = clock.today()
    for goal in scoped.goals.active():
        target = money(Decimal(str(goal.target_amount_hkd)))
        saved = money(Decimal(str(goal.saved_amount_hkd)))
        remaining = money(max(target - saved, ZERO))
        months_left = max(months_between(today, goal.deadline), 0)
        progress = goals_engine.progress_percent(target, saved)
        out.append({
            "id": goal.id, "name": goal.name, "deadline": goal.deadline,
            "target": target, "target_display": format_hkd(target),
            "saved": saved, "saved_display": format_hkd(saved),
            "remaining": remaining, "remaining_display": format_hkd(remaining),
            "progress_percent": progress,
            "suggested_monthly": (
                money(Decimal(str(goal.suggested_monthly_hkd)))
                if goal.suggested_monthly_hkd is not None else None
            ),
            "suggested_monthly_display": (
                format_hkd(money(Decimal(str(goal.suggested_monthly_hkd))))
                if goal.suggested_monthly_hkd is not None else None
            ),
            "months_left": months_left,
            "required_monthly": (
                goals_engine.suggested_monthly(target, saved, goal.deadline, today=today)
                if months_left > 0 else None
            ),
            "required_monthly_display": (
                format_hkd(goals_engine.suggested_monthly(target, saved, goal.deadline, today=today))
                if months_left > 0 else None
            ),
            # Behind schedule when the figure the goal itself recommends no longer
            # covers what is left. Computed in code, never by the model.
            "on_track": (
                None if months_left == 0 or goal.suggested_monthly_hkd is None
                else money(Decimal(str(goal.suggested_monthly_hkd)))
                >= goals_engine.suggested_monthly(target, saved, goal.deadline, today=today)
            ),
            "priority": goal.priority,
            "status": goal.status.value if hasattr(goal.status, "value") else str(goal.status),
        })
    return out
