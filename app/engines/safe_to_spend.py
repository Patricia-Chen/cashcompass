"""Safe-to-spend (PRD §9.8) -- the most-used figure in the product.

    safe_to_spend(today) =
          sum(account_balances_hkd)
        + expected_income_hkd(today .. period_end)
        - committed_expenses_hkd(today .. period_end)
        - goal_contributions_hkd(today .. period_end)
        - safety_buffer

Requirements honoured here:
  * recomputed on every ledger, budget or goal change and never cached across a
    write -- this module holds no cache at all;
  * fully expandable into its five terms (FR-19) -- `SafeToSpend.terms`;
  * may be negative, in which case it is reported as over-commitment;
  * period_end defaults to the end of the current month and may be the next payday.

Pure function over a LedgerSnapshot. No database, no model (I1).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from app.engines.money import ZERO, last_of_month, money
from app.engines.types import LedgerSnapshot

GOAL_KIND = "goal"


@dataclass(frozen=True, slots=True)
class Term:
    """One line of the five-term breakdown shown in the UI (FR-19)."""

    key: str
    label: str
    amount_hkd: Decimal
    sign: int                     # +1 added, -1 subtracted
    detail: str = ""

    @property
    def signed_hkd(self) -> Decimal:
        return money(self.amount_hkd * self.sign)


@dataclass(slots=True)
class SafeToSpend:
    as_of: date
    period_end: date
    period_basis: str             # "month_end" | "next_payday"
    value_hkd: Decimal
    terms: list[Term] = field(default_factory=list)
    is_over_committed: bool = False
    daily_allowance_hkd: Decimal = ZERO
    days_remaining: int = 0

    def term(self, key: str) -> Term | None:
        for item in self.terms:
            if item.key == key:
                return item
        return None


def next_payday(snapshot: LedgerSnapshot) -> date | None:
    """The earliest scheduled income strictly after today."""
    future = [item.on for item in snapshot.income if item.on > snapshot.as_of]
    return min(future) if future else None


def compute(
    snapshot: LedgerSnapshot, *, period_end: date | None = None, basis: str | None = None
) -> SafeToSpend:
    today = snapshot.as_of

    if period_end is None:
        payday = next_payday(snapshot)
        if basis == "next_payday" and payday is not None:
            period_end = payday
        else:
            period_end = last_of_month(today)
            basis = "month_end"
    basis = basis or ("next_payday" if period_end != last_of_month(today) else "month_end")
    if period_end < today:
        period_end = today

    balances = money(snapshot.balances_hkd)
    income = money(snapshot.income_between(today, period_end))

    committed = ZERO
    goal_contributions = ZERO
    for item in snapshot.obligations:
        if not (today <= item.on <= period_end):
            continue
        if item.kind == GOAL_KIND:
            goal_contributions += item.amount_hkd
        elif not item.deferrable:
            committed += item.amount_hkd
    committed = money(committed)
    goal_contributions = money(goal_contributions)
    buffer_hkd = money(snapshot.safety_buffer)

    value = money(balances + income - committed - goal_contributions - buffer_hkd)

    days_remaining = max((period_end - today).days, 0)
    daily = money(value / Decimal(days_remaining)) if days_remaining > 0 and value > ZERO else ZERO

    return SafeToSpend(
        as_of=today,
        period_end=period_end,
        period_basis=basis or "month_end",
        value_hkd=value,
        is_over_committed=value < ZERO,
        daily_allowance_hkd=daily,
        days_remaining=days_remaining,
        terms=[
            Term(
                key="balances",
                label="What exists now",
                amount_hkd=balances,
                sign=1,
                detail="Sum of every account balance in HKD, each converted at the rate snapshotted on its transactions.",
            ),
            Term(
                key="expected_income",
                label="Expected income still to arrive",
                amount_hkd=income,
                sign=1,
                detail=f"Active income sources scheduled between {today.isoformat()} and {period_end.isoformat()}.",
            ),
            Term(
                key="committed_expenses",
                label="Committed expenses",
                amount_hkd=committed,
                sign=-1,
                detail="Rent and other declared recurring obligations that cannot be freely deferred.",
            ),
            Term(
                key="goal_contributions",
                label="Planned goal contributions",
                amount_hkd=goal_contributions,
                sign=-1,
                detail="Savings-plan obligations scheduled inside the period.",
            ),
            Term(
                key="safety_buffer",
                label="Safety buffer",
                amount_hkd=buffer_hkd,
                sign=-1,
                detail="User-configurable reserve ([D3]). Default HKD 500, bounded between 0 and one month of income.",
            ),
        ],
    )


def over_commitment_message(result: SafeToSpend) -> str:
    """Wording for the negative case. §9.8: displayed as over-commitment."""
    if not result.is_over_committed:
        return ""
    return (
        f"Over-committed by HKD {abs(result.value_hkd):,.2f} through "
        f"{result.period_end.isoformat()}. Known obligations and the safety buffer "
        f"exceed what is on hand plus what is scheduled to arrive."
    )