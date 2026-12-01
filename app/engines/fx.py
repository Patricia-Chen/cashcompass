"""Exchange rates (PRD §9.13, decision A3).

  * a dated `exchange_rate` table refreshed daily from a free public rate API;
  * on failure the most recent stored rate is reused and the staleness recorded;
  * conversion NEVER blocks a write;
  * HKD is the fixed base and is never fetched.

Supported in v1: HKD, CNY, USD. Adding another is a data change, not a code change.
"""
from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import clock
from app.config import SUPPORTED_CURRENCIES, get_settings
from app.data.models import ExchangeRate
from app.engines.money import rate as rate_q

log = logging.getLogger(__name__)
settings = get_settings()

REQUEST_TIMEOUT = 10.0
MAX_STALE_DAYS = 7


def latest_rate(db: Session, currency: str, on: date | None = None) -> tuple[Decimal, bool]:
    """(rate_to_hkd, is_stale). Never raises; falls back to 1.0 for HKD."""
    if currency == "HKD":
        return Decimal("1"), False
    on = on or clock.today()
    row = db.execute(
        select(ExchangeRate.rate_to_hkd, ExchangeRate.rate_date, ExchangeRate.is_stale_fallback)
        .where(ExchangeRate.currency == currency, ExchangeRate.rate_date <= on)
        .order_by(ExchangeRate.rate_date.desc())
        .limit(1)
    ).first()
    if row is None:
        # No rate at all yet. 1.0 keeps writes working (§9.13: never blocks a write)
        # and the figure is flagged so the UI can say the rate is missing.
        log.warning("no exchange rate for %s; falling back to 1.0", currency)
        return Decimal("1"), True
    age_days = (on - row[1]).days
    return rate_q(Decimal(str(row[0]))), bool(row[2]) or age_days > MAX_STALE_DAYS


def to_hkd(db: Session, amount: Decimal, currency: str, on: date | None = None) -> Decimal:
    if currency == "HKD":
        return amount
    applied, _ = latest_rate(db, currency, on)
    return amount * applied


def refresh(db: Session, *, today: date | None = None) -> dict[str, object]:
    """Daily 03:00 job. Fetches HKD-based rates and upserts today's rows.

    frankfurter.app is quoted in EUR by default, so we ask for HKD as the base
    and invert, giving a direct `1 unit -> HKD` rate.
    """
    today = today or clock.today()
    targets = sorted(SUPPORTED_CURRENCIES - {"HKD"})
    result: dict[str, object] = {"date": today.isoformat(), "updated": [], "reused": [], "errors": []}

    payload: dict[str, float] | None = None
    for attempt_url in (
        f"{settings.fx_api_url}/latest?base=HKD&symbols={','.join(targets)}",
        f"{settings.fx_api_url}/latest?base=HKD",
    ):
        try:
            response = httpx.get(attempt_url, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            body = response.json()
            rates = body.get("rates") or {}
            if rates:
                payload = {code: float(value) for code, value in rates.items()}
                break
        except Exception as exc:  # noqa: BLE001 - a failed refresh must never raise
            log.warning("fx fetch failed for %s: %s", attempt_url, exc)
            result["errors"].append(str(exc))  # type: ignore[union-attr]

    for currency in targets:
        existing = db.scalars(
            select(ExchangeRate).where(
                ExchangeRate.currency == currency, ExchangeRate.rate_date == today
            )
        ).first()
        raw = (payload or {}).get(currency)
        if raw and raw > 0:
            # API returns HKD -> currency; we store currency -> HKD.
            value = rate_q(Decimal(1) / Decimal(str(raw)))
            if existing is None:
                db.add(ExchangeRate(currency=currency, rate_date=today, rate_to_hkd=value,
                                    source="frankfurter", is_stale_fallback=False))
            else:
                existing.rate_to_hkd = value
                existing.is_stale_fallback = False
                existing.fetched_at = datetime.now(UTC)
            result["updated"].append(currency)  # type: ignore[union-attr]
        else:
            # §9.13: reuse the most recent stored rate and record the staleness.
            previous = db.execute(
                select(ExchangeRate).where(ExchangeRate.currency == currency)
                .order_by(ExchangeRate.rate_date.desc()).limit(1)
            ).scalar_one_or_none()
            if previous is not None:
                if existing is None:
                    db.add(ExchangeRate(currency=currency, rate_date=today,
                                        rate_to_hkd=previous.rate_to_hkd, source="fallback",
                                        is_stale_fallback=True))
                else:
                    existing.is_stale_fallback = True
                result["reused"].append(currency)  # type: ignore[union-attr]
            else:
                result["errors"].append(f"{currency}: no rate available and none stored")  # type: ignore[union-attr]
    db.flush()
    return result


def staleness_report(db: Session) -> list[dict[str, object]]:
    today = clock.today()
    out: list[dict[str, object]] = []
    for currency in sorted(SUPPORTED_CURRENCIES):
        if currency == "HKD":
            continue
        applied, stale = latest_rate(db, currency, today)
        row = db.execute(
            select(ExchangeRate.rate_date).where(ExchangeRate.currency == currency)
            .order_by(ExchangeRate.rate_date.desc()).limit(1)
        ).scalar_one_or_none()
        out.append({
            "currency": currency, "rate_to_hkd": str(applied), "stale": stale,
            "as_of": row.isoformat() if row else None,
            "age_days": (today - row).days if row else None,
        })
    return out
