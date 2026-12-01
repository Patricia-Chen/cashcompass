"""Date and money helpers shared by every engine.

All arithmetic in the product happens here or in the engine modules -- never in
a prompt and never in a template (NFR-01, invariant I1).
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
ZERO = Decimal("0")


def money(value: Decimal | float | int | str) -> Decimal:
    """Normalise anything to a 2 dp Decimal using banker-safe HALF_UP rounding."""
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def rate(value: Decimal | float | int | str) -> Decimal:
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    return value.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)


def first_of_month(day: date) -> date:
    return day.replace(day=1)


def last_of_month(day: date) -> date:
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def add_months(day: date, months: int) -> date:
    """Clamps to the last valid day, so 31 Jan + 1 month == 28/29 Feb."""
    total = (day.year * 12 + (day.month - 1)) + months
    year, month = divmod(total, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def months_between(start: date, end: date) -> int:
    """Whole months from start to end; negative if end precedes start."""
    return (end.year - start.year) * 12 + (end.month - start.month) - (1 if end.day < start.day else 0)


def day_range(start: date, days: int) -> list[date]:
    return [start + timedelta(days=offset) for offset in range(days)]


def median(values: list[Decimal]) -> Decimal:
    if not values:
        return ZERO
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return money(ordered[middle])
    return money((ordered[middle - 1] + ordered[middle]) / 2)


def mean(values: list[Decimal]) -> Decimal:
    if not values:
        return ZERO
    return money(sum(values, ZERO) / Decimal(len(values)))


def stdev(values: list[Decimal]) -> Decimal:
    """Population standard deviation. Two or fewer samples -> no spread claim."""
    if len(values) < 2:
        return ZERO
    average = sum(values, ZERO) / Decimal(len(values))
    variance = sum(((v - average) ** 2 for v in values), ZERO) / Decimal(len(values))
    return money(variance.sqrt())


def percent_change(previous: Decimal, current: Decimal) -> Decimal | None:
    if previous == ZERO:
        return None
    return money((current - previous) / previous * 100)


def format_hkd(value: Decimal, *, symbol: bool = True) -> str:
    """The one place HKD figures are turned into text, so every screen agrees."""
    quantised = money(value)
    sign = "-" if quantised < ZERO else ""
    digits = f"{abs(quantised):,.2f}"
    return f"{sign}HKD {digits}" if symbol else f"{sign}{digits}"