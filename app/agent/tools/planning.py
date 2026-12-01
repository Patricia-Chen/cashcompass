"""Planning tools: safe-to-spend, projection, affordability and goals.

These are the compute tools behind hero features H2 and H3. Each one delegates to
a pure engine in `app/engines/` and returns the engine's numbers verbatim. The
model narrates them; it never recomputes them (NFR-01, invariant I1), and the
verifier can reconcile every figure in the answer against this output (NFR-02).
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, Optional

from pydantic import Field

from app import clock
from app.agent import confirm as confirm_store
from app.agent.schemas import Envelope, ToolArgs, ToolContext, money_str
from app.agent.tools.registry import tool
from app.config import get_settings
from app.data.models import AlertType, GoalStatus, TxDirection
from app.engines import affordability as affordability_engine
from app.engines import anomaly as anomaly_engine
from app.engines import goals as goals_engine
from app.engines import projection as projection_engine
from app.engines import safe_to_spend as sts_engine
from app.engines import snapshot as snapshot_builder
from app.engines.money import ZERO, first_of_month, format_hkd, last_of_month, money, months_between

settings = get_settings()


def _today() -> date:
    return clock.today()


# ── get_budget_status ─────────────────────────────────────────────────────
class BudgetStatusArgs(ToolArgs):
    month: Optional[str] = Field(
        default=None, pattern=r"^\d{4}-\d{2}$",
        description="YYYY-MM. Defaults to the current month.",
    )
    period_end: Optional[Literal["month_end", "next_payday"]] = Field(
        default=None,
        description="Safe-to-spend horizon. Defaults to the end of the current month (§9.8).",
    )
    expand_terms: bool = True


@tool(
    "get_budget_status",
    "Budget usage and safe-to-spend for a month. Returns the safe-to-spend figure "
    "and its full five-term breakdown (balances, expected income, committed "
    "expenses, goal contributions, safety buffer) so any figure can be expanded "
    "and traced (FR-19, §9.8).",
    args=BudgetStatusArgs, kind="compute",
)
def get_budget_status(ctx: ToolContext, args: BudgetStatusArgs) -> Envelope:
    scoped = ctx.scoped
    snap = snapshot_builder.build(scoped, horizon_days=settings.projection_horizon_days)
    result = sts_engine.compute(snap, basis=args.period_end)
    budget = scoped.budgets.for_month(
        datetime.strptime(args.month[:7], "%Y-%m").date() if args.month else _today().replace(day=1)
    )

    month = budget.period_month if budget else _today().replace(day=1)
    if budget and month == first_of_month(_today()):
        spent = snap.budget_spent_hkd
    else:
        spent = scoped.transactions.sum_hkd(
            direction=TxDirection.expense,
            since=first_of_month(month),
            until=last_of_month(month),
        )
    remaining = money(Decimal(str(budget.amount_hkd)) - spent) if budget else None
    used_percent = (
        str((spent / Decimal(str(budget.amount_hkd)) * 100).quantize(Decimal("0.1")))
        if budget and Decimal(str(budget.amount_hkd)) > ZERO else None
    )

    data: dict[str, Any] = {
        "month": month.isoformat(),
        "safe_to_spend_hkd": money_str(result.value_hkd),
        "safe_to_spend_display": format_hkd(result.value_hkd),
        "is_over_committed": result.is_over_committed,
        "period_end": result.period_end.isoformat(),
        "period_basis": result.period_basis,
        "days_remaining": result.days_remaining,
        "daily_allowance_hkd": money_str(result.daily_allowance_hkd),
        "budget": {
            "amount_hkd": money_str(Decimal(str(budget.amount_hkd))) if budget else None,
            "spent_hkd": money_str(spent),
            "remaining_hkd": money_str(remaining) if remaining is not None else None,
            "used_percent": used_percent,
        },
        "safety_buffer_hkd": money_str(snap.safety_buffer),
    }
    if result.is_over_committed:
        data["over_commitment_message"] = sts_engine.over_commitment_message(result)
    if args.expand_terms:
        data["breakdown"] = [
            {"key": term.key, "label": term.label, "sign": term.sign,
             "amount_hkd": money_str(term.amount_hkd),
             "signed_hkd": money_str(term.signed_hkd), "detail": term.detail}
            for term in result.terms
        ]
    if not budget:
        data["note"] = (
            "No monthly budget is set, so budget usage is unavailable. Safe-to-spend is "
            "still computed: it depends on balances, scheduled income, committed expenses, "
            "goal contributions and the safety buffer, not on the budget (FR-19)."
        )
    return Envelope.ok(data, base_currency="HKD")


# ── forecast_cashflow ─────────────────────────────────────────────────────
class ForecastArgs(ToolArgs):
    horizon_days: int = Field(default=90, ge=1, le=180)
    include_daily_series: bool = Field(
        default=False,
        description="Return the full daily balance series. Off by default to keep the "
                    "context small; the Forecast screen reads the series directly.",
    )


@tool(
    "forecast_cashflow",
    "Deterministic 90-day daily cashflow projection. Returns the first date the "
    "balance falls below the safety buffer, the first date it falls below zero, "
    "and the read-only assumption list. A single path: no sampling, no uncertainty "
    "band (§9.9, FR-21).",
    args=ForecastArgs, kind="compute",
)
def forecast_cashflow(ctx: ToolContext, args: ForecastArgs) -> Envelope:
    scoped = ctx.scoped
    snap = snapshot_builder.build(scoped, horizon_days=args.horizon_days)
    result = projection_engine.project(snap, args.horizon_days)

    if not snap.income and not snap.obligations and not snap.discretionary_by_day:
        return Envelope.insufficient(
            "There is no income schedule, no recurring obligation and no spending history "
            "for this account yet, so a projection would be a guess. Record transactions "
            "and add income sources first (§9.6 abstention).",
            horizon_days=args.horizon_days,
        )

    data: dict[str, Any] = {
        "as_of": result.as_of.isoformat(),
        "horizon_days": result.horizon_days,
        "opening_balance_hkd": money_str(result.opening_balance_hkd),
        "closing_balance_hkd": money_str(result.closing_balance_hkd),
        "min_balance_hkd": money_str(result.min_balance_hkd),
        "min_balance_date": result.min_balance_date.isoformat() if result.min_balance_date else None,
        "first_shortfall_date": (
            result.first_shortfall_date.isoformat() if result.first_shortfall_date else None
        ),
        "first_zero_date": (
            result.first_zero_date.isoformat() if result.first_zero_date else None
        ),
        "days_until_shortfall": (
            (result.first_shortfall_date - result.as_of).days
            if result.first_shortfall_date else None
        ),
        "shortfall_within_7_days": result.shortfall_within(7),
        "daily_discretionary_estimate_hkd": money_str(result.daily_discretionary_estimate),
        "assumptions": [
            {"label": a.label, "value": a.value, "basis": a.basis} for a in result.assumptions
        ],
    }
    if result.first_shortfall_date is None:
        data["summary"] = (
            f"The projected balance stays above the safety buffer of "
            f"{format_hkd(snap.safety_buffer)} for the whole {result.horizon_days}-day horizon."
        )
    else:
        data["summary"] = (
            f"On the current path the balance falls below the safety buffer of "
            f"{format_hkd(snap.safety_buffer)} on {result.first_shortfall_date.isoformat()}, "
            f"in {(result.first_shortfall_date - result.as_of).days} day(s)."
        )
    if args.include_daily_series:
        data["series"] = [
            {"date": day.on.isoformat(), "balance_hkd": money_str(day.balance_hkd),
             "income_hkd": money_str(day.income_hkd),
             "obligations_hkd": money_str(day.obligations_hkd),
             "discretionary_hkd": money_str(day.discretionary_hkd)}
            for day in result.days
        ]
    return Envelope.ok(data, base_currency="HKD")


# ── simulate_purchase ─────────────────────────────────────────────────────
class SimulateArgs(ToolArgs):
    amount: Decimal = Field(gt=0, le=Decimal("10000000"))
    currency: Literal["HKD", "CNY", "USD"] = "HKD"
    category: Optional[str] = Field(
        default=None, description="Category name, for the budget-cap check."
    )
    purchase_on: Optional[date] = Field(
        default=None,
        description="Purchase date (YYYY-MM-DD). Defaults to today.",
    )


@tool(
    "simulate_purchase",
    "Affordability simulation. Returns a deterministic verdict "
    "(affordable | affordable_with_adjustments | not_affordable_now), the "
    "safe-to-spend before and after, both shortfall dates, per-goal impacts, the "
    "budget impact, and at least one alternative. The verdict is computed by code "
    "and must be reported as-is; it may not be softened (§9.10).",
    args=SimulateArgs, kind="compute",
)
def simulate_purchase(ctx: ToolContext, args: SimulateArgs) -> Envelope:
    scoped = ctx.scoped
    snap = snapshot_builder.build(scoped, horizon_days=settings.projection_horizon_days)

    category_id: int | None = None
    if args.category:
        found = scoped.categories.by_name(args.category)
        if found is None:
            return Envelope.ambiguous(
                f"No category named '{args.category}' exists in this taxonomy.",
                known_categories=[c.name for c in scoped.categories.all()],
            )
        category_id = found.id

    from app.engines import fx as fx_engine

    rate, _stale = fx_engine.latest_rate(scoped.db, args.currency, args.purchase_on or _today())
    result = affordability_engine.simulate(
        snap, amount=args.amount, currency=args.currency, fx_rate=rate,
        category_id=category_id, on=args.purchase_on,
    )

    data = result.as_tool_data()
    data["verdict_rule"] = {
        "affordable": "no goal delayed, no budget breached, shortfall date unchanged",
        "affordable_with_adjustments": "feasible only if a listed alternative is adopted",
        "not_affordable_now": ("breaches a committed obligation, or moves the shortfall date "
                               "inside seven days, with no feasible alternative in the horizon"),
    }[result.verdict]
    if result.verdict == affordability_engine.Verdict.not_affordable_now:
        data["must_not_soften"] = (
            "The verdict is not_affordable_now. Report it as-is with the quantified impacts "
            "and the alternatives; do not soften it (§9.10)."
        )
    if not data["alternatives"]:
        data["alternatives_note"] = (
            "No feasible alternative was found inside the 90-day horizon."
        )
    return Envelope.ok(data, base_currency="HKD", fx_rate_applied=money_str(rate))


# ── manage_goal ───────────────────────────────────────────────────────────
class GoalArgs(ToolArgs):
    action: Literal["list", "create", "update", "contribute", "pause", "resume", "abandon"]
    goal_id: Optional[int] = Field(default=None, ge=1)
    name: Optional[str] = Field(default=None, max_length=160)
    target_amount_hkd: Optional[Decimal] = Field(default=None, gt=0)
    deadline: Optional[date] = None
    priority: Optional[int] = Field(default=None, ge=1, le=1000)
    contribution_hkd: Optional[Decimal] = Field(default=None, gt=0)
    contribution_date: Optional[date] = None
    confirm_token: Optional[str] = None


@tool(
    "manage_goal",
    "Savings-goal CRUD plus contribution recording, with the recommended monthly "
    "contribution recomputed by code on every change (FR-20). Mutating actions "
    "return a diff and a single-use confirm token first.",
    args=GoalArgs, kind="write", writes=True,
)
def manage_goal(ctx: ToolContext, args: GoalArgs) -> Envelope:
    scoped = ctx.scoped
    today = _today()

    if args.action == "list":
        goals = scoped.goals.all()
        if not goals:
            return Envelope.insufficient("No savings goals exist yet.")
        return Envelope.ok({
            "goals": [_goal_view(goal, today) for goal in goals],
            "count": len(goals),
        })

    mutating = {"create", "update", "contribute", "pause", "resume", "abandon"}
    if args.action not in mutating:
        return Envelope.failed(f"Unsupported goal action '{args.action}'.")

    if args.action == "create":
        if not (args.name and args.target_amount_hkd and args.deadline):
            return Envelope.ambiguous(
                "Creating a goal needs a name, a target amount and a deadline.",
                missing=[field for field, value in
                         (("name", args.name), ("target_amount_hkd", args.target_amount_hkd),
                          ("deadline", args.deadline)) if not value],
            )
        if args.deadline <= today:
            return Envelope.ambiguous(
                f"The deadline {args.deadline.isoformat()} is not in the future."
            )
        months_left = max(months_between(today, args.deadline), 1)
        suggested = goals_engine.suggested_monthly(
            args.target_amount_hkd, ZERO, args.deadline, today=today
        )
        diff = {
            "operation": "create savings goal",
            "fields": {
                "name": args.name,
                "target": format_hkd(money(args.target_amount_hkd)),
                "deadline": args.deadline.isoformat(),
                "months_remaining": months_left,
                "recommended_monthly_contribution": format_hkd(suggested),
            },
            "warnings": [],
        }
        if suggested > Decimal(str(scoped.user.large_purchase_threshold_hkd)):
            diff["warnings"].append(
                f"The recommended contribution of {format_hkd(suggested)} per month is large "
                "relative to this account's usual spending. Consider a later deadline."
            )
        if args.confirm_token is None:
            pending = confirm_store.issue(
                user_id=ctx.user_id, tool="manage_goal",
                payload={"action": "create", "name": args.name,
                         "target_amount_hkd": str(args.target_amount_hkd),
                         "deadline": args.deadline.isoformat(),
                         "priority": args.priority or 100,
                         "suggested_monthly_hkd": str(suggested)},
                diff=diff,
            )
            return Envelope.ok(
                {"pending_write": {"tool": "manage_goal", "diff": diff,
                                   "confirm_token": pending.token}},
                requires_confirmation=True,
            )
        pending = confirm_store.consume(ctx.user_id, args.confirm_token)
        if pending is None or pending.tool != "manage_goal":
            return Envelope.failed("The confirmation token is invalid, expired or already used.")
        payload = pending.payload
        goal = scoped.goals.create(
            name=payload["name"],
            target_amount_hkd=money(Decimal(payload["target_amount_hkd"])),
            deadline=datetime.strptime(payload["deadline"], "%Y-%m-%d").date(),
            suggested_monthly_hkd=money(Decimal(payload["suggested_monthly_hkd"])),
            priority=payload["priority"], actor="agent",
        )
        scoped.commit()
        return Envelope.ok(_goal_view(goal, today), committed=True)

    if args.goal_id is None:
        return Envelope.ambiguous("This action needs a goal_id.")
    goal = scoped.goals.get(args.goal_id)
    if goal is None:
        return Envelope.insufficient(f"No goal with id {args.goal_id} belongs to this account.")

    if args.action == "contribute":
        if not args.contribution_hkd:
            return Envelope.ambiguous("A contribution needs contribution_hkd.")
        on = args.contribution_date or today
        diff = {
            "operation": f"record a contribution to '{goal.name}'",
            "fields": {
                "amount": format_hkd(money(args.contribution_hkd)),
                "date": on.isoformat(),
                "saved_before": format_hkd(Decimal(str(goal.saved_amount_hkd))),
                "saved_after": format_hkd(
                    money(Decimal(str(goal.saved_amount_hkd)) + money(args.contribution_hkd))
                ),
                "target": format_hkd(Decimal(str(goal.target_amount_hkd))),
            },
            "warnings": [],
        }
        if args.confirm_token is None:
            pending = confirm_store.issue(
                user_id=ctx.user_id, tool="manage_goal",
                payload={"action": "contribute", "goal_id": goal.id,
                         "amount_hkd": str(args.contribution_hkd), "on": on.isoformat()},
                diff=diff,
            )
            return Envelope.ok(
                {"pending_write": {"tool": "manage_goal", "diff": diff,
                                   "confirm_token": pending.token}},
                requires_confirmation=True,
            )
        pending = confirm_store.consume(ctx.user_id, args.confirm_token)
        if pending is None or pending.tool != "manage_goal":
            return Envelope.failed("The confirmation token is invalid, expired or already used.")
        payload = pending.payload
        scoped.goals.contribute(
            payload["goal_id"], money(Decimal(payload["amount_hkd"])),
            datetime.strptime(payload["on"], "%Y-%m-%d").date(),
        )
        scoped.commit()
        return Envelope.ok(_goal_view(scoped.goals.require(payload["goal_id"]), today),
                           committed=True)

    # status transitions and field updates
    status_map = {"pause": GoalStatus.paused, "resume": GoalStatus.active,
                  "abandon": GoalStatus.abandoned}
    patch: dict[str, Any] = {}
    if args.action in status_map:
        patch["status"] = status_map[args.action]
    if args.action == "update":
        if args.name:
            patch["name"] = args.name
        if args.target_amount_hkd:
            patch["target_amount_hkd"] = money(args.target_amount_hkd)
        if args.deadline:
            patch["deadline"] = args.deadline
        if args.priority:
            patch["priority"] = args.priority
        if not patch:
            return Envelope.ambiguous("Nothing to update: supply name, target, deadline or priority.")
    diff = {
        "operation": f"{args.action} goal '{goal.name}'",
        "fields": {key: (value.value if hasattr(value, "value") else str(value))
                   for key, value in patch.items()},
        "warnings": [],
    }
    if args.confirm_token is None:
        pending = confirm_store.issue(
            user_id=ctx.user_id, tool="manage_goal",
            payload={"action": args.action, "goal_id": goal.id,
                     "patch": {k: (v.value if hasattr(v, "value") else
                                   (v.isoformat() if isinstance(v, date) else str(v)))
                               for k, v in patch.items()}},
            diff=diff,
        )
        return Envelope.ok(
            {"pending_write": {"tool": "manage_goal", "diff": diff,
                               "confirm_token": pending.token}},
            requires_confirmation=True,
        )
    pending = confirm_store.consume(ctx.user_id, args.confirm_token)
    if pending is None or pending.tool != "manage_goal":
        return Envelope.failed("The confirmation token is invalid, expired or already used.")
    stored = pending.payload["patch"]
    if "status" in stored:
        goal.status = GoalStatus(stored["status"])
    if "name" in stored:
        goal.name = stored["name"]
    if "target_amount_hkd" in stored:
        goal.target_amount_hkd = money(Decimal(stored["target_amount_hkd"]))
    if "deadline" in stored:
        goal.deadline = datetime.strptime(stored["deadline"], "%Y-%m-%d").date()
    if "priority" in stored:
        goal.priority = int(stored["priority"])
    # Recompute the recommended contribution in code, never in prose (I1).
    if goal.status is GoalStatus.active and goal.deadline > today:
        goal.suggested_monthly_hkd = goals_engine.suggested_monthly(
            Decimal(str(goal.target_amount_hkd)), Decimal(str(goal.saved_amount_hkd)),
            goal.deadline, today=today,
        )
    scoped.db.flush()
    scoped.commit()
    return Envelope.ok(_goal_view(goal, today), committed=True)


def _goal_view(goal: Any, today: date) -> dict[str, Any]:
    target = Decimal(str(goal.target_amount_hkd))
    saved = Decimal(str(goal.saved_amount_hkd))
    remaining = money(max(target - saved, ZERO))
    months_left = max(months_between(today, goal.deadline), 0)
    progress = str((saved / target * 100).quantize(Decimal("0.1"))) if target > ZERO else "0.0"
    return {
        "goal_id": goal.id,
        "name": goal.name,
        "status": goal.status.value,
        "target_hkd": money_str(target),
        "saved_hkd": money_str(saved),
        "remaining_hkd": money_str(remaining),
        "deadline": goal.deadline.isoformat(),
        "months_remaining": months_left,
        "progress_percent": progress,
        "recommended_monthly_hkd": money_str(
            Decimal(str(goal.suggested_monthly_hkd)) if goal.suggested_monthly_hkd
            else (money(remaining / Decimal(max(months_left, 1))) if months_left else ZERO)
        ),
        "priority": goal.priority,
    }


# ── detect_anomalies ──────────────────────────────────────────────────────
class AnomalyArgs(ToolArgs):
    window_days: int = Field(default=30, ge=1, le=365)


@tool(
    "detect_anomalies",
    "Duplicate charges and unusual amounts, found by rule and statistics rather "
    "than by a model, so every finding carries an explainable threshold (§9.11). "
    "A finding becomes a notification only if the user enabled that alert.",
    args=AnomalyArgs, kind="compute",
)
def detect_anomalies(ctx: ToolContext, args: AnomalyArgs) -> Envelope:
    findings = anomaly_engine.detect(ctx.scoped, window_days=args.window_days)
    if not findings:
        return Envelope.ok(
            {"findings": [], "count": 0, "window_days": args.window_days,
             "summary": f"No duplicate charges or unusual amounts in the last {args.window_days} days."},
            rules=[anomaly_engine.ANOMALY_DUPLICATE, anomaly_engine.ANOMALY_UNUSUAL],
        )
    return Envelope.ok(
        {
            "findings": [f.as_tool_data() for f in findings],
            "count": len(findings),
            "window_days": args.window_days,
            "by_kind": {
                kind: sum(1 for f in findings if f.kind == kind)
                for kind in (anomaly_engine.ANOMALY_DUPLICATE, anomaly_engine.ANOMALY_UNUSUAL)
            },
            "summary": (
                f"{len(findings)} finding(s) in the last {args.window_days} days: "
                f"{sum(1 for f in findings if f.kind == anomaly_engine.ANOMALY_DUPLICATE)} "
                f"duplicate charge(s) and "
                f"{sum(1 for f in findings if f.kind == anomaly_engine.ANOMALY_UNUSUAL)} "
                f"unusual amount(s)."
            ),
        },
        rules=[
            "duplicate: same normalised merchant and same HKD amount within 48 hours",
            "unusual: amount > mean + 3 sigma for that category over the trailing six months, "
            "with a HKD 100 floor",
        ],
    )


# ── manage_alert ──────────────────────────────────────────────────────────
class AlertArgs(ToolArgs):
    action: Literal["list", "enable", "disable"]
    rule: Optional[Literal["budget_threshold", "shortfall_7d", "unusual_transaction"]] = None
    threshold_percent: Optional[int] = Field(default=None, ge=1, le=100)


@tool(
    "manage_alert",
    "The user's own alert settings. Exactly three alert types exist and all three "
    "default to disabled (§9.5, [D5]). Alerts write to the in-application "
    "notification centre; nothing is ever sent outbound (I5).",
    args=AlertArgs, kind="write", writes=True,
)
def manage_alert(ctx: ToolContext, args: AlertArgs) -> Envelope:
    scoped = ctx.scoped
    rules = scoped.alert_rules.ensure_defaults()
    if args.action == "list":
        return Envelope.ok({
            "alerts": [
                {"type": rule.type.value, "enabled": rule.enabled,
                 "threshold_percent": rule.threshold_percent,
                 "horizon_days": rule.horizon_days,
                 "cooldown_hours": rule.cooldown_hours,
                 "last_fired_at": rule.last_fired_at.isoformat() if rule.last_fired_at else None}
                for rule in rules
            ],
            "delivery": "in-application notification centre only; nothing is sent outbound",
            "defaults": "weekly summary and monthly report are ON; all three event alerts are OFF ([D5])",
        })
    if args.rule is None:
        return Envelope.ambiguous("Enable or disable needs a rule name.")
    alert_type = AlertType(args.rule)
    updated = scoped.alert_rules.set_enabled(alert_type, args.action == "enable")
    if args.threshold_percent is not None and alert_type is AlertType.budget_threshold:
        updated.threshold_percent = args.threshold_percent
        scoped.db.flush()
    scoped.commit()
    return Envelope.ok(
        {"type": updated.type.value, "enabled": updated.enabled,
         "threshold_percent": updated.threshold_percent,
         "cooldown_hours": updated.cooldown_hours},
        committed=True,
    )


# ── manage_memory ─────────────────────────────────────────────────────────
class MemoryArgs(ToolArgs):
    action: Literal["list", "store", "revoke"]
    fact: Optional[str] = Field(
        default=None, max_length=200,
        description="A short English fact about the user's finances, e.g. 'rent is HKD 5500 due on the 3rd'.",
    )
    key: Optional[str] = Field(
        default=None, max_length=60,
        description="Stable fact key, e.g. rent_amount, payday, quiet_hours.",
    )
    value: Optional[Any] = None


@tool(
    "manage_memory",
    "Store or revoke a CONFIRMED profile fact. Only call store after the user has "
    "explicitly confirmed the fact in conversation (P8, [D8]); a fact that would "
    "change future behaviour must never be written on inference alone. Writing "
    "never overwrites: the previous row is closed with valid_to and a new one "
    "opened (§9.4).",
    args=MemoryArgs, kind="write", writes=True,
)
def manage_memory(ctx: ToolContext, args: MemoryArgs) -> Envelope:
    scoped = ctx.scoped
    if args.action == "list":
        rows = scoped.memory.current_rows()
        if not rows:
            return Envelope.insufficient("No profile facts are stored yet.")
        return Envelope.ok({
            "facts": [
                {"key": row.key, "value": row.value, "source": row.source.value,
                 "valid_from": row.valid_from.isoformat(),
                 "confidence": str(row.confidence) if row.confidence is not None else None}
                for row in rows
            ],
            "count": len(rows),
        })
    if args.action == "revoke":
        if not args.key:
            return Envelope.ambiguous("Revoking a fact needs its key.")
        removed = scoped.memory.revoke(args.key)
        scoped.commit()
        if not removed:
            return Envelope.insufficient(f"No current fact with key '{args.key}'.")
        return Envelope.ok({"revoked_key": args.key}, committed=True)

    if not args.key:
        return Envelope.ambiguous(
            "Storing a fact needs a stable key (for example rent_amount, payday, quiet_hours)."
        )
    value = args.value if args.value is not None else {"text": args.fact}
    if value is None:
        return Envelope.ambiguous("Storing a fact needs either a value or a fact string.")
    existing = scoped.memory.current().get(args.key)
    row = scoped.memory.write(
        key=args.key, value=value, source="stated", session_id=ctx.session_id
    )
    scoped.commit()
    return Envelope.ok(
        {"key": row.key, "value": row.value, "valid_from": row.valid_from.isoformat(),
         "superseded_previous": existing is not None and existing != value,
         "previous_value": existing},
        committed=True,
        note="Facts are versioned, never overwritten: the previous row was closed with valid_to (§9.4).",
    )
