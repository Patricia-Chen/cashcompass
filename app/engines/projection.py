"""90-day cashflow projection (PRD §9.9).

A single deterministic path. No sampling and no uncertainty band: with a few
months of history a sampled band conveys false precision at real cost, and the
assumption panel instead states the trailing window actually used so the reader
can judge confidence directly.

Pure function over a LedgerSnapshot. No database, no model (I1).
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from app.engines.money import ZERO, day_range, mean, median, money, stdev
from app.engines.types import LedgerSnapshot, Obligation, ProjectionAssumption

TRAILING_DAYS = 56          # 8 weeks, per §9.9
MIN_DAYS_FOR_HISTORY = 7      # below this the base is zero and the panel says so
MIN_MONTHS_FOR_SEASONALITY = 6
OUTLIER_SIGMA = Decimal("3")  # same threshold the anomaly rule uses (§9.11)


@dataclass(frozen=True, slots=True)
class ProjectedDay:
    on: date
    balance_hkd: Decimal
    income_hkd: Decimal
    obligations_hkd: Decimal
    discretionary_hkd: Decimal


@dataclass(slots=True)
class Projection:
    as_of: date
    horizon_days: int
    days: list[ProjectedDay] = field(default_factory=list)
    opening_balance_hkd: Decimal = ZERO
    first_shortfall_date: date | None = None       # first day below the safety buffer
    first_zero_date: date | None = None            # first day below zero
    min_balance_hkd: Decimal = ZERO
    min_balance_date: date | None = None
    assumptions: list[ProjectionAssumption] = field(default_factory=list)
    daily_discretionary_estimate: Decimal = ZERO

    @property
    def closing_balance_hkd(self) -> Decimal:
        return self.days[-1].balance_hkd if self.days else self.opening_balance_hkd

    def balance_on(self, day: date) -> Decimal | None:
        for entry in self.days:
            if entry.on == day:
                return entry.balance_hkd
        return None

    def shortfall_within(self, days: int) -> bool:
        """Used by the shortfall_7d alert (PRD §9.5)."""
        if self.first_shortfall_date is None:
            return False
        return (self.first_shortfall_date - self.as_of).days <= days


@dataclass(frozen=True, slots=True)
class DiscretionaryModel:
    """The history-derived part of the projection, exposed for the assumption panel."""

    base_daily: Decimal
    weekday_factors: dict[int, Decimal]
    month_factors: dict[int, Decimal]
    window_start: date
    window_end: date
    days_with_data: int
    outliers_excluded: int
    seasonality_applied: bool

    def estimate(self, day: date) -> Decimal:
        factor = self.weekday_factors.get(day.weekday(), Decimal("1"))
        if self.seasonality_applied:
            factor = factor * self.month_factors.get(day.month, Decimal("1"))
        return money(self.base_daily * factor)


def _drop_outliers(values: list[Decimal]) -> tuple[list[Decimal], int]:
    """Exclude days beyond mean + 3 sigma, so one large purchase does not
    permanently inflate every future day (§9.9 'excluding flagged outliers')."""
    if len(values) < 8:
        return values, 0
    average = mean(values)
    spread = stdev(values)
    if spread == ZERO:
        return values, 0
    ceiling = average + OUTLIER_SIGMA * spread
    kept = [value for value in values if value <= ceiling]
    return kept, len(values) - len(kept)


def build_discretionary_model(snapshot: LedgerSnapshot) -> DiscretionaryModel:
    window_end = snapshot.as_of - timedelta(days=1)
    window_start = window_end - timedelta(days=TRAILING_DAYS - 1)

    series: list[Decimal] = []
    days_with_data = 0
    for day in day_range(window_start, TRAILING_DAYS):
        value = snapshot.discretionary_by_day.get(day, ZERO)
        if value > ZERO:
            days_with_data += 1
        series.append(value)

    kept, dropped = _drop_outliers(series)
    base = median(kept) if len(kept) >= MIN_DAYS_FOR_HISTORY else ZERO

    # Day-of-week factor from the same window (§9.9).
    by_weekday: dict[int, list[Decimal]] = defaultdict(list)
    for offset, value in enumerate(kept):
        day = window_start + timedelta(days=offset)
        by_weekday[day.weekday()].append(value)
    overall_mean = mean(kept) if kept else ZERO
    weekday_factors: dict[int, Decimal] = {}
    if base > ZERO and overall_mean > ZERO:
        for weekday, values in by_weekday.items():
            weekday_mean = mean(values)
            ratio = weekday_mean / overall_mean
            # Clamp so a single odd week cannot zero out or quadruple a day.
            weekday_factors[weekday] = max(Decimal("0.3"), min(Decimal("3.0"), money(ratio)))
    else:
        weekday_factors = {weekday: Decimal("1") for weekday in range(7)}

    # Month-of-year factor only with at least six months of history (§9.9).
    month_factors: dict[int, Decimal] = {}
    seasonality = False
    if snapshot.history_start is not None:
        months_available = (snapshot.as_of.year - snapshot.history_start.year) * 12 + (
            snapshot.as_of.month - snapshot.history_start.month
        )
        if months_available >= MIN_MONTHS_FOR_SEASONALITY and base > ZERO:
            by_month: dict[int, list[Decimal]] = defaultdict(list)
            for day, value in snapshot.discretionary_by_day.items():
                by_month[day.month].append(value)
            if len(by_month) >= MIN_MONTHS_FOR_SEASONALITY:
                grand_mean = mean([v for values in by_month.values() for v in values])
                if grand_mean > ZERO:
                    for month, values in by_month.items():
                        ratio = mean(values) / grand_mean
                        month_factors[month] = max(
                            Decimal("0.5"), min(Decimal("2.0"), money(ratio))
                        )
                    seasonality = bool(month_factors)

    return DiscretionaryModel(
        base_daily=base,
        weekday_factors=weekday_factors,
        month_factors=month_factors or {m: Decimal("1") for m in range(1, 13)},
        window_start=window_start,
        window_end=window_end,
        days_with_data=days_with_data,
        outliers_excluded=dropped,
        seasonality_applied=seasonality,
    )


def project(snapshot: LedgerSnapshot, horizon_days: int = 90) -> Projection:
    """Roll the balance forward one day at a time, exactly as §9.9 specifies."""
    model = build_discretionary_model(snapshot)

    income_by_day: dict[date, Decimal] = defaultdict(lambda: ZERO)
    for item in snapshot.income:
        income_by_day[item.on] += item.amount_hkd
    obligation_by_day: dict[date, Decimal] = defaultdict(lambda: ZERO)
    for item in snapshot.obligations:
        obligation_by_day[item.on] += item.amount_hkd

    result = Projection(
        as_of=snapshot.as_of,
        horizon_days=horizon_days,
        opening_balance_hkd=money(snapshot.balances_hkd),
        daily_discretionary_estimate=model.base_daily,
    )

    balance = money(snapshot.balances_hkd)
    result.min_balance_hkd = balance
    result.min_balance_date = snapshot.as_of

    for day in day_range(snapshot.as_of, horizon_days):
        income = money(income_by_day.get(day, ZERO))
        obligations = money(obligation_by_day.get(day, ZERO))
        discretionary = model.estimate(day) if day > snapshot.as_of else ZERO
        balance = money(balance + income - obligations - discretionary)

        result.days.append(
            ProjectedDay(
                on=day, balance_hkd=balance, income_hkd=income,
                obligations_hkd=obligations, discretionary_hkd=discretionary,
            )
        )
        if balance < result.min_balance_hkd:
            result.min_balance_hkd = balance
            result.min_balance_date = day
        if result.first_shortfall_date is None and balance < snapshot.safety_buffer:
            result.first_shortfall_date = day
        if result.first_zero_date is None and balance < ZERO:
            result.first_zero_date = day

    result.assumptions = _assumptions(snapshot, model, horizon_days)
    return result


def _assumptions(
    snapshot: LedgerSnapshot, model: DiscretionaryModel, horizon_days: int
) -> list[ProjectionAssumption]:
    """Read-only assumption list (FR-21). States the window actually used, so a
    reader can judge confidence without an uncertainty band."""
    out = [
        ProjectionAssumption(
            label="Opening balance",
            value=f"HKD {snapshot.balances_hkd:,.2f}",
            basis="Sum of all account balances as of today, converted at the rate snapshotted on each transaction.",
        ),
        ProjectionAssumption(
            label="Horizon",
            value=f"{horizon_days} days from {snapshot.as_of.isoformat()}",
            basis="Fixed product horizon (FR-21).",
        ),
        ProjectionAssumption(
            label="Scheduled income",
            value=f"{len(snapshot.income)} expected receipts",
            basis="Active income sources expanded by frequency and expected day. Stopped sources are excluded.",
        ),
        ProjectionAssumption(
            label="Committed outflows",
            value=f"{len(snapshot.obligations)} scheduled obligations",
            basis="Recurring rules and planned goal contributions, expanded over the horizon.",
        ),
        ProjectionAssumption(
            label="Daily discretionary base",
            value=f"HKD {model.base_daily:,.2f} per day",
            basis=(
                f"Median daily discretionary spend over {model.window_start.isoformat()} to "
                f"{model.window_end.isoformat()} (trailing 8 weeks, {model.days_with_data} days "
                f"with activity, {model.outliers_excluded} outlier days excluded)."
            ),
        ),
        ProjectionAssumption(
            label="Day-of-week adjustment",
            value="applied" if model.base_daily > ZERO else "not applied",
            basis="Per-weekday factor from the same trailing window, clamped to 0.3x-3.0x.",
        ),
        ProjectionAssumption(
            label="Seasonal adjustment",
            value="applied" if model.seasonality_applied else "not applied",
            basis=(
                "Month-of-year factor from the same window."
                if model.seasonality_applied
                else "Omitted: fewer than six months of history (§9.9)."
            ),
        ),
        ProjectionAssumption(
            label="Safety buffer",
            value=f"HKD {snapshot.safety_buffer:,.2f}",
            basis="User-configurable (Settings). The shortfall date is the first day the balance falls below it.",
        ),
    ]
    if snapshot.fx_stale:
        out.append(
            ProjectionAssumption(
                label="Stale exchange rates",
                value=", ".join(snapshot.fx_stale),
                basis="The rate API was unreachable; the most recent stored rate was reused (§9.13).",
            )
        )
    if model.base_daily == ZERO:
        out.append(
            ProjectionAssumption(
                label="Thin history",
                value="no discretionary baseline",
                basis=(
                    "Fewer than seven days of recorded discretionary spend in the trailing window, "
                    "so future discretionary spend is projected as zero. The projection therefore "
                    "only reflects scheduled income and obligations. Record more transactions to tighten it."
                ),
            )
        )
    return out