"""Deterministic weekly-summary and monthly-report generation.

PRD section 9.5 / US-5.1 / S9, following the `monthly-report` skill. A report is
a *rendering of figures that code computed over stored rows* (NFR-01, invariant
I1): no number in the markdown did not come from a repository query or an engine,
and both the markdown and the figures dict are stored so any line can be traced
(A10). Generation never calls the model, so the scheduled jobs and degraded mode
produce identical, reliable output (NFR-08), and a report can never contain an
invented figure.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Optional

from app import clock
from app.config import get_settings
from app.data.models import ReportKind, TxDirection
from app.data.repositories import Scoped
from app.engines import projection as projection_engine
from app.engines import safe_to_spend as sts_engine
from app.engines import snapshot as snapshot_builder
from app.engines.money import ZERO, first_of_month, format_hkd, last_of_month, money

settings = get_settings()

# US-5.1 AC1: "up to three observations grounded in the user's own data".
_MAX_OBSERVATIONS = 3


@dataclass(frozen=True, slots=True)
class GeneratedReport:
    kind: ReportKind
    period_start: date
    period_end: date
    markdown: str
    figures: dict[str, Any]


def resolve_period(kind: ReportKind, *, as_of: Optional[date] = None,
                   month: Optional[str] = None) -> tuple[date, date]:
    """The most recently *completed* period of `kind`.

    `month` (YYYY-MM) names a specific month for an on-demand monthly report;
    a monthly report defaults to the last completed month. Reporting on a closed
    period is what makes opening/closing balances well defined.
    """
    today = as_of or clock.today()
    if kind is ReportKind.monthly:
        if month:
            anchor = datetime.strptime(month[:7], "%Y-%m").date().replace(day=1)
            return first_of_month(anchor), last_of_month(anchor)
        first_this_month = first_of_month(today)
        end = first_this_month - timedelta(days=1)
        return first_of_month(end), end
    # The Monday-to-Sunday week that contains `as_of`. The scheduled job runs
    # Sunday 20:00 (PRD 9.5), so this is the week that is just ending; an
    # on-demand call mid-week shows the current week to date.
    this_monday = today - timedelta(days=today.weekday())
    return this_monday, this_monday + timedelta(days=6)


def _previous_period(kind: ReportKind, start: date, end: date) -> tuple[date, date]:
    if kind is ReportKind.monthly:
        prev_end = start - timedelta(days=1)
        return first_of_month(prev_end), prev_end
    return start - timedelta(days=7), start - timedelta(days=1)


def _pct(part: Decimal, whole: Decimal) -> Optional[Decimal]:
    if whole <= ZERO:
        return None
    return (part / whole * 100).quantize(Decimal("0.1"))


def _hkd(value: Any) -> str:
    return format_hkd(Decimal(str(value)))


def _esc(text: Any) -> str:
    """Escape user-derived text (a merchant, note or goal name) that is embedded in
    report Markdown, so it cannot inject HTML when the reader renders it."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def generate(scoped: Scoped, kind: ReportKind, *, as_of: Optional[date] = None,
             month: Optional[str] = None) -> GeneratedReport:
    start, end = resolve_period(kind, as_of=as_of, month=month)
    today = as_of or clock.today()
    tx = scoped.transactions

    income_total = money(tx.sum_hkd(direction=TxDirection.income, since=start, until=end))
    expense_total = money(tx.sum_hkd(direction=TxDirection.expense, since=start, until=end))
    net_change = money(income_total - expense_total)

    grouped = tx.group_hkd(direction=TxDirection.expense, since=start, until=end)
    by_category: list[dict[str, Any]] = []
    for _cid, name, total, count in grouped:
        share = _pct(total, expense_total)
        by_category.append({
            "name": _esc(name or "Uncategorised"), "total_hkd": str(money(total)),
            "count": int(count), "share_percent": str(share) if share is not None else None,
        })

    income_lines = [
        {"label": _esc(row.merchant or row.note or row.merchant_raw or "Income"),
         "amount_hkd": str(money(Decimal(str(row.amount_hkd)))),
         "on": row.occurred_on.isoformat()}
        for row in tx.list(since=start, until=end, direction=TxDirection.income, limit=200)
    ]

    prev_start, prev_end = _previous_period(kind, start, end)
    prev_expense_total = money(
        tx.sum_hkd(direction=TxDirection.expense, since=prev_start, until=prev_end)
    )
    # Stored as structured figures (absolute value + direction) so every number
    # the markdown renders is also present in machine-readable form; the agent's
    # figure verifier reconciles against those fields.
    expense_variance = _pct(expense_total - prev_expense_total, prev_expense_total)

    # Position: reconstruct opening/closing from the live balance and the flows
    # that happened after the period closed. Transfers net to zero across accounts
    # and are excluded because only income/expense change the total.
    balances = scoped.accounts.balances_hkd()
    current_balance = money(sum(balances.values(), ZERO))
    if end < today:
        day_after = end + timedelta(days=1)
        after = money(
            tx.sum_hkd(direction=TxDirection.income, since=day_after, until=today)
            - tx.sum_hkd(direction=TxDirection.expense, since=day_after, until=today)
        )
    else:
        after = ZERO
    closing_balance = money(current_balance - after)
    opening_balance = money(closing_balance - net_change)

    snap = snapshot_builder.build(scoped, horizon_days=settings.projection_horizon_days)
    sts = sts_engine.compute(snap)
    proj = projection_engine.project(snap, settings.projection_horizon_days)

    budget = scoped.budgets.for_month(start) if kind is ReportKind.monthly else None
    if budget is not None:
        amount = money(Decimal(str(budget.amount_hkd)))
        used = _pct(expense_total, amount)
        budget_figures: dict[str, Any] = {
            "set": True, "amount_hkd": str(amount), "spent_hkd": str(expense_total),
            "remaining_hkd": str(money(amount - expense_total)),
            "used_percent": str(used) if used is not None else None,
        }
    else:
        budget_figures = {"set": False}

    goals = [
        {"name": _esc(g.name), "saved_hkd": str(money(g.saved_hkd)),
         "target_hkd": str(money(g.target_hkd)),
         "percent": str(p) if (p := _pct(g.saved_hkd, g.target_hkd)) is not None else None,
         "deadline": g.deadline.isoformat()}
        for g in snap.goals
    ]

    figures: dict[str, Any] = {
        "kind": kind.value, "period_start": start.isoformat(), "period_end": end.isoformat(),
        "generated_for_today": today.isoformat(),
        "income_total_hkd": str(income_total), "expense_total_hkd": str(expense_total),
        "net_change_hkd": str(net_change),
        "opening_balance_hkd": str(opening_balance), "closing_balance_hkd": str(closing_balance),
        "current_balance_hkd": str(current_balance),
        "by_category": by_category, "income_lines": income_lines,
        "previous_expense_total_hkd": str(prev_expense_total),
        "expense_variance_percent": (
            str(abs(expense_variance)) if expense_variance is not None else None
        ),
        "expense_variance_direction": (
            ("up" if expense_variance >= ZERO else "down")
            if expense_variance is not None else None
        ),
        "budget": budget_figures, "goals": goals,
        "safe_to_spend_hkd": str(money(sts.value_hkd)),
        "days_remaining": int(sts.days_remaining),
        "daily_allowance_hkd": str(money(sts.daily_allowance_hkd)),
        "safety_buffer_hkd": str(money(snap.safety_buffer)),
        "projection_horizon_days": int(proj.horizon_days),
        "projected_first_shortfall": (
            proj.first_shortfall_date.isoformat() if proj.first_shortfall_date else None
        ),
        "projected_closing_balance_hkd": str(money(proj.closing_balance_hkd)),
    }

    observations = _observations(kind, figures, proj)
    figures["observations"] = observations
    markdown = _render(kind, start, end, figures, observations, proj)
    return GeneratedReport(
        kind=kind, period_start=start, period_end=end, markdown=markdown, figures=figures
    )


def _observations(kind: ReportKind, figures: dict[str, Any], proj: Any) -> list[str]:
    """Up to three plain-English observations, each carrying a stored figure."""
    out: list[str] = []
    noun = "month" if kind is ReportKind.monthly else "week"
    by_category = figures["by_category"]
    expense_total = Decimal(figures["expense_total_hkd"])
    prev_expense_total = Decimal(figures["previous_expense_total_hkd"])

    if by_category:
        top = by_category[0]
        share = top.get("share_percent")
        tail = f", {share}% of spending" if share else ""
        out.append(f"Top spending category was {top['name']} at {_hkd(top['total_hkd'])}{tail}.")
    if prev_expense_total > ZERO:
        change = _pct(expense_total - prev_expense_total, prev_expense_total)
        if change is not None:
            trend = "up" if change >= ZERO else "down"
            out.append(
                f"Spending was {trend} {abs(change)}% versus the previous {noun} "
                f"({_hkd(prev_expense_total)} to {_hkd(expense_total)})."
            )
    budget = figures.get("budget", {})
    if budget.get("set") and budget.get("used_percent") is not None:
        used = Decimal(budget["used_percent"])
        if used >= 100:
            out.append(f"You went over budget, using {used}% of {_hkd(budget['amount_hkd'])}.")
        elif used >= 80:
            out.append(
                f"Budget is {used}% used ({_hkd(budget['spent_hkd'])} of "
                f"{_hkd(budget['amount_hkd'])})."
            )
    if proj.first_shortfall_date:
        out.append(
            "At the current pace your balance is projected to fall below your safety "
            f"buffer on {proj.first_shortfall_date.isoformat()}."
        )
    goals = figures.get("goals") or []
    if goals:
        g = goals[0]
        state = f"{g['percent']}% funded" if g.get("percent") else "started"
        out.append(
            f"Goal '{g['name']}' is {state} ({_hkd(g['saved_hkd'])} of {_hkd(g['target_hkd'])})."
        )
    return out[:_MAX_OBSERVATIONS]


def _render(kind: ReportKind, start: date, end: date, figures: dict[str, Any],
            observations: list[str], proj: Any) -> str:
    noun = "Monthly report" if kind is ReportKind.monthly else "Weekly summary"
    budget = figures["budget"]
    lines: list[str] = [f"# {noun}: {start.isoformat()} to {end.isoformat()}", ""]

    lines += [
        "## Position",
        f"- Opening balance: {_hkd(figures['opening_balance_hkd'])}",
        f"- Closing balance: {_hkd(figures['closing_balance_hkd'])}",
        f"- Net change: {_hkd(figures['net_change_hkd'])}",
        f"- Income {_hkd(figures['income_total_hkd'])}; spending {_hkd(figures['expense_total_hkd'])}",
        "",
        "## Income",
    ]
    if figures["income_lines"]:
        for row in figures["income_lines"]:
            lines.append(f"- {row['on']}  {row['label']}: {_hkd(row['amount_hkd'])}")
        lines.append(f"- Total: {_hkd(figures['income_total_hkd'])}")
    else:
        lines.append("No income records for this period.")
    lines += ["", "## Spending"]
    if figures["by_category"]:
        for bucket in figures["by_category"]:
            share = f" ({bucket['share_percent']}%)" if bucket.get("share_percent") else ""
            lines.append(
                f"- {bucket['name']}: {_hkd(bucket['total_hkd'])} across "
                f"{bucket['count']} item(s){share}"
            )
        lines.append(f"- Total: {_hkd(figures['expense_total_hkd'])}")
    else:
        lines.append("No spending records for this period.")

    lines += ["", "## Variance"]
    prev = Decimal(figures["previous_expense_total_hkd"])
    now = Decimal(figures["expense_total_hkd"])
    if prev > ZERO:
        change = _pct(now - prev, prev)
        trend = "up" if (change or ZERO) >= ZERO else "down"
        lines.append(
            f"- Spending versus the previous period: {_hkd(prev)} to {_hkd(now)} "
            f"({trend} {abs(change) if change is not None else Decimal('0')}%)."
        )
    else:
        lines.append("- No spending in the previous period to compare against.")
    if budget.get("set"):
        used = f" ({budget['used_percent']}%)" if budget.get("used_percent") else ""
        lines.append(
            f"- Budget: {_hkd(budget['spent_hkd'])} of {_hkd(budget['amount_hkd'])} used{used}."
        )

    lines += ["", "## Next month" if kind is ReportKind.monthly else "## Look ahead"]
    if proj.first_shortfall_date:
        lines.append(
            f"- Projected to fall below the safety buffer on "
            f"{proj.first_shortfall_date.isoformat()}."
        )
    else:
        lines.append(f"- No shortfall projected within {figures['projection_horizon_days']} days.")
    lines.append(
        f"- Safe to spend now: {_hkd(figures['safe_to_spend_hkd'])} over "
        f"{figures['days_remaining']} day(s) ({_hkd(figures['daily_allowance_hkd'])}/day)."
    )
    for g in figures["goals"]:
        pct = f" ({g['percent']}%)" if g.get("percent") else ""
        lines.append(
            f"- Goal '{g['name']}': {_hkd(g['saved_hkd'])} of {_hkd(g['target_hkd'])}{pct}, "
            f"target {g['deadline']}."
        )

    if observations:
        lines += ["", "## Observations"]
        lines += [f"- {obs}" for obs in observations]

    lines += [
        "",
        f"_Every figure is computed from your ledger; none is estimated. "
        f"Generated for {figures['generated_for_today']}._",
    ]
    return "\n".join(lines)
