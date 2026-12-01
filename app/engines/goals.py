"""Savings-goal arithmetic (PRD section 9.10, `big-purchase-planner`).

One function, used by the `manage_goal` tool and by the Goals screen, so the
monthly figure the agent quotes and the figure the screen shows are the same
computation rather than two implementations that happen to agree today.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.engines.money import ZERO, money, months_between


def suggested_monthly(
    target_hkd: Decimal, saved_hkd: Decimal, deadline: date, *, today: date
) -> Decimal:
    """What must be put aside each month to reach the target by the deadline.

    A deadline inside the current month yields the whole remaining amount: asking
    for a fraction of a month would produce a figure nobody can act on.
    """
    remaining = money(max(money(target_hkd) - money(saved_hkd), ZERO))
    months_left = max(months_between(today, deadline), 1)
    return money(remaining / Decimal(months_left))


def progress_percent(target_hkd: Decimal, saved_hkd: Decimal) -> Decimal:
    target = money(target_hkd)
    if target <= ZERO:
        return ZERO
    return (money(saved_hkd) / target * 100).quantize(Decimal("0.1"))