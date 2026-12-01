"""Ledger tools: capture, edit, query and aggregate (PRD §9.2).

Every figure these tools return is computed by application code over stored rows
(NFR-01). The model chooses tools and narrates results; it never produces a number.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Optional

from pydantic import Field, field_validator

from app import clock
from app.agent import confirm as confirm_store
from app.agent import nlparse
from app.agent.schemas import Envelope, ToolArgs, ToolContext, money_str
from app.agent.tools.registry import tool
from app.config import get_settings
from app.data.models import TxDirection, TxSource
from app.data.repositories import TxDraft
from app.engines import categorise as categorise_engine
from app.engines import fx as fx_engine
from app.engines.money import first_of_month, format_hkd, last_of_month, money

log = logging.getLogger(__name__)
settings = get_settings()

DirectionName = Literal["income", "expense", "transfer"]
SourceName = Literal["nl", "receipt", "csv", "manual", "api"]
PeriodName = Literal["this_month", "last_month", "last_7_days", "last_30_days",
                     "last_90_days", "year_to_date"]


def _today() -> date:
    return clock.today()


def _parse_period(period: str, month: Optional[str]) -> tuple[date, date, str]:
    """Resolve a period expression to an inclusive date range."""
    today = _today()
    if month:
        try:
            anchor = datetime.strptime(month[:7], "%Y-%m").date()
        except ValueError as exc:
            raise ValueError(f"month must be YYYY-MM, got {month!r}") from exc
        return first_of_month(anchor), last_of_month(anchor), anchor.strftime("%B %Y")
    if period == "this_month":
        return first_of_month(today), last_of_month(today), today.strftime("%B %Y")
    if period == "last_month":
        anchor = first_of_month(today) - timedelta(days=1)
        return first_of_month(anchor), last_of_month(anchor), anchor.strftime("%B %Y")
    if period == "last_7_days":
        return today - timedelta(days=6), today, "the last 7 days"
    if period == "last_30_days":
        return today - timedelta(days=29), today, "the last 30 days"
    if period == "last_90_days":
        return today - timedelta(days=89), today, "the last 90 days"
    if period == "year_to_date":
        return date(today.year, 1, 1), today, f"{today.year} to date"
    return first_of_month(today), last_of_month(today), today.strftime("%B %Y")


def _resolve_range(period: Optional[str], month: Optional[str],
                   since: Optional[date], until: Optional[date]) -> tuple[date, date, str]:
    if since and until:
        return since, until, f"{since.isoformat()} to {until.isoformat()}"
    if month:
        return _parse_period("this_month", month)
    if period:
        return _parse_period(period, None)
    today = _today()
    return first_of_month(today), last_of_month(today), today.strftime("%B %Y")


def _model_available() -> bool:
    from app.llm import client

    return client.is_available()


def _model_parse(text: str, *, today: date) -> Optional[dict[str, Any]]:
    """Structured model parse. Returns None on any failure so the caller falls back."""
    import json as _json

    from app.llm import client

    prompt = (
        "Extract one financial transaction from the user's sentence. Today is "
        f"{today.isoformat()}. Respond with JSON only, using these keys: direction "
        "(income|expense|transfer), amount (number, positive), currency (HKD|CNY|USD), "
        "occurred_on (YYYY-MM-DD), merchant (short English name or null). "
        "If a field is not stated, use null. Never invent a value.\n\n"
        f"Sentence: {text}"
    )
    try:
        result = client.complete(
            messages=[{"role": "user", "content": prompt}],
            tier="parse", temperature=0.0, max_tokens=200, timeout=15.0,
        )
    except Exception as exc:  # noqa: BLE001 - degradation is the designed behaviour
        log.info("model parse unavailable, using rule parser: %s", exc)
        return None
    raw = result.content.strip()
    if "{" not in raw or "}" not in raw:
        return None
    try:
        payload = _json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
    except ValueError:
        return None
    out: dict[str, Any] = {}
    if payload.get("direction") in {"income", "expense", "transfer"}:
        out["direction"] = payload["direction"]
    try:
        if payload.get("amount") is not None:
            out["amount"] = money_str(money(Decimal(str(payload["amount"]))))
    except (InvalidOperation, ValueError, ArithmeticError):
        pass
    if payload.get("currency") in {"HKD", "CNY", "USD"}:
        out["currency"] = payload["currency"]
    if payload.get("occurred_on"):
        try:
            out["occurred_on"] = datetime.strptime(
                str(payload["occurred_on"])[:10], "%Y-%m-%d"
            ).date().isoformat()
        except ValueError:
            pass
    if payload.get("merchant"):
        out["merchant"] = str(payload["merchant"])[:120]
        out.setdefault("merchant_raw", str(payload["merchant"])[:200])
    return out or None


def _categorise_for(ctx: ToolContext, draft: dict[str, Any]) -> categorise_engine.Categorisation:
    scoped = ctx.scoped
    return categorise_engine.categorise(
        merchant_raw=draft.get("merchant_raw"),
        note=draft.get("note"),
        rules=scoped.category_rules.all(),
        categories=scoped.categories.all(),
        direction=draft.get("direction") or "expense",
        classifier=None,  # stage 4 wired in Phase 5; stages 1-3 and 5 already work
    )


def _display(value: Any) -> str:
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if hasattr(value, "value"):
        return str(value.value)
    return "(empty)" if value is None else str(value)


def _serialisable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if hasattr(value, "value"):
        return value.value
    return value


def _to_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


# ── parse_natural_transaction ─────────────────────────────────────────────
class ParseNaturalArgs(ToolArgs):
    text: str = Field(min_length=1, max_length=2000,
                      description="One English sentence describing a transaction.")


@tool(
    "parse_natural_transaction",
    "Parse one English sentence into a structured transaction draft. Returns the "
    "draft with per-field confidence, or a needs_clarification list naming exactly "
    "which fields are missing. Never guesses a missing amount.",
    args=ParseNaturalArgs,
    kind="parse", model_tier="parse",
)
def parse_natural_transaction(ctx: ToolContext, args: ParseNaturalArgs) -> Envelope:
    parsed = nlparse.parse(args.text, today=_today())

    draft: dict[str, Any] = {
        "direction": parsed.direction,
        "amount": money_str(parsed.amount) if parsed.amount is not None else None,
        "currency": parsed.currency,
        "occurred_on": parsed.occurred_on.isoformat() if parsed.occurred_on else None,
        "merchant_raw": parsed.merchant_raw,
        "merchant": parsed.merchant,
        "note": parsed.note,
        "source": "nl",
    }
    confidence = {
        "amount": round(parsed.amount_confidence, 3),
        "date": round(parsed.date_confidence, 3),
        "direction": 0.92 if parsed.direction else 0.0,
        "merchant": 0.85 if parsed.merchant else 0.0,
    }
    engine_used = "rule_based"

    # Prefer the model when one is configured; the rule parser stays the
    # fallback and the evaluation baseline (NFR-08).
    if _model_available():
        upgraded = _model_parse(args.text, today=_today())
        if upgraded is not None:
            draft.update({k: v for k, v in upgraded.items() if v is not None})
            engine_used = "model"

    if draft["amount"] is None or draft["direction"] is None:
        return Envelope.ambiguous(
            "One or more required fields could not be determined from that sentence.",
            needs_clarification=parsed.needs_clarification or ["amount", "direction"],
            draft=draft, field_confidence=confidence, parse_engine=engine_used,
        )

    categorisation = _categorise_for(ctx, draft)
    draft["category_id"] = categorisation.category_id
    draft["category_name"] = categorisation.category_name
    draft["auto_confidence"] = str(categorisation.confidence)
    draft["provisional"] = categorisation.provisional

    return Envelope.ok(
        {
            "draft": draft,
            "field_confidence": confidence,
            "categorisation": categorisation.as_tool_data(),
            "needs_clarification": parsed.needs_clarification,
        },
        parse_engine=engine_used,
        requires_confirmation=True,
        confirm_hint=("Show the draft to the user and ask them to confirm before calling "
                      "record_transaction."),
    )


# ── record_transaction ────────────────────────────────────────────────────
class DraftModel(ToolArgs):
    direction: DirectionName
    amount: Decimal = Field(gt=0, le=Decimal("10000000"))
    currency: Literal["HKD", "CNY", "USD"] = "HKD"
    occurred_on: Optional[date] = None
    merchant_raw: Optional[str] = Field(default=None, max_length=200)
    merchant: Optional[str] = Field(default=None, max_length=120)
    note: Optional[str] = Field(default=None, max_length=500)
    category_id: Optional[int] = None
    # Display only, and deliberately not persisted: parse_natural_transaction
    # returns it so the confirmation card can name the category in plain English.
    # record_transaction re-derives the name from category_id, which is the only
    # field that reaches the database, so a stale name can never be stored.
    category_name: Optional[str] = Field(default=None, max_length=80)
    account_id: Optional[int] = None
    auto_confidence: Optional[Decimal] = Field(default=None, ge=0, le=1)
    provisional: bool = False
    source: SourceName = "nl"


class RecordArgs(ToolArgs):
    draft: DraftModel
    confirm_token: Optional[str] = Field(
        default=None,
        description="Required to actually write. Omit on the first call to obtain a diff and a token.",
    )
    reason: Optional[str] = Field(default=None, max_length=200)


@tool(
    "record_transaction",
    "Persist a transaction draft. Calling without confirm_token returns the diff "
    "and a single-use token instead of writing; the user must confirm, then the "
    "tool is called again with that token (FR-31, §9.6).",
    args=RecordArgs,
    kind="write", writes=True,
)
def record_transaction(ctx: ToolContext, args: RecordArgs) -> Envelope:
    draft = args.draft
    scoped = ctx.scoped
    occurred_on = draft.occurred_on or _today()

    if draft.category_id is None:
        categorisation = _categorise_for(ctx, draft.model_dump(mode="python"))
        category_id = categorisation.category_id
        category_name = categorisation.category_name
        confidence = categorisation.confidence
        provisional = categorisation.provisional
    else:
        category_id = draft.category_id
        category = scoped.categories.get(category_id)
        category_name = category.name if category else None
        confidence = draft.auto_confidence
        provisional = bool(draft.provisional)

    rate, stale = fx_engine.latest_rate(scoped.db, draft.currency, occurred_on)
    amount_hkd = money(draft.amount * rate)

    diff: dict[str, Any] = {
        "operation": "create transaction",
        "fields": {
            "direction": draft.direction,
            "amount": f"{draft.amount:.2f} {draft.currency}",
            "amount_hkd": format_hkd(amount_hkd),
            "occurred_on": occurred_on.isoformat(),
            "merchant": draft.merchant or draft.merchant_raw or "(none)",
            "category": category_name or "Uncategorised",
            "account_id": draft.account_id or "(default account)",
        },
        "warnings": [],
    }
    if provisional:
        diff["warnings"].append(
            "Category confidence is below the threshold, so this will be marked provisional "
            "and excluded from category analytics until confirmed."
        )
    if stale:
        diff["warnings"].append(
            f"The {draft.currency} exchange rate is stale or missing; the most recent "
            "stored rate was used (§9.13)."
        )
    threshold = Decimal(str(scoped.user.large_purchase_threshold_hkd))
    if amount_hkd >= threshold:
        diff["warnings"].append(
            "This is at or above the large-purchase threshold, so an affordability check "
            "will be offered in the same thread (FR-23)."
        )

    if args.confirm_token is None:
        pending = confirm_store.issue(
            user_id=ctx.user_id, tool="record_transaction",
            payload={
                "draft": draft.model_dump(mode="json"),
                "category_id": category_id,
                "auto_confidence": str(confidence) if confidence is not None else None,
                "provisional": provisional, "fx_rate": str(rate), "reason": args.reason,
            },
            diff=diff,
        )
        return Envelope.ok(
            {"pending_write": {"tool": "record_transaction", "diff": diff,
                               "confirm_token": pending.token,
                               "idempotency_key": pending.idempotency_key}},
            requires_confirmation=True,
        )

    pending = confirm_store.consume(ctx.user_id, args.confirm_token)
    if pending is None or pending.tool != "record_transaction":
        return Envelope.failed(
            "The confirmation token is invalid, expired or already used. Call "
            "record_transaction again without a token to get a fresh diff."
        )

    payload = pending.payload
    tx_draft = TxDraft(
        direction=TxDirection(payload["draft"]["direction"]),
        amount=money(Decimal(str(payload["draft"]["amount"]))),
        currency=payload["draft"]["currency"],
        occurred_on=occurred_on,
        merchant_raw=payload["draft"].get("merchant_raw"),
        merchant=payload["draft"].get("merchant"),
        note=payload["draft"].get("note"),
        category_id=payload.get("category_id"),
        account_id=payload["draft"].get("account_id"),
        auto_confidence=(Decimal(str(payload["auto_confidence"]))
                         if payload.get("auto_confidence") else None),
        provisional=bool(payload.get("provisional")),
        source=TxSource(payload["draft"].get("source") or "nl"),
    )
    row = scoped.transactions.create(
        tx_draft, idem=pending.idempotency_key,
        actor=("agent" if ctx.session_id else "user"),
        fx_rate=Decimal(str(payload["fx_rate"])),
    )
    scoped.commit()

    data = {
        "transaction_id": row.id,
        "amount": f"{row.amount:.2f} {row.currency}",
        "amount_hkd": format_hkd(Decimal(str(row.amount_hkd))),
        "occurred_on": row.occurred_on.isoformat(),
        "category": category_name or "Uncategorised",
        "provisional": row.provisional,
        "idempotency_key": pending.idempotency_key,
        "reversible_until": (datetime.now() + timedelta(hours=24)).isoformat(timespec="seconds"),
    }
    meta: dict[str, Any] = {"committed": True}
    if amount_hkd >= threshold and row.direction is TxDirection.expense:
        meta["offer_affordability_check"] = True
        meta["affordability_hint"] = (
            "This expense is at or above the large-purchase threshold. Offer to run "
            "simulate_purchase for it in the same thread (FR-23). This is an in-thread "
            "offer, not a notification."
        )
    return Envelope.ok(data, **meta)

# ── update / delete ───────────────────────────────────────────────────────
class UpdateArgs(ToolArgs):
    transaction_id: int = Field(gt=0)
    patch: dict[str, Any] = Field(
        min_length=1,
        description="Fields to change. Allowed: occurred_on, amount, currency, merchant, "
                    "merchant_raw, note, category_id, account_id, direction, provisional, "
                    "user_confirmed.",
    )
    confirm_token: Optional[str] = None
    reason: Optional[str] = Field(default=None, max_length=200)

    @field_validator("patch")
    @classmethod
    def _allowed_keys(cls, value: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "occurred_on", "amount", "currency", "merchant", "merchant_raw", "note",
            "category_id", "account_id", "provisional", "user_confirmed", "direction",
        }
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise ValueError(f"fields not editable: {', '.join(unknown)}")
        return value


def _coerce_patch(raw: dict[str, Any]) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    for key, value in raw.items():
        if key == "occurred_on":
            patch[key] = _to_date(value)
        elif key == "amount" and value is not None:
            patch[key] = money(Decimal(str(value)))
        elif key == "direction" and isinstance(value, str):
            patch[key] = TxDirection(value)
        elif key in {"provisional", "user_confirmed"}:
            patch[key] = bool(value)
        else:
            patch[key] = value
    return patch


@tool(
    "update_transaction",
    "Edit an existing ledger row. Returns a diff and a single-use confirm token; "
    "the write only happens when the tool is called again with that token.",
    args=UpdateArgs,
    kind="write", writes=True,
)
def update_transaction(ctx: ToolContext, args: UpdateArgs) -> Envelope:
    scoped = ctx.scoped
    row = scoped.transactions.get(args.transaction_id)
    if row is None:
        return Envelope.insufficient(
            f"No transaction with id {args.transaction_id} belongs to this account."
        )

    patch = _coerce_patch(args.patch)
    before = {key: getattr(row, key, None) for key in patch}
    diff = {
        "operation": f"update transaction #{row.id}",
        "fields": {
            key: {"before": _display(before[key]), "after": _display(value)}
            for key, value in patch.items()
        },
        "warnings": [],
    }

    if args.confirm_token is None:
        pending = confirm_store.issue(
            user_id=ctx.user_id, tool="update_transaction",
            payload={"transaction_id": row.id,
                     "patch": {k: _serialisable(v) for k, v in patch.items()},
                     "reason": args.reason},
            diff=diff,
        )
        return Envelope.ok(
            {"pending_write": {"tool": "update_transaction", "diff": diff,
                               "confirm_token": pending.token}},
            requires_confirmation=True,
        )

    pending = confirm_store.consume(ctx.user_id, args.confirm_token)
    if pending is None or pending.tool != "update_transaction":
        return Envelope.failed("The confirmation token is invalid, expired or already used.")
    updated = scoped.transactions.update(
        pending.payload["transaction_id"], _coerce_patch(pending.payload["patch"]), actor="agent"
    )
    scoped.commit()
    return Envelope.ok(
        {"transaction_id": updated.id,
         "amount_hkd": format_hkd(Decimal(str(updated.amount_hkd))),
         "occurred_on": updated.occurred_on.isoformat(),
         "merchant": updated.merchant or updated.merchant_raw,
         "category_id": updated.category_id},
        committed=True,
    )


class DeleteArgs(ToolArgs):
    transaction_id: int = Field(gt=0)
    confirm_token: Optional[str] = None
    reason: Optional[str] = Field(default=None, max_length=200)


@tool(
    "delete_transaction",
    "Delete a ledger row. Returns a diff and a single-use confirm token first. "
    "Deletion is audited with its before-image and reversible for 24 hours (NFR-16).",
    args=DeleteArgs,
    kind="write", writes=True,
)
def delete_transaction(ctx: ToolContext, args: DeleteArgs) -> Envelope:
    scoped = ctx.scoped
    row = scoped.transactions.get(args.transaction_id)
    if row is None:
        return Envelope.insufficient(
            f"No transaction with id {args.transaction_id} belongs to this account."
        )
    diff = {
        "operation": f"delete transaction #{row.id}",
        "fields": {
            "amount": f"{row.amount:.2f} {row.currency}",
            "amount_hkd": format_hkd(Decimal(str(row.amount_hkd))),
            "occurred_on": row.occurred_on.isoformat(),
            "merchant": row.merchant or row.merchant_raw or "(none)",
        },
        "warnings": ["This removes the row from the ledger. It stays recoverable for "
                     "24 hours via the audit log."],
    }
    if args.confirm_token is None:
        pending = confirm_store.issue(
            user_id=ctx.user_id, tool="delete_transaction",
            payload={"transaction_id": row.id, "reason": args.reason}, diff=diff,
        )
        return Envelope.ok(
            {"pending_write": {"tool": "delete_transaction", "diff": diff,
                               "confirm_token": pending.token}},
            requires_confirmation=True,
        )
    pending = confirm_store.consume(ctx.user_id, args.confirm_token)
    if pending is None or pending.tool != "delete_transaction":
        return Envelope.failed("The confirmation token is invalid, expired or already used.")
    deleted_id = scoped.transactions.delete(
        pending.payload["transaction_id"], actor="agent", reason=pending.payload.get("reason")
    )
    scoped.commit()
    return Envelope.ok(
        {"deleted_transaction_id": deleted_id,
         "reversible_until": (datetime.now() + timedelta(hours=24)).isoformat(timespec="seconds")},
        committed=True,
    )


# ── query_transactions ────────────────────────────────────────────────────
class QueryArgs(ToolArgs):
    since: Optional[date] = None
    until: Optional[date] = None
    period: Optional[PeriodName] = None
    month: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}$")
    category_id: Optional[int] = None
    category_name: Optional[str] = None
    account_id: Optional[int] = None
    direction: Optional[DirectionName] = None
    merchant: Optional[str] = Field(default=None, max_length=120)
    min_amount_hkd: Optional[Decimal] = Field(default=None, ge=0)
    max_amount_hkd: Optional[Decimal] = Field(default=None, ge=0)
    provisional_only: bool = False
    uncategorised_only: bool = False
    limit: int = Field(default=50, ge=1, le=500)


@tool(
    "query_transactions",
    "Structured ledger query. Returns the matching rows AND the filter that was "
    "executed, so any figure can be traced back to the records behind it (P4). "
    "The model supplies filters only; the SQL is built by code.",
    args=QueryArgs,
    kind="read",
)
def query_transactions(ctx: ToolContext, args: QueryArgs) -> Envelope:
    scoped = ctx.scoped
    since, until, label = _resolve_range(args.period, args.month, args.since, args.until)
    category_id = args.category_id
    if category_id is None and args.category_name:
        category = scoped.categories.by_name(args.category_name)
        if category is None:
            return Envelope.insufficient(
                f"No category named '{args.category_name}' exists in this taxonomy.",
                known_categories=[c.name for c in scoped.categories.all()],
            )
        category_id = category.id

    rows = scoped.transactions.list(
        since=since, until=until, category_id=category_id, account_id=args.account_id,
        direction=TxDirection(args.direction) if args.direction else None,
        merchant=args.merchant, min_amount_hkd=args.min_amount_hkd,
        max_amount_hkd=args.max_amount_hkd, provisional_only=args.provisional_only,
        uncategorised_only=args.uncategorised_only, limit=args.limit,
    )
    total_hkd = money(sum((Decimal(str(r.amount_hkd)) for r in rows), Decimal("0")))
    executed = {
        "user_scope": ctx.user_id, "since": since.isoformat(), "until": until.isoformat(),
        "category_id": category_id, "account_id": args.account_id, "direction": args.direction,
        "merchant": args.merchant, "min_amount_hkd": _display(args.min_amount_hkd),
        "max_amount_hkd": _display(args.max_amount_hkd),
        "provisional_only": args.provisional_only,
        "uncategorised_only": args.uncategorised_only, "limit": args.limit,
    }
    if not rows:
        return Envelope.insufficient(
            f"No transactions match that filter for {label}.", executed_query=executed, count=0
        )
    return Envelope.ok(
        {
            "period_label": label, "count": len(rows),
            "total_hkd": money_str(total_hkd), "total_display": format_hkd(total_hkd),
            "transactions": [
                {
                    "id": r.id, "occurred_on": r.occurred_on.isoformat(),
                    "direction": r.direction.value, "amount": f"{r.amount:.2f}",
                    "currency": r.currency, "amount_hkd": money_str(Decimal(str(r.amount_hkd))),
                    "merchant": r.merchant or r.merchant_raw,
                    "category": r.category.name if r.category else None,
                    "category_id": r.category_id, "note": r.note,
                    "provisional": r.provisional, "source": r.source.value,
                }
                for r in rows
            ],
        },
        executed_query=executed, truncated=len(rows) >= args.limit,
    )


# ── aggregate_spending ────────────────────────────────────────────────────
class AggregateArgs(ToolArgs):
    group_by: Literal["category", "merchant", "month", "day", "account"] = "category"
    period: Optional[PeriodName] = "this_month"
    month: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}$")
    since: Optional[date] = None
    until: Optional[date] = None
    direction: DirectionName = "expense"
    include_per_currency_breakdown: bool = False


@tool(
    "aggregate_spending",
    "Totals and counts in HKD, grouped by category, merchant, month, day or account. "
    "Pure code arithmetic over stored rows (NFR-01). Set "
    "include_per_currency_breakdown for the original-currency split (§9.13).",
    args=AggregateArgs,
    kind="compute",
)
def aggregate_spending(ctx: ToolContext, args: AggregateArgs) -> Envelope:
    scoped = ctx.scoped
    since, until, label = _resolve_range(args.period, args.month, args.since, args.until)
    direction = TxDirection(args.direction)

    if args.group_by == "category":
        grouped = scoped.transactions.group_hkd(direction=direction, since=since, until=until)
        buckets = [
            {"key": category_id, "label": name or "Uncategorised",
             "total_hkd": money_str(total), "count": count}
            for category_id, name, total, count in grouped
        ]
    else:
        rows = scoped.transactions.list(since=since, until=until, direction=direction, limit=500)
        merged: dict[str, list[Decimal]] = {}
        key_of: dict[str, Any] = {}
        account_names = {a.id: a.name for a in scoped.accounts.all()}
        for row in rows:
            if args.group_by == "merchant":
                key = (row.merchant or row.merchant_raw or "(unknown)").strip() or "(unknown)"
            elif args.group_by == "month":
                key = row.occurred_on.strftime("%Y-%m")
            elif args.group_by == "day":
                key = row.occurred_on.isoformat()
            else:
                key = str(row.account_id)
                key_of[key] = account_names.get(row.account_id, f"account #{row.account_id}")
            merged.setdefault(key, []).append(Decimal(str(row.amount_hkd)))
        ordered = sorted(merged.items(), key=lambda kv: (sum(kv[1], Decimal("0")), kv[0]), reverse=True)
        if args.group_by in {"month", "day"}:
            ordered = sorted(merged.items(), key=lambda kv: kv[0])
        buckets = [
            {"key": None, "label": key_of.get(key, key),
             "total_hkd": money_str(money(sum(values, Decimal("0")))), "count": len(values)}
            for key, values in ordered
        ]

    grand_total = money(sum((Decimal(b["total_hkd"]) for b in buckets), Decimal("0")))
    if not buckets:
        return Envelope.insufficient(
            f"No {args.direction} records for {label}, so there is nothing to aggregate.",
            period_label=label,
        )

    data: dict[str, Any] = {
        "period_label": label, "since": since.isoformat(), "until": until.isoformat(),
        "direction": args.direction, "group_by": args.group_by,
        "total_hkd": money_str(grand_total), "total_display": format_hkd(grand_total),
        "bucket_count": len(buckets), "buckets": buckets[:50],
    }
    if args.include_per_currency_breakdown:
        rows = scoped.transactions.list(since=since, until=until, direction=direction, limit=500)
        per_currency: dict[str, Decimal] = {}
        for row in rows:
            per_currency[row.currency] = per_currency.get(row.currency, Decimal("0")) + Decimal(str(row.amount))
        data["per_currency"] = [
            {"currency": code, "total": money_str(money(total))}
            for code, total in sorted(per_currency.items())
        ]
        data["base_currency"] = "HKD"

    # Share of total is computed here so the model never divides (I1).
    if grand_total > 0:
        for bucket in data["buckets"]:
            share = (Decimal(bucket["total_hkd"]) / grand_total * 100).quantize(Decimal("0.1"))
            bucket["share_percent"] = str(share)
    return Envelope.ok(data)
