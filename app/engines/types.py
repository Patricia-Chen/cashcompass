"""Engine input types.

Engines are pure functions over these structures. They never touch the database
and never call a model, which is what makes them unit-testable and what makes
invariant I1 ("the LLM never does arithmetic") enforceable by construction.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from app.engines.money import ZERO


@dataclass(frozen=True, slots=True)
class ScheduledIncome:
    """One expected income event, already converted to HKD."""

    on: date
    amount_hkd: Decimal
    label: str
    currency: str = "HKD"
    original_amount: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Obligation:
    """A committed outflow: rent, a declared recurring rule, a goal contribution."""

    on: date
    amount_hkd: Decimal
    label: str
    kind: str = "recurring"        # recurring | goal | one_off
    deferrable: bool = False       # used by cashflow-crisis and by alternatives
    goal_id: int | None = None


@dataclass(frozen=True, slots=True)
class ProjectionAssumption:
    """One read-only line in the Forecast assumption panel (FR-21, P5)."""

    label: str
    value: str
    basis: str


@dataclass(frozen=True, slots=True)
class GoalPlan:
    """An active savings goal, as the affordability engine sees it."""

    goal_id: int
    name: str
    target_hkd: Decimal
    saved_hkd: Decimal
    deadline: date
    suggested_monthly_hkd: Decimal

    @property
    def remaining_hkd(self) -> Decimal:
        return max(self.target_hkd - self.saved_hkd, ZERO)


@dataclass(slots=True)
class LedgerSnapshot:
    """Everything an engine needs, loaded once per request by snapshot.py."""

    as_of: date
    balances_hkd: Decimal = ZERO
    safety_buffer: Decimal = Decimal("500")
    monthly_budget_hkd: Decimal | None = None
    income: list[ScheduledIncome] = field(default_factory=list)
    obligations: list[Obligation] = field(default_factory=list)
    discretionary_by_day: dict[date, Decimal] = field(default_factory=dict)
    monthly_income_hkd: Decimal = ZERO
    large_purchase_threshold_hkd: Decimal = Decimal("2000")
    history_start: date | None = None
    fx_stale: list[str] = field(default_factory=list)
    goals: list[GoalPlan] = field(default_factory=list)
    budget_spent_hkd: Decimal = ZERO
    category_caps: dict[int, Decimal] = field(default_factory=dict)
    category_spent_hkd: dict[int, Decimal] = field(default_factory=dict)

    def income_between(self, start: date, end: date) -> Decimal:
        return sum(
            (item.amount_hkd for item in self.income if start <= item.on <= end), ZERO
        )

    def obligations_between(
        self, start: date, end: date, *, committed_only: bool = False
    ) -> Decimal:
        return sum(
            (
                item.amount_hkd
                for item in self.obligations
                if start <= item.on <= end and (not committed_only or not item.deferrable)
            ),
            ZERO,
        )

    def deferrable_between(self, start: date, end: date) -> list[Obligation]:
        return [
            item
            for item in self.obligations
            if start <= item.on <= end and item.deferrable
        ]