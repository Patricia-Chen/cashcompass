"""Affordability simulation (PRD §9.10) -- the big-purchase planner's engine.

    simulate(amount, currency, category, date?) ->
        verdict in {affordable, affordable_with_adjustments, not_affordable_now}
        safe_to_spend_after
        shortfall_date_before / shortfall_date_after
        goal_impacts[]   per active goal: months delayed, or contribution increase required
        budget_impact    whether the monthly total or any category cap is breached
        alternatives[]   defer by N days; reduce a goal contribution by X; split into K instalments

Verdict rules, verbatim from §9.10 and therefore deterministic and auditable:
  * affordable                  -- no goal delayed, no budget breached, shortfall date unchanged
  * affordable_with_adjustments -- feasible only if a listed alternative is adopted
  * not_affordable_now          -- breaches a committed obligation, or moves the shortfall date
                                   inside seven days, with no feasible alternative inside the horizon

The agent must present the verdict, the quantified impacts and at least one
alternative, and **may not soften a `not_affordable_now` verdict** -- so the
verdict is computed here and never re-derived from prose.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from app.engines import projection as projection_engine
from app.engines import safe_to_spend as sts
from app.engines.money import ZERO, add_months, first_of_month, last_of_month, money, months_between
from app.engines.types import GoalPlan, LedgerSnapshot, Obligation

SHORTFALL_CRITICAL_DAYS = 7
MAX_DEFER_DAYS = 90
MAX_INSTALMENTS = 6
PURCHASE_KIND = "one_off"


class Verdict:
    affordable = "affordable"
    affordable_with_adjustments = "affordable_with_adjustments"
    not_affordable_now = "not_affordable_now"


@dataclass(frozen=True, slots=True)
class GoalImpact:
    goal_id: int
    name: str
    months_delayed: int
    contribution_reduction_hkd: Decimal
    contribution_increase_required_hkd: Decimal
    detail: str

    @property
    def delayed(self) -> bool:
        return self.months_delayed > 0 or self.contribution_reduction_hkd > ZERO


@dataclass(frozen=True, slots=True)
class BudgetImpact:
    monthly_total_breached: bool
    monthly_budget_hkd: Decimal | None
    monthly_spent_before_hkd: Decimal
    monthly_spent_after_hkd: Decimal
    over_by_hkd: Decimal
    category_breaches: list[tuple[int, Decimal, Decimal]] = field(default_factory=list)

    @property
    def breached(self) -> bool:
        return self.monthly_total_breached or bool(self.category_breaches)


@dataclass(frozen=True, slots=True)
class Alternative:
    kind: str                    # defer | reduce_goal | instalments
    summary: str
    params: dict[str, object] = field(default_factory=dict)


@dataclass(slots=True)
class AffordabilityResult:
    amount_hkd: Decimal
    currency: str
    original_amount: Decimal
    on: date
    verdict: str
    safe_to_spend_before: Decimal
    safe_to_spend_after: Decimal
    shortfall_date_before: date | None
    shortfall_date_after: date | None
    closing_balance_before: Decimal
    closing_balance_after: Decimal
    breaches_committed_obligation: bool
    breached_obligation_label: str | None
    goal_impacts: list[GoalImpact] = field(default_factory=list)
    budget_impact: BudgetImpact | None = None
    alternatives: list[Alternative] = field(default_factory=list)
    funding_gap_hkd: Decimal = ZERO
    reasons: list[str] = field(default_factory=list)

    @property
    def any_goal_delayed(self) -> bool:
        return any(impact.delayed for impact in self.goal_impacts)

    def as_tool_data(self) -> dict[str, object]:
        """What the tool returns to the model. The model narrates this; it does
        not compute any of it (I1) and every figure here is reconcilable (I2)."""
        return {
            "verdict": self.verdict,
            "amount_hkd": str(self.amount_hkd),
            "currency": self.currency,
            "original_amount": str(self.original_amount),
            "on": self.on.isoformat(),
            "safe_to_spend_before": str(self.safe_to_spend_before),
            "safe_to_spend_after": str(self.safe_to_spend_after),
            "shortfall_date_before": self.shortfall_date_before.isoformat()
            if self.shortfall_date_before else None,
            "shortfall_date_after": self.shortfall_date_after.isoformat()
            if self.shortfall_date_after else None,
            "closing_balance_before": str(self.closing_balance_before),
            "closing_balance_after": str(self.closing_balance_after),
            "breaches_committed_obligation": self.breaches_committed_obligation,
            "breached_obligation_label": self.breached_obligation_label,
            "funding_gap_hkd": str(self.funding_gap_hkd),
            "goal_impacts": [
                {
                    "goal_id": g.goal_id, "name": g.name, "months_delayed": g.months_delayed,
                    "contribution_reduction_hkd": str(g.contribution_reduction_hkd),
                    "contribution_increase_required_hkd": str(g.contribution_increase_required_hkd),
                    "detail": g.detail,
                }
                for g in self.goal_impacts
            ],
            "budget_impact": {
                "breached": self.budget_impact.breached,
                "monthly_total_breached": self.budget_impact.monthly_total_breached,
                "monthly_budget_hkd": str(self.budget_impact.monthly_budget_hkd)
                if self.budget_impact.monthly_budget_hkd is not None else None,
                "monthly_spent_before_hkd": str(self.budget_impact.monthly_spent_before_hkd),
                "monthly_spent_after_hkd": str(self.budget_impact.monthly_spent_after_hkd),
                "over_by_hkd": str(self.budget_impact.over_by_hkd),
                "category_breaches": [
                    {"category_id": c, "cap_hkd": str(cap), "spent_after_hkd": str(spent)}
                    for c, cap, spent in self.budget_impact.category_breaches
                ],
            } if self.budget_impact else None,
            "alternatives": [
                {"kind": a.kind, "summary": a.summary, "params": a.params} for a in self.alternatives
            ],
            "reasons": self.reasons,
        }


def _with_purchase(snapshot: LedgerSnapshot, *, amount_hkd: Decimal, on: date,
                   label: str = "Planned purchase", deferrable: bool = False) -> LedgerSnapshot:
    """A copy of the snapshot with one extra outflow. The original is never mutated,
    so before/after comparisons cannot contaminate each other.

    The purchase is deliberately NOT deferrable. `projection.project` counts every
    obligation whatever the flag says, but `safe_to_spend.compute` skips deferrable
    non-goal items, so a deferrable purchase was an outflow one engine saw and the
    other ignored: safe_to_spend_after equalled safe_to_spend_before for any amount.
    Because funding_gap is derived from safe_to_spend_after, that also left
    _goal_impacts permanently on its "unaffected" branch and made the reduce_goal
    alternative unreachable, contrary to section 9.10. `_committed_breach` stays
    correct either way since it filters on kind != PURCHASE_KIND.
    """
    clone = LedgerSnapshot(
        as_of=snapshot.as_of,
        balances_hkd=snapshot.balances_hkd,
        safety_buffer=snapshot.safety_buffer,
        monthly_budget_hkd=snapshot.monthly_budget_hkd,
        income=list(snapshot.income),
        obligations=list(snapshot.obligations),
        discretionary_by_day=dict(snapshot.discretionary_by_day),
        monthly_income_hkd=snapshot.monthly_income_hkd,
        large_purchase_threshold_hkd=snapshot.large_purchase_threshold_hkd,
        history_start=snapshot.history_start,
        fx_stale=list(snapshot.fx_stale),
        goals=list(snapshot.goals),
        budget_spent_hkd=snapshot.budget_spent_hkd,
        category_caps=dict(snapshot.category_caps),
        category_spent_hkd=dict(snapshot.category_spent_hkd),
    )
    clone.obligations.append(
        Obligation(on=on, amount_hkd=amount_hkd, label=label, kind=PURCHASE_KIND, deferrable=deferrable)
    )
    return clone


def _budget_impact(snapshot: LedgerSnapshot, amount_hkd: Decimal, on: date,
                   category_id: int | None) -> BudgetImpact:
    """Only a purchase inside the current budget month affects the monthly total."""
    month_start = first_of_month(snapshot.as_of)
    in_current_month = month_start <= on <= last_of_month(snapshot.as_of)
    budget = snapshot.monthly_budget_hkd if in_current_month else None
    spent_before = snapshot.budget_spent_hkd if in_current_month else ZERO
    spent_after = money(spent_before + (amount_hkd if in_current_month else ZERO))
    total_breached = bool(budget is not None and spent_after > budget)
    over_by = money(spent_after - budget) if total_breached else ZERO

    breaches: list[tuple[int, Decimal, Decimal]] = []
    if in_current_month and category_id is not None and category_id in snapshot.category_caps:
        cap = snapshot.category_caps[category_id]
        spent = money(snapshot.category_spent_hkd.get(category_id, ZERO) + amount_hkd)
        if spent > cap:
            breaches.append((category_id, cap, spent))

    return BudgetImpact(
        monthly_total_breached=total_breached,
        monthly_budget_hkd=budget,
        monthly_spent_before_hkd=spent_before,
        monthly_spent_after_hkd=spent_after,
        over_by_hkd=over_by,
        category_breaches=breaches,
    )


def _committed_breach(after: projection_engine.Projection, snapshot: LedgerSnapshot,
                      purchase_on: date) -> tuple[bool, str | None]:
    """A committed obligation is breached if the projected balance on its due day
    (with the purchase included) is negative."""
    committed = [
        item for item in snapshot.obligations
        if not item.deferrable and item.kind != PURCHASE_KIND and item.on >= purchase_on
    ]
    for item in sorted(committed, key=lambda o: o.on):
        balance = after.balance_on(item.on)
        if balance is not None and balance < ZERO:
            return True, f"{item.label} on {item.on.isoformat()}"
    return False, None


def _goal_impacts(snapshot: LedgerSnapshot, gap: Decimal, purchase_on: date) -> list[GoalImpact]:
    """If the purchase leaves a funding gap, that gap has to come from somewhere.
    Goal contributions are the only deferrable pool, so allocate it proportionally
    to each goal's required monthly contribution and express the cost as months delayed."""
    impacts: list[GoalImpact] = []
    if not snapshot.goals:
        return impacts

    plans: list[tuple[GoalPlan, Decimal, int]] = []
    for goal in snapshot.goals:
        months_left = max(months_between(purchase_on, goal.deadline), 1)
        required = money(goal.remaining_hkd / Decimal(months_left))
        if required <= ZERO:
            continue
        plans.append((goal, required, months_left))
    if not plans:
        return impacts

    total_required = sum((required for _, required, _ in plans), ZERO)
    remaining_gap = money(gap) if gap > ZERO else ZERO

    for goal, required, months_left in plans:
        share = (
            money(remaining_gap * (required / total_required))
            if total_required > ZERO and remaining_gap > ZERO
            else ZERO
        )
        # A per-month reduction of `share / months_left` sustained to the deadline
        # raises `share`; that costs `share / required` months of progress.
        per_month_reduction = money(share / Decimal(months_left)) if months_left else ZERO
        months_delayed = int(math.ceil(float(share / required))) if share > ZERO and required > ZERO else 0
        if goal.remaining_hkd > ZERO:
            increase_required = money(
                max(ZERO, (goal.remaining_hkd / Decimal(max(months_left - months_delayed, 1))) - required)
            ) if months_delayed else ZERO
        else:
            increase_required = ZERO
        if months_delayed or share > ZERO:
            detail = (
                f"Funding this purchase from {goal.name} means contributing "
                f"HKD {per_month_reduction:,.2f} less per month, which delays the "
                f"{goal.deadline.isoformat()} deadline by about {months_delayed} month(s)."
            )
        else:
            detail = f"{goal.name} is unaffected: its required contribution of HKD {required:,.2f} per month still fits."
        impacts.append(
            GoalImpact(
                goal_id=goal.goal_id, name=goal.name, months_delayed=months_delayed,
                contribution_reduction_hkd=per_month_reduction,
                contribution_increase_required_hkd=increase_required, detail=detail,
            )
        )
    return impacts


def _alternatives(
    snapshot: LedgerSnapshot, result: AffordabilityResult, amount_hkd: Decimal,
    on: date, category_id: int | None,
) -> list[Alternative]:
    """Always produce at least one when the verdict is not plain `affordable`."""
    out: list[Alternative] = []

    # 1. Defer by N days: the smallest N that makes it plainly affordable.
    for delta in range(1, MAX_DEFER_DAYS + 1):
        candidate_day = on + timedelta(days=delta)
        if candidate_day > snapshot.as_of + timedelta(days=MAX_DEFER_DAYS):
            break
        candidate = _evaluate(
            snapshot, amount_hkd=amount_hkd, on=candidate_day, category_id=category_id,
            collect_alternatives=False,
        )
        if candidate.verdict == Verdict.affordable:
            out.append(
                Alternative(
                    kind="defer",
                    summary=(
                        f"Waiting {delta} day(s) until {candidate_day.isoformat()} makes this "
                        f"plainly affordable: safe-to-spend afterwards would be "
                        f"HKD {candidate.safe_to_spend_after:,.2f}."
                    ),
                    params={"defer_days": delta, "new_date": candidate_day.isoformat(),
                            "safe_to_spend_after": str(candidate.safe_to_spend_after)},
                )
            )
            break

    # 2. Split into K instalments.
    for count in range(2, MAX_INSTALMENTS + 1):
        instalment = money(amount_hkd / Decimal(count))
        if instalment <= ZERO:
            continue
        months_needed = [add_months(first_of_month(on), offset) for offset in range(count)]
        days = [min(snapshot.as_of + timedelta(days=30 * offset), months_needed[offset])
                for offset in range(count)]
        probe = _with_multiple(snapshot, [(instalment, day) for day in days])
        after = projection_engine.project(probe, snapshot_horizon(snapshot))
        if after.first_shortfall_date is None or (
            result.shortfall_date_before is not None
            and after.first_shortfall_date >= result.shortfall_date_before
        ):
            out.append(
                Alternative(
                    kind="instalments",
                    summary=(
                        f"Splitting into {count} instalments of HKD {instalment:,.2f} "
                        f"over {count} months keeps the projected balance above the safety buffer."
                    ),
                    params={"instalments": count, "instalment_hkd": str(instalment),
                            "dates": [day.isoformat() for day in days]},
                )
            )
            break

    # 3. Reduce a goal contribution.
    for impact in result.goal_impacts:
        if impact.contribution_reduction_hkd > ZERO:
            out.append(
                Alternative(
                    kind="reduce_goal",
                    summary=(
                        f"Reducing the {impact.name} contribution by "
                        f"HKD {impact.contribution_reduction_hkd:,.2f} per month funds this purchase "
                        f"and delays that goal by about {impact.months_delayed} month(s)."
                    ),
                    params={"goal_id": impact.goal_id, "goal": impact.name,
                            "reduction_hkd_per_month": str(impact.contribution_reduction_hkd),
                            "months_delayed": impact.months_delayed},
                )
            )
            break

    return out


def snapshot_horizon(snapshot: LedgerSnapshot) -> int:
    return 90


def _with_multiple(snapshot: LedgerSnapshot, items: list[tuple[Decimal, date]]) -> LedgerSnapshot:
    clone = _with_purchase(snapshot, amount_hkd=ZERO, on=snapshot.as_of, label="_noop")
    clone.obligations = [o for o in clone.obligations if o.label != "_noop"]
    for amount, day in items:
        clone.obligations.append(
            Obligation(on=day, amount_hkd=amount, label="Instalment",
                       kind=PURCHASE_KIND, deferrable=False)
        )
    return clone


def _evaluate(
    snapshot: LedgerSnapshot, *, amount_hkd: Decimal, on: date, category_id: int | None,
    collect_alternatives: bool = True, currency: str = "HKD",
    original_amount: Decimal | None = None,
) -> AffordabilityResult:
    before_snap = snapshot
    after_snap = _with_purchase(snapshot, amount_hkd=amount_hkd, on=on)

    sts_before = sts.compute(before_snap)
    sts_after = sts.compute(after_snap)
    proj_before = projection_engine.project(before_snap, snapshot_horizon(snapshot))
    proj_after = projection_engine.project(after_snap, snapshot_horizon(snapshot))

    breaches, breach_label = _committed_breach(proj_after, before_snap, on)
    budget_impact = _budget_impact(before_snap, amount_hkd, on, category_id)

    funding_gap = money(max(ZERO, -sts_after.value_hkd))
    goal_impacts = _goal_impacts(before_snap, funding_gap, on)

    shortfall_moved = proj_after.first_shortfall_date != proj_before.first_shortfall_date
    shortfall_critical = (
        proj_after.first_shortfall_date is not None
        and (proj_after.first_shortfall_date - snapshot.as_of).days <= SHORTFALL_CRITICAL_DAYS
        and (
            proj_before.first_shortfall_date is None
            or proj_after.first_shortfall_date < proj_before.first_shortfall_date
        )
    )

    result = AffordabilityResult(
        amount_hkd=money(amount_hkd),
        currency=currency,
        original_amount=money(original_amount if original_amount is not None else amount_hkd),
        on=on,
        verdict=Verdict.affordable,
        safe_to_spend_before=sts_before.value_hkd,
        safe_to_spend_after=sts_after.value_hkd,
        shortfall_date_before=proj_before.first_shortfall_date,
        shortfall_date_after=proj_after.first_shortfall_date,
        closing_balance_before=proj_before.closing_balance_hkd,
        closing_balance_after=proj_after.closing_balance_hkd,
        breaches_committed_obligation=breaches,
        breached_obligation_label=breach_label,
        goal_impacts=goal_impacts,
        budget_impact=budget_impact,
        funding_gap_hkd=funding_gap,
    )

    reasons: list[str] = []
    if breaches:
        reasons.append(
            f"It would breach a committed obligation ({breach_label}): the projected balance "
            f"on that date is negative once the purchase is included."
        )
    if shortfall_critical:
        reasons.append(
            f"It moves the shortfall date to {proj_after.first_shortfall_date.isoformat()}, "
            f"inside {SHORTFALL_CRITICAL_DAYS} days."
        )
    if result.any_goal_delayed:
        delayed = [g.name for g in goal_impacts if g.delayed]
        reasons.append(f"It would delay at least one savings goal: {', '.join(delayed)}.")
    if budget_impact.breached:
        if budget_impact.monthly_total_breached:
            reasons.append(
                f"It breaches this month's budget by HKD {budget_impact.over_by_hkd:,.2f}."
            )
        for category_id_breached, cap, spent in budget_impact.category_breaches:
            reasons.append(
                f"It breaches the cap for category #{category_id_breached} "
                f"(HKD {spent:,.2f} of a HKD {cap:,.2f} cap)."
            )
    if shortfall_moved and not shortfall_critical:
        reasons.append(
            f"The shortfall date moves from "
            f"{proj_before.first_shortfall_date.isoformat() if proj_before.first_shortfall_date else 'beyond the horizon'} "
            f"to {proj_after.first_shortfall_date.isoformat() if proj_after.first_shortfall_date else 'beyond the horizon'}."
        )
    result.reasons = reasons or [
        "No goal is delayed, no budget is breached and the shortfall date is unchanged."
    ]

    # ── verdict, exactly as §9.10 defines it ───────────────────────────────
    plainly_affordable = (
        not result.any_goal_delayed
        and not budget_impact.breached
        and not shortfall_moved
        and not breaches
    )
    if plainly_affordable:
        result.verdict = Verdict.affordable
    else:
        hard_fail = breaches or shortfall_critical
        if hard_fail:
            # not_affordable_now requires that no alternative rescues it, so look
            # for one before finalising.
            rescue = _has_feasible_alternative(
                snapshot, amount_hkd=amount_hkd, on=on, category_id=category_id
            )
            result.verdict = Verdict.affordable_with_adjustments if rescue else Verdict.not_affordable_now
        else:
            result.verdict = Verdict.affordable_with_adjustments

    if collect_alternatives and result.verdict != Verdict.affordable:
        result.alternatives = _alternatives(snapshot, result, amount_hkd, on, category_id)
        if not result.alternatives and result.verdict == Verdict.affordable_with_adjustments:
            # §9.10 requires at least one alternative for this verdict; if none was
            # found the verdict was wrong, so downgrade it rather than lie.
            result.verdict = Verdict.not_affordable_now
            result.reasons.append("No feasible alternative was found inside the 90-day horizon.")
    return result


def _has_feasible_alternative(snapshot: LedgerSnapshot, *, amount_hkd: Decimal, on: date,
                              category_id: int | None) -> bool:
    """Cheap feasibility probe used only to distinguish the two failure verdicts."""
    for delta in (7, 14, 21, 30, 45, 60):
        candidate_day = on + timedelta(days=delta)
        if (candidate_day - snapshot.as_of).days > MAX_DEFER_DAYS:
            break
        probe = _with_purchase(snapshot, amount_hkd=amount_hkd, on=candidate_day)
        after = projection_engine.project(probe, snapshot_horizon(snapshot))
        breaches, _ = _committed_breach(after, snapshot, candidate_day)
        critical = (
            after.first_shortfall_date is not None
            and (after.first_shortfall_date - snapshot.as_of).days <= SHORTFALL_CRITICAL_DAYS
        )
        if not breaches and not critical:
            return True
    for count in (2, 3, 4, 6):
        instalment = money(amount_hkd / Decimal(count))
        days = [on + timedelta(days=30 * offset) for offset in range(count)]
        days = [day for day in days if (day - snapshot.as_of).days <= MAX_DEFER_DAYS]
        if len(days) < count:
            continue
        probe = _with_multiple(snapshot, [(instalment, day) for day in days])
        after = projection_engine.project(probe, snapshot_horizon(snapshot))
        breaches, _ = _committed_breach(after, snapshot, on)
        critical = (
            after.first_shortfall_date is not None
            and (after.first_shortfall_date - snapshot.as_of).days <= SHORTFALL_CRITICAL_DAYS
        )
        if not breaches and not critical:
            return True
    return False


def simulate(
    snapshot: LedgerSnapshot, *, amount: Decimal, currency: str = "HKD",
    fx_rate: Decimal = Decimal("1"), category_id: int | None = None, on: date | None = None,
) -> AffordabilityResult:
    """Public entry point. Converts to HKD first, because every engine works in HKD."""
    amount_hkd = money(Decimal(amount) * Decimal(fx_rate))
    day = on or snapshot.as_of
    if day < snapshot.as_of:
        day = snapshot.as_of
    return _evaluate(
        snapshot, amount_hkd=amount_hkd, on=day, category_id=category_id,
        currency=currency, original_amount=Decimal(amount),
    )
