"""Anomaly detection (PRD §9.11).

Rule- and statistics-based, **never model-based**, so every result is explainable
and testable (metric M6).

| Anomaly        | Rule                                                                    |
|----------------|-------------------------------------------------------------------------|
| Duplicate      | same normalised merchant and same HKD amount within 48 hours            |
| Unusual amount | amount > mean + 3 sigma for that category over the trailing six months, |
|                | subject to a minimum absolute floor                                     |

Removed from v1 [D6]: new-subscription detection, recurring price-increase
detection, missing-expected-income detection, and the capture-gap heuristic.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Sequence

from sqlalchemy import func, select

from app import clock
from app.data.models import Transaction, TxDirection
from app.data.repositories import Scoped
from app.engines.categorise import normalise_merchant
from app.engines.money import ZERO, mean, money, stdev

DUPLICATE_WINDOW_HOURS = 48
SIGMA_MULTIPLIER = Decimal("3")
SIX_MONTHS_DAYS = 183
# Below this a "mean + 3 sigma" finding is noise, not a signal (§9.11 floor).
MIN_UNUSUAL_AMOUNT_HKD = Decimal("100")
MIN_SAMPLES_FOR_SIGMA = 5

ANOMALY_DUPLICATE = "duplicate_charge"
ANOMALY_UNUSUAL = "unusual_amount"


@dataclass(frozen=True, slots=True)
class Anomaly:
    kind: str
    transaction_id: int
    occurred_on: date
    amount_hkd: Decimal
    currency: str
    merchant: str | None
    category_id: int | None
    explanation: str
    evidence: dict[str, object]

    def as_tool_data(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "transaction_id": self.transaction_id,
            "occurred_on": self.occurred_on.isoformat(),
            "amount_hkd": str(self.amount_hkd),
            "currency": self.currency,
            "merchant": self.merchant,
            "category_id": self.category_id,
            "explanation": self.explanation,
            "evidence": self.evidence,
        }


def detect(scoped: Scoped, *, window_days: int = 30, as_of: date | None = None) -> list[Anomaly]:
    today = as_of or clock.today()
    window_start = today - timedelta(days=window_days)
    history_start = today - timedelta(days=SIX_MONTHS_DAYS)
    db = scoped.db
    user_id = scoped.user_id

    rows = db.scalars(
        select(Transaction)
        .where(
            Transaction.user_id == user_id,
            Transaction.direction == TxDirection.expense,
            Transaction.occurred_on >= history_start,
            Transaction.occurred_on <= today,
        )
        .order_by(Transaction.occurred_on, Transaction.id)
    ).all()

    findings: list[Anomaly] = []
    findings.extend(_duplicates(rows, window_start))
    findings.extend(_unusual_amounts(rows, window_start))
    return sorted(findings, key=lambda item: (item.occurred_on, item.transaction_id), reverse=True)


def _duplicates(rows: Sequence[Transaction], window_start: date) -> list[Anomaly]:
    """Same normalised merchant and same HKD amount within 48 hours."""
    out: list[Anomaly] = []
    by_key: dict[tuple[str, Decimal], list[Transaction]] = defaultdict(list)
    for row in rows:
        merchant = normalise_merchant(row.merchant or row.merchant_raw)
        if not merchant:
            continue
        by_key[(merchant, money(Decimal(str(row.amount_hkd))))].append(row)

    for (merchant, amount), group in by_key.items():
        if len(group) < 2:
            continue
        for index, current in enumerate(group):
            if current.occurred_on < window_start:
                continue
            for other in group[:index]:
                gap = (current.occurred_on - other.occurred_on).days
                if 0 <= gap * 24 <= DUPLICATE_WINDOW_HOURS:
                    out.append(
                        Anomaly(
                            kind=ANOMALY_DUPLICATE,
                            transaction_id=current.id,
                            occurred_on=current.occurred_on,
                            amount_hkd=money(Decimal(str(current.amount_hkd))),
                            currency=current.currency,
                            merchant=current.merchant or current.merchant_raw,
                            category_id=current.category_id,
                            explanation=(
                                f"Two charges of HKD {amount:,.2f} at '{merchant}' "
                                f"{gap} day(s) apart, inside the {DUPLICATE_WINDOW_HOURS}-hour "
                                f"duplicate window."
                            ),
                            evidence={
                                "matched_transaction_id": other.id,
                                "matched_date": other.occurred_on.isoformat(),
                                "gap_days": gap,
                                "window_hours": DUPLICATE_WINDOW_HOURS,
                                "normalised_merchant": merchant,
                            },
                        )
                    )
                    break
    return out


def _unusual_amounts(rows: Sequence[Transaction], window_start: date) -> list[Anomaly]:
    """amount > mean + 3 sigma for that category over the trailing six months."""
    by_category: dict[int | None, list[Decimal]] = defaultdict(list)
    for row in rows:
        by_category[row.category_id].append(money(Decimal(str(row.amount_hkd))))

    thresholds: dict[int | None, tuple[Decimal, Decimal, int]] = {}
    for category_id, values in by_category.items():
        if len(values) < MIN_SAMPLES_FOR_SIGMA:
            continue
        average = mean(values)
        spread = stdev(values)
        if spread <= ZERO:
            continue
        thresholds[category_id] = (average, average + SIGMA_MULTIPLIER * spread, len(values))

    out: list[Anomaly] = []
    for row in rows:
        if row.occurred_on < window_start:
            continue
        threshold = thresholds.get(row.category_id)
        if threshold is None:
            continue
        average, ceiling, samples = threshold
        amount = money(Decimal(str(row.amount_hkd)))
        if amount > ceiling and amount >= MIN_UNUSUAL_AMOUNT_HKD:
            out.append(
                Anomaly(
                    kind=ANOMALY_UNUSUAL,
                    transaction_id=row.id,
                    occurred_on=row.occurred_on,
                    amount_hkd=amount,
                    currency=row.currency,
                    merchant=row.merchant or row.merchant_raw,
                    category_id=row.category_id,
                    explanation=(
                        f"HKD {amount:,.2f} exceeds mean + 3 sigma for this category "
                        f"(mean HKD {average:,.2f}, threshold HKD {ceiling:,.2f}, "
                        f"computed from {samples} transactions over the trailing six months)."
                    ),
                    evidence={
                        "category_mean_hkd": str(average),
                        "threshold_hkd": str(ceiling),
                        "sigma_multiplier": str(SIGMA_MULTIPLIER),
                        "sample_count": samples,
                        "window_days": SIX_MONTHS_DAYS,
                    },
                )
            )
    return out
