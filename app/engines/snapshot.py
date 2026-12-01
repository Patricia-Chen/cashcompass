"""Build a LedgerSnapshot from the database.

This is the only module that bridges I/O and the engines. Everything downstream
(projection, safe-to-spend, affordability) is a pure function, which is what
makes invariant I1 testable: the engines cannot reach the model, and the model
cannot reach the engines except through a tool that returns these numbers.

All figures are produced in HKD, converted at the rate snapshotted on each
transaction (FR-43, NFR-03).
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from app import clock
from app.data.models import (
    Budget,
    BudgetCategoryCap,
    ExchangeRate,
    Frequency,
    Goal,
    GoalStatus,
    Transaction,
    TxDirection,
)
from app.data.repositories import Scoped
from app.engines.money import ZERO, add_months, first_of_month, last_of_month, money, months_between
from app.engines.types import GoalPlan, LedgerSnapshot, Obligation, ScheduledIncome


def _expand(frequency: Frequency, day_hint: int | None, start: date, end: date) -> list[date]:
    """Expand a frequency into concrete dates inside [start, end]."""
    out: list[date] = []
    if frequency is Frequency.once:
        return out
    if frequency is Frequency.weekly:
        cursor = start
        while cursor <= end:
            out.append(cursor)
            cursor += timedelta(days=7)
        return out
    step = {"monthly": 1, "quarterly": 3, "yearly": 12}.get(frequency.value, 1)
    day = min(max(day_hint or 1, 1), 28)
    cursor = first_of_month(start)
    while cursor <= end:
        candidate = cursor.replace(day=day)
        if start <= candidate <= end:
            out.append(candidate)
        cursor = add_months(cursor, step)
    return out


def _rate_snapshot(scoped: Scoped, currency: str, on: date) -> tuple[Decimal, bool]:
    """Latest rate at or before `on`. Returns (rate, was_stale_fallback)."""
    if currency == "HKD":
        return Decimal("1"), False
    row = scoped.db.execute(
        select(ExchangeRate.rate_to_hkd, ExchangeRate.is_stale_fallback)
        .where(ExchangeRate.currency == currency, ExchangeRate.rate_date <= on)
        .order_by(ExchangeRate.rate_date.desc())
        .limit(1)
    ).first()
    if row is None:
        return Decimal("1"), True
    return Decimal(str(row[0])), bool(row[1])


def build(scoped: Scoped, *, horizon_days: int = 90, trailing_days: int = 56,
          as_of: date | None = None) -> LedgerSnapshot:
    today = as_of or clock.today()
    horizon_end = today + timedelta(days=horizon_days)
    db = scoped.db
    user_id = scoped.user_id
    user = scoped.user

    balances = scoped.accounts.balances_hkd()
    balances_hkd = money(sum(balances.values(), ZERO))

    # ── income ─────────────────────────────────────────────────────────────
    income: list[ScheduledIncome] = []
    monthly_income = ZERO
    stale: set[str] = set()
    for source in scoped.income_sources.active(today):
        rate, was_stale = _rate_snapshot(scoped, source.currency, today)
        if was_stale:
            stale.add(source.currency)
        amount_hkd = money(Decimal(str(source.amount)) * rate)
        if source.frequency is Frequency.monthly:
            monthly_income += amount_hkd
        elif source.frequency is Frequency.quarterly:
            monthly_income += money(amount_hkd / Decimal(3))
        for day in _expand(source.frequency, source.expected_day, today, horizon_end):
            income.append(
                ScheduledIncome(on=day, amount_hkd=amount_hkd, label=source.name,
                                currency=source.currency, original_amount=Decimal(str(source.amount)))
            )
    monthly_income = money(monthly_income)

    # ── obligations (recurring + planned goal contributions) ────────────────
    obligations: list[Obligation] = []
    for rule in scoped.recurring.active(today):
        rate, was_stale = _rate_snapshot(scoped, rule.currency, today)
        if was_stale:
            stale.add(rule.currency)
        amount_hkd = money(Decimal(str(rule.amount)) * rate)
        for day in _expand(rule.frequency, rule.day_of_month, today, horizon_end):
            obligations.append(
                Obligation(on=day, amount_hkd=amount_hkd, label=rule.label,
                           kind="recurring", deferrable=not rule.is_committed)
            )

    goals_rows = db.scalars(
        select(Goal).where(Goal.user_id == user_id, Goal.status == GoalStatus.active)
    ).all()
    plans: list[GoalPlan] = []
    for goal in goals_rows:
        remaining = money(Decimal(str(goal.target_amount_hkd)) - Decimal(str(goal.saved_amount_hkd)))
        if remaining <= ZERO:
            continue
        months_left = max(months_between(today, goal.deadline), 1)
        suggested = money(remaining / Decimal(months_left))
        plans.append(
            GoalPlan(
                goal_id=goal.id, name=goal.name,
                target_hkd=money(Decimal(str(goal.target_amount_hkd))),
                saved_hkd=money(Decimal(str(goal.saved_amount_hkd))),
                deadline=goal.deadline, suggested_monthly_hkd=suggested,
            )
        )
        if goal.deadline < today:
            continue
        cursor = first_of_month(today)
        while cursor <= min(goal.deadline, horizon_end):
            day = cursor.replace(day=min(1, 28))
            if today <= day <= horizon_end:
                obligations.append(
                    Obligation(on=day, amount_hkd=suggested, label=f"Goal: {goal.name}",
                               kind="goal", deferrable=True, goal_id=goal.id)
                )
            cursor = add_months(cursor, 1)

    # ── discretionary history ───────────────────────────────────────────────
    window_start = today - timedelta(days=trailing_days)
    seasonality_start = today - timedelta(days=400)
    rows = db.execute(
        select(Transaction.occurred_on, func.sum(Transaction.amount_hkd))
        .where(
            Transaction.user_id == user_id,
            Transaction.direction == TxDirection.expense,
            Transaction.provisional.is_(False),
            Transaction.occurred_on >= seasonality_start,
            Transaction.occurred_on < today,
        )
        .group_by(Transaction.occurred_on)
    ).all()
    all_days = {day: money(Decimal(str(total))) for day, total in rows}
    discretionary_by_day = {day: total for day, total in all_days.items() if day >= window_start}

    committed_category_ids = {
        rule.category_id for rule in scoped.recurring.active(today)
        if rule.is_committed and rule.category_id is not None
    }
    if committed_category_ids:
        committed_rows = db.execute(
            select(Transaction.occurred_on, func.sum(Transaction.amount_hkd)).where(
                Transaction.user_id == user_id,
                Transaction.direction == TxDirection.expense,
                Transaction.provisional.is_(False),
                Transaction.category_id.in_(committed_category_ids),
                Transaction.occurred_on >= window_start,
                Transaction.occurred_on < today,
            ).group_by(Transaction.occurred_on)
        ).all()
        for day, total in committed_rows:
            if day in discretionary_by_day:
                discretionary_by_day[day] = money(discretionary_by_day[day] - Decimal(str(total)))
                if discretionary_by_day[day] < ZERO:
                    discretionary_by_day[day] = ZERO

    history_start_row = db.execute(
        select(func.min(Transaction.occurred_on)).where(Transaction.user_id == user_id)
    ).scalar_one_or_none()

    # ── budget state for the current month ──────────────────────────────────
    month = first_of_month(today)
    budget_row = db.scalars(
        select(Budget).where(Budget.user_id == user_id, Budget.period_month == month)
    ).first()
    budget_spent = money(
        db.execute(
            select(func.coalesce(func.sum(Transaction.amount_hkd), 0)).where(
                Transaction.user_id == user_id,
                Transaction.direction == TxDirection.expense,
                Transaction.provisional.is_(False),
                Transaction.occurred_on >= month,
                Transaction.occurred_on <= last_of_month(today),
            )
        ).scalar_one()
    )
    caps: dict[int, Decimal] = {}
    spent_by_category: dict[int, Decimal] = {}
    if budget_row is not None:
        for cap in db.scalars(
            select(BudgetCategoryCap).where(
                BudgetCategoryCap.user_id == user_id, BudgetCategoryCap.budget_id == budget_row.id
            )
        ).all():
            caps[cap.category_id] = money(Decimal(str(cap.amount_hkd)))
        for category_id, total in db.execute(
            select(Transaction.category_id, func.sum(Transaction.amount_hkd)).where(
                Transaction.user_id == user_id,
                Transaction.direction == TxDirection.expense,
                Transaction.provisional.is_(False),
                Transaction.occurred_on >= month,
                Transaction.category_id.is_not(None),
            ).group_by(Transaction.category_id)
        ).all():
            spent_by_category[category_id] = money(Decimal(str(total)))

    return LedgerSnapshot(
        as_of=today,
        balances_hkd=balances_hkd,
        safety_buffer=money(Decimal(str(user.safety_buffer_hkd))),
        monthly_budget_hkd=(money(Decimal(str(budget_row.amount_hkd))) if budget_row else None),
        income=income,
        obligations=obligations,
        discretionary_by_day=discretionary_by_day,
        monthly_income_hkd=monthly_income,
        large_purchase_threshold_hkd=money(Decimal(str(user.large_purchase_threshold_hkd))),
        history_start=history_start_row,
        fx_stale=sorted(stale),
        goals=plans,
        budget_spent_hkd=budget_spent,
        category_caps=caps,
        category_spent_hkd=spent_by_category,
    )
