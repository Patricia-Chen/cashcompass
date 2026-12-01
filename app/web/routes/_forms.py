"""Shared helpers for the Budgets and Goals screens.

Kept together because both screens write money amounts parsed from a form, and a
form is exactly where a `float` tends to sneak in. Both go through `money()` so the
value stored is a 2 dp Decimal (NFR-01).
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from fastapi import Request
from app import clock
from app.web.json import JsonResponse

from app.engines.money import money
from app.guards import limits


def amount(raw: Optional[str]) -> Optional[Decimal]:
    if raw is None or not raw.strip():
        return None
    try:
        return money(Decimal(raw.replace(",", "").strip()))
    except (InvalidOperation, ValueError):
        return None


def month(raw: Optional[str]) -> date:
    if raw and len(raw.strip()) >= 7:
        try:
            return datetime.strptime(raw.strip()[:7], "%Y-%m").date()
        except ValueError:
            pass
    return clock.today().replace(day=1)


def future_date(raw: Optional[str]) -> Optional[date]:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


def limited(request: Request, user_id: int) -> Optional[JSONResponse]:
    """Mutating routes are rate limited per user and per IP (NFR-13)."""
    result = limits.check_rate_limit(
        user_id=user_id, ip=request.client.host if request.client else "unknown",
        bucket="mutating", limit=limits.MUTATING_LIMIT, window=60,
    )
    return None if result.allowed else JsonResponse({"error": "rate_limited"}, status_code=429)


def error_redirect(path: str, message: str) -> str:
    return f"{path}?error={message.replace(' ', '+')}"
