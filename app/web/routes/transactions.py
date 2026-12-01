"""Transactions (S4): filter, inline edit, category correction, review queue.

Two rules shape this module:

* Every write goes through the scoped repository, so it is audited and reversible
  for 24 hours (NFR-16, A9). There is no direct ORM write here.
* A category correction only becomes a learned rule when the user explicitly asks
  for it ([D8]). Correcting one row is not consent to change every future row, so
  the checkbox defaults to off and the confirmation is recorded in the audit log.

Categorisation is never done by the model here either: the same five-stage
pipeline the agent's tools use runs inside `TransactionRepo.create`.
"""
from __future__ import annotations

import logging
import secrets
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from app import clock
from app.web.json import JsonResponse

from app.auth.deps import CurrentUser, CsrfDep, ScopedDep
from app.data.models import CategoryKind, RuleSource, TxDirection, TxSource
from app.data.repositories import TxDraft
from app.guards import limits
from app.web.render import render, redirect_back

log = logging.getLogger(__name__)
router = APIRouter(prefix="/transactions", tags=["transactions"])

PAGE_SIZE = 50


def _decimal(raw: Optional[str]) -> Optional[Decimal]:
    if raw is None or not raw.strip():
        return None
    try:
        return Decimal(raw.replace(",", "").strip()).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def _date(raw: Optional[str]) -> Optional[date]:
    if not raw or not raw.strip():
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


def _filters(
    since: Optional[str], until: Optional[str], category: Optional[int],
    account: Optional[int], direction: Optional[str], merchant: Optional[str],
    min_amount: Optional[str], max_amount: Optional[str],
    provisional: bool, uncategorised: bool,
) -> dict[str, Any]:
    out: dict[str, Any] = {"limit": PAGE_SIZE}
    if since:
        out["since"] = _date(since)
    if until:
        out["until"] = _date(until)
    if category:
        out["category_id"] = category
    if account:
        out["account_id"] = account
    if direction in ("income", "expense", "transfer"):
        out["direction"] = TxDirection(direction)
    if merchant:
        out["merchant"] = merchant.strip()
    low, high = _decimal(min_amount), _decimal(max_amount)
    if low is not None:
        out["min_amount_hkd"] = low
    if high is not None:
        out["max_amount_hkd"] = high
    if provisional:
        out["provisional_only"] = True
    if uncategorised:
        out["uncategorised_only"] = True
    return {key: value for key, value in out.items() if value is not None}


@router.get("", response_class=HTMLResponse)
def list_transactions(
    request: Request, user: CurrentUser, scoped: ScopedDep,
    since: Optional[str] = Query(default=None), until: Optional[str] = Query(default=None),
    category: Optional[int] = Query(default=None), account: Optional[int] = Query(default=None),
    direction: Optional[str] = Query(default=None), merchant: Optional[str] = Query(default=None),
    min_amount: Optional[str] = Query(default=None), max_amount: Optional[str] = Query(default=None),
    provisional: bool = Query(default=False), uncategorised: bool = Query(default=False),
    review: Optional[str] = Query(default=None), page: int = Query(default=1, ge=1),
) -> Any:
    if review == "uncategorised":
        uncategorised = True
    if review == "provisional":
        provisional = True
    query = _filters(since, until, category, account, direction, merchant,
                     min_amount, max_amount, provisional, uncategorised)
    query["offset"] = (page - 1) * PAGE_SIZE
    rows = scoped.transactions.list(**query)

    expense_categories = [c for c in scoped.categories.all() if c.kind is CategoryKind.expense]
    return render(
        request, "transactions.html", active="transactions", scoped=scoped,
        rows=rows, accounts=scoped.accounts.all(), categories=scoped.categories.all(),
        expense_categories=expense_categories,
        filters={
            "since": since or "", "until": until or "", "category": category or "",
            "account": account or "", "direction": direction or "", "merchant": merchant or "",
            "min_amount": min_amount or "", "max_amount": max_amount or "",
            "provisional": provisional, "uncategorised": uncategorised, "page": page,
        },
        has_more=len(rows) == PAGE_SIZE,
        review=review,
    )



@router.post("")
def create_transaction(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    direction: str = Form(default="expense"), amount: str = Form(min_length=1, max_length=20),
    currency: str = Form(default="HKD"), occurred_on: Optional[str] = Form(default=None),
    merchant: Optional[str] = Form(default=None, max_length=120),
    note: Optional[str] = Form(default=None, max_length=500),
    category_id: Optional[int] = Form(default=None), account_id: Optional[int] = Form(default=None),
) -> Any:
    limit = _limit(request, user.id)
    if limit is not None:
        return limit

    value = _decimal(amount)
    if value is None or value <= 0:
        return _back_with_error(request, "Amount must be a positive number.")
    try:
        parsed_direction = TxDirection(direction)
    except ValueError:
        return _back_with_error(request, "Direction must be income, expense or transfer.")
    currency_code = (currency or "HKD").strip().upper()
    if currency_code not in {"HKD", "CNY", "USD"}:
        return _back_with_error(request, "Currency must be HKD, CNY or USD.")

    draft = TxDraft(
        direction=parsed_direction, amount=value, currency=currency_code,
        occurred_on=_date(occurred_on) or clock.today(),
        merchant=(merchant or "").strip() or None, merchant_raw=(merchant or "").strip() or None,
        note=(note or "").strip() or None,
        category_id=category_id or None, account_id=account_id or None,
        source=TxSource.manual,
    )
    scoped.transactions.create(draft, idem=f"manual:{secrets.token_urlsafe(12)}", actor="user")
    scoped.commit()
    return RedirectResponse(redirect_back(request, "/transactions"), status_code=303)


@router.post("/{transaction_id:int}")
def update_transaction(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    transaction_id: int,
    amount: Optional[str] = Form(default=None), occurred_on: Optional[str] = Form(default=None),
    merchant: Optional[str] = Form(default=None), note: Optional[str] = Form(default=None),
    category_id: Optional[int] = Form(default=None), account_id: Optional[int] = Form(default=None),
    provisional: Optional[str] = Form(default=None),
    learn_rule: Optional[str] = Form(default=None),
) -> Any:
    limit = _limit(request, user.id)
    if limit is not None:
        return limit
    row = scoped.transactions.get(transaction_id)
    if row is None:
        return _back_with_error(request, "That transaction no longer exists.")

    patch: dict[str, Any] = {}
    value = _decimal(amount) if amount else None
    if value is not None and value > 0:
        patch["amount"] = value
    changed_date = _date(occurred_on)
    if changed_date is not None:
        patch["occurred_on"] = changed_date
    if merchant is not None and merchant.strip():
        patch["merchant"] = merchant.strip()
        patch["merchant_raw"] = merchant.strip()
    if note is not None:
        patch["note"] = note.strip() or None
    if category_id:
        patch["category_id"] = int(category_id)
        # Confirming a category removes the "not sure" flag; that is the point of
        # the review queue (FR-09).
        patch["provisional"] = False
    if account_id:
        patch["account_id"] = int(account_id)
    if provisional is not None and not category_id:
        patch["provisional"] = provisional == "on"

    if not patch:
        return _back_with_error(request, "Nothing to change.")

    scoped.transactions.update(transaction_id, patch, actor="user")

    # [D8]: a correction becomes a rule only when the user asks for it.
    if category_id and learn_rule == "on":
        merchant_name = patch.get("merchant") or row.merchant
        if merchant_name:
            scoped.category_rules.learn(
                merchant=merchant_name, category_id=int(category_id), source=RuleSource.user
            )
            log.info("learned rule merchant=%s category=%s", merchant_name, category_id)

    scoped.commit()
    return RedirectResponse(redirect_back(request, "/transactions"), status_code=303)


@router.post("/{transaction_id:int}/delete")
def delete_transaction(
    request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
    transaction_id: int, reason: Optional[str] = Form(default=None, max_length=200),
) -> Any:
    limit = _limit(request, user.id)
    if limit is not None:
        return limit
    if scoped.transactions.get(transaction_id) is None:
        return JsonResponse({"ok": False, "error": "no such transaction"}, status_code=404)
    scoped.transactions.delete(transaction_id, actor="user", reason=reason)
    scoped.commit()
    if request.headers.get("HX-Request"):
        return JsonResponse({"ok": True, "deleted": transaction_id})
    return RedirectResponse(redirect_back(request, "/transactions"), status_code=303)


def _limit(request: Request, user_id: int) -> Optional[JSONResponse]:
    result = limits.check_rate_limit(
        user_id=user_id, ip=request.client.host if request.client else "unknown",
        bucket="mutating", limit=limits.MUTATING_LIMIT, window=60,
    )
    if result.allowed:
        return None
    return JsonResponse({"error": "rate_limited"}, status_code=429)


def _back_with_error(request: Request, message: str) -> Any:
    if request.headers.get("HX-Request"):
        return JsonResponse({"ok": False, "error": message}, status_code=422)
    target = redirect_back(request, "/transactions")
    separator = "&" if "?" in target else "?"
    return RedirectResponse(f"{target}{separator}error={message.replace(' ', '+')}", status_code=303)
