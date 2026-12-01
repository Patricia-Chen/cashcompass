"""Affordability engine semantics (PRD section 9.10).

Pure-function tests: no database and no model, because `simulate` takes a
`LedgerSnapshot` and returns a result. They pin the property that makes the
verdict mean anything -- the simulated purchase has to actually move the money.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.engines import affordability
from app.engines.types import GoalPlan, LedgerSnapshot

AS_OF = date(2026, 10, 13)
PURCHASE_ON = date(2026, 10, 20)


def _snapshot(balances: str) -> LedgerSnapshot:
    """A ledger with cash, one active goal and nothing else, so every figure in
    the result is attributable to the purchase under test."""
    return LedgerSnapshot(
        as_of=AS_OF,
        balances_hkd=Decimal(balances),
        safety_buffer=Decimal("500"),
        goals=[
            GoalPlan(
                goal_id=1, name="New laptop", target_hkd=Decimal("9000"),
                saved_hkd=Decimal("1200"), deadline=date(2027, 6, 15),
                suggested_monthly_hkd=Decimal("975"),
            )
        ],
    )


def test_a_simulated_purchase_reduces_safe_to_spend_by_its_amount() -> None:
    """Regression: the purchase was appended to the cloned snapshot as a
    *deferrable* obligation. `projection.project` counts every obligation whatever
    the flag says, but `safe_to_spend.compute` skips deferrable non-goal items, so
    the two engines disagreed about the same snapshot and `safe_to_spend_after`
    equalled `safe_to_spend_before` for any amount. Section 9.10 returns that field
    precisely so the user can see the purchase move it.
    """
    result = affordability.simulate(
        _snapshot("10000"), amount=Decimal("4000"), currency="HKD",
        fx_rate=Decimal("1"), on=PURCHASE_ON,
    )
    assert result.safe_to_spend_before == Decimal("9500")
    assert result.safe_to_spend_after == Decimal("5500")
    assert result.safe_to_spend_after == result.safe_to_spend_before - Decimal("4000")


def test_a_purchase_beyond_safe_to_spend_produces_a_quantified_goal_impact() -> None:
    """The funding gap is derived from `safe_to_spend_after`, so while the purchase
    left that figure untouched the gap was always zero: `_goal_impacts` could only
    ever take its "unaffected" branch and the `reduce_goal` alternative was
    unreachable. Both are required outputs of section 9.10.
    """
    result = affordability.simulate(
        _snapshot("9000"), amount=Decimal("9000"), currency="HKD",
        fx_rate=Decimal("1"), on=PURCHASE_ON,
    )
    assert result.safe_to_spend_after < Decimal("0")
    assert result.funding_gap_hkd > Decimal("0")

    assert result.goal_impacts, "an active goal must appear in goal_impacts"
    impact = result.goal_impacts[0]
    assert impact.name == "New laptop"
    assert impact.months_delayed >= 1
    assert impact.contribution_reduction_hkd > Decimal("0")

    assert result.verdict != affordability.Verdict.affordable
    assert any(alt.kind == "reduce_goal" for alt in result.alternatives)


def test_a_small_purchase_leaves_the_goal_alone() -> None:
    """The converse, so the test above is not passing by accident: a purchase that
    fits must not invent a delay."""
    result = affordability.simulate(
        _snapshot("10000"), amount=Decimal("500"), currency="HKD",
        fx_rate=Decimal("1"), on=PURCHASE_ON,
    )
    assert result.funding_gap_hkd == Decimal("0")
    assert all(impact.months_delayed == 0 for impact in result.goal_impacts)


def test_a_foreign_currency_amount_is_converted_before_it_is_simulated() -> None:
    """Every engine works in HKD (NFR-03), so the rate is applied before the
    snapshot is cloned rather than afterwards."""
    result = affordability.simulate(
        _snapshot("10000"), amount=Decimal("100"), currency="USD",
        fx_rate=Decimal("7.8"), on=PURCHASE_ON,
    )
    assert result.amount_hkd == Decimal("780")
    assert result.safe_to_spend_after == result.safe_to_spend_before - Decimal("780")
