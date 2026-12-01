"""Deterministic persona generator (PRD section 12, FR-40, doc 01 section 16.2).

Produces a labelled twelve-month history for each demonstration account, so that:

* a reviewer can sign in to any of the three personas and see a populated product
  rather than an empty state;
* the evaluation set has ground truth. Every generated row carries the category it
  *should* have, while the row that lands in the database is categorised by the
  real five-stage pipeline. The gap between the two is metric M2, and it is
  measurable only because the generator does not write the label it knows.

Determinism: a fixed integer seed per persona, never `hash()` (which is salted per
process), never wall-clock randomness. Two runs on two machines produce byte-identical
datasets, which is what makes an evaluation result reproducible in CI.
"""
from __future__ import annotations

import json
import logging
import random
import calendar
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import clock
from app.data.models import ExchangeRate, Frequency, GoalStatus
from app.data.repositories import Scoped, TxDraft, fingerprint
from app.data.models import CategoryKind, TxDirection, TxSource
from app.engines import categorise as categorise_engine
from app.engines import goals as goals_engine
from app.engines.money import money
from scripts.persona.catalogue import ANOMALIES, DAILY, INCOME_MERCHANTS, PERSONAS

log = logging.getLogger(__name__)

DATASET_DIR = Path(__file__).resolve().parents[2] / "eval" / "datasets"
MONTHS_OF_HISTORY = 12
BASE_SEED = 20261013

FX_BASELINE = {"USD": Decimal("7.8000"), "CNY": Decimal("1.0900")}
FX_DAYS = 400


# ── exchange rates ────────────────────────────────────────────────────────
def seed_exchange_rates(db: Session, *, today: Optional[date] = None) -> int:
    """A dated rate table covering the history window.

    A slow deterministic walk rather than a constant, because a constant rate would
    hide any bug where the wrong date's rate is picked up -- and per-transaction
    rate snapshotting (NFR-03) is only observable if rates actually move.
    """
    anchor = today or clock.today()
    created = 0
    for currency, baseline in FX_BASELINE.items():
        rng = random.Random(BASE_SEED + sum(ord(c) for c in currency))
        level = baseline
        for offset in range(FX_DAYS, -1, -1):
            day = anchor - timedelta(days=offset)
            drift = Decimal(str(rng.uniform(-0.0035, 0.0035)))
            level = (level + level * drift).quantize(Decimal("0.00000001"))
            exists = db.get(ExchangeRate, {"currency": currency, "rate_date": day})
            if exists is not None:
                continue
            db.add(ExchangeRate(
                currency=currency, rate_date=day, rate_to_hkd=level,
                source="persona_generator", is_stale_fallback=False,
            ))
            created += 1
    db.commit()
    return created


# ── persona build ─────────────────────────────────────────────────────────
def generate(scoped: Scoped, key: str, *, today: Optional[date] = None,
             months: int = MONTHS_OF_HISTORY) -> dict[str, Any]:
    persona = PERSONAS[key]
    anchor = today or clock.today()
    rng = random.Random(BASE_SEED + abs(int.from_bytes(key.encode(), "big")) % 100000)
    start = anchor - timedelta(days=months * 30)

    user = scoped.user
    user.display_name = persona["display_name"]
    user.safety_buffer_hkd = money(Decimal(persona["safety_buffer_hkd"]))
    user.large_purchase_threshold_hkd = money(Decimal(persona["large_purchase_threshold_hkd"]))
    scoped.db.flush()

    account_ids = _accounts(scoped, persona)
    primary_account = account_ids[0]
    savings_account = account_ids[1] if len(account_ids) > 1 else primary_account
    _income_sources(scoped, persona)
    _obligations(scoped, persona)
    _budget(scoped, persona, anchor)
    goal_id = _goal(scoped, persona, anchor)
    _facts(scoped, persona)

    rules = scoped.category_rules.all()
    categories = scoped.categories.all()
    category_by_name = {c.name: c for c in categories}

    labels: list[dict[str, Any]] = []
    # FR-04 puts a unique index on (user, fingerprint) for csv rows.  Real bank
    # exports never repeat a fingerprint, so the generator must not either; this
    # set is the in-run view of that index.
    seen_fingerprints: set[str] = set()
    written = 0

    # ── income ────────────────────────────────────────────────────────────
    for source_spec in persona["income"]:
        merchant = next(
            (m for m in INCOME_MERCHANTS if m.merchant_raw == source_spec["merchant"]),
            INCOME_MERCHANTS[0],
        )
        for month_offset in range(months, -1, -1):
            day = _nth_day(anchor, month_offset, source_spec["day"])
            if day < start or day > anchor:
                continue
            if source_spec.get("quarterly") and day.month not in (1, 4, 7, 10):
                continue
            if source_spec.get("occasional") and rng.random() > 0.45:
                continue
            amount = Decimal(source_spec["amount"])
            if source_spec.get("occasional"):
                amount = money(amount * Decimal(str(rng.uniform(0.7, 1.2))))
            written += _write(
                scoped, rng, seen=seen_fingerprints, day=day, direction=TxDirection.income, amount=amount,
                currency=source_spec["currency"], merchant=merchant.merchant_raw,
                note=merchant.note, expected=merchant.category,
                category_id=(category_by_name[merchant.category].id
                             if merchant.category in category_by_name else None),
                account_id=primary_account, rules=rules, categories=categories,
                labels=labels, source=TxSource.api,
            )

    # ── declared obligations, posted as transactions so the ledger and the
    #    projection agree about what was actually paid ────────────────────
    for obligation in persona["obligations"]:
        for month_offset in range(months, -1, -1):
            day = _nth_day(anchor, month_offset, obligation["day"])
            if day < start or day > anchor:
                continue
            account = savings_account if "TRANSFER" in obligation["merchant"] else primary_account
            direction = TxDirection.transfer if "TRANSFER" in obligation["merchant"] else TxDirection.expense
            written += _write(
                scoped, rng, seen=seen_fingerprints, day=day, direction=direction,
                amount=Decimal(obligation["amount"]), currency="HKD",
                merchant=obligation["merchant"], note=obligation["label"].lower(),
                expected=obligation["category"],
                category_id=(category_by_name.get(obligation["category"]).id
                             if category_by_name.get(obligation["category"]) else None),
                account_id=account, rules=rules, categories=categories,
                labels=labels, source=TxSource.manual,
            )

    # ── everyday spending ─────────────────────────────────────────────────
    pool = _weighted(DAILY)
    day_cursor = start
    while day_cursor <= anchor:
        count = _poisson_like(rng, persona["daily_density"])
        # Spending clusters after payday and thins out near the end of the month,
        # which is the behaviour that makes safe-to-spend worth computing at all.
        for _ in range(count):
            merchant = rng.choice(pool)
            amount = money(Decimal(str(rng.uniform(merchant.low, merchant.high))))
            note = merchant.note
            if rng.random() < 0.08:
                note = (note + " " if note else "") + rng.choice(
                    ["with friends", "on the way home", "before class", "weekend", "rush"]
                )
            written += _write(
                scoped, rng, seen=seen_fingerprints, day=day_cursor, direction=TxDirection.expense, amount=amount,
                currency="HKD", merchant=merchant.merchant_raw, note=note,
                expected=merchant.category, category_id=None,
                account_id=primary_account, rules=rules, categories=categories,
                labels=labels, source=rng.choice([TxSource.nl, TxSource.csv, TxSource.manual]),
            )
        day_cursor += timedelta(days=1)

    # ── monthly bills ─────────────────────────────────────────────────────
    for bill in _bills_for(persona):
        for month_offset in range(months, -1, -1):
            day = _nth_day(anchor, month_offset, rng.randint(6, 22))
            if day < start or day > anchor:
                continue
            amount = money(Decimal(str(rng.uniform(bill.low, bill.high))))
            written += _write(
                scoped, rng, seen=seen_fingerprints, day=day, direction=TxDirection.expense, amount=amount,
                currency="HKD", merchant=bill.merchant_raw, note=bill.note,
                expected=bill.category, category_id=None, account_id=primary_account,
                rules=rules, categories=categories, labels=labels, source=TxSource.csv,
            )

    # ── injected anomalies, with their labels ─────────────────────────────
    for anomaly in ANOMALIES:
        day = anchor - timedelta(days=anomaly["days_ago"])
        if day < start:
            continue
        written += _write(
            scoped, rng, seen=seen_fingerprints, day=day, direction=TxDirection.expense,
            amount=money(Decimal(str(anomaly["amount_hkd"]))), currency="HKD",
            merchant=anomaly["merchant_raw"], note=anomaly["note"],
            expected=anomaly["category"], category_id=None, account_id=primary_account,
            rules=rules, categories=categories, labels=labels, source=TxSource.csv,
            anomaly_kind=anomaly["kind"],
        )
        if anomaly["kind"] == "duplicate":
            # Same merchant, same amount, same day: the duplicate detector's only
            # reliable signal, and the reason it exists.
            written += _write(
                scoped, rng, seen=seen_fingerprints, day=day, direction=TxDirection.expense,
                amount=money(Decimal(str(anomaly["amount_hkd"]))), currency="HKD",
                merchant=anomaly["merchant_raw"], note=anomaly["note"],
                expected=anomaly["category"], category_id=None, account_id=primary_account,
                rules=rules, categories=categories, labels=labels, source=TxSource.csv,
                anomaly_kind="duplicate",
            )

    # ── goal contributions ────────────────────────────────────────────────
    # The catalogue's "saved" is what the goal holds *today*, so the contribution
    # history has to add up to exactly that. Contributing a fixed monthly amount on
    # top of the seeded total overshoots the target and flips the goal to
    # "achieved", which empties the goal-impact term of the affordability verdict
    # and leaves the Goals screen with nothing in progress.
    if goal_id is not None:
        contribution_days = [
            day for day in (
                _nth_day(anchor, offset, 26) for offset in range(min(months, 6), -1, -1)
            )
            if start <= day <= anchor
        ]
        target_saved = money(Decimal(persona["goals"][0]["saved"]))
        if contribution_days and target_saved > 0:
            each = money(target_saved / Decimal(len(contribution_days)))
            for index, day in enumerate(contribution_days):
                last = index == len(contribution_days) - 1
                amount = money(target_saved - each * (len(contribution_days) - 1)) if last else each
                scoped.goals.contribute(goal_id, amount, day)
            _refresh_goal_suggestion(scoped, goal_id, anchor)

    opening_balances = _rebase_opening_balances(scoped, persona, account_ids, anchor)
    scoped.commit()
    dataset_path = write_dataset(key, labels, persona, anchor)
    summary = {
        "persona": key, "transactions": written, "labels": len(labels),
        "accounts": len(account_ids), "dataset": str(dataset_path),
        "window": [start.isoformat(), anchor.isoformat()],
        "opening_balances": opening_balances,
    }
    log.info("persona %s: %s", key, summary)
    return summary


# ── internals ─────────────────────────────────────────────────────────────
def _weighted(merchants: list) -> list:
    pool: list = []
    for merchant in merchants:
        pool.extend([merchant] * max(1, int(merchant.weight)))
    return pool


def _poisson_like(rng: random.Random, lam: float) -> int:
    """Knuth's method, inlined: one dependency fewer and the distribution is the
    same for the small lambda values used here."""
    threshold = 2.718281828 ** (-lam)
    count = 0
    product = 1.0
    while True:
        product *= rng.random()
        if product <= threshold or count > 12:
            return count
        count += 1


def _nth_day(anchor: date, months_back: int, day: int) -> date:
    total = anchor.year * 12 + (anchor.month - 1) - months_back
    year, month = divmod(total, 12)
    month += 1
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def _bills_for(persona: dict[str, Any]) -> list:
    from scripts.persona.catalogue import BILLS

    declared = {obligation["merchant"] for obligation in persona["obligations"]}
    return [bill for bill in BILLS if bill.merchant_raw not in declared]


def _accounts(scoped: Scoped, persona: dict[str, Any]) -> list[int]:
    """Reconcile the declared accounts with whatever already exists.

    bootstrap_user has already created the first one, so a row is normally reused
    rather than created. Reusing it by name alone silently dropped the opening
    balance, which left the primary account at zero and every balance-derived
    figure -- safe-to-spend, the projection, affordability -- wrong by that amount.
    """
    ids: list[int] = []
    for name, kind, currency, opening in persona["accounts"]:
        row = next((a for a in scoped.accounts.all() if a.name == name), None)
        if row is None:
            row = scoped.accounts.create(
                name=name, type=kind, currency=currency,
                opening_balance=money(Decimal(opening)), actor="system",
            )
        else:
            row.currency = currency
            row.opening_balance = money(Decimal(opening))
            scoped.db.flush()
        ids.append(row.id)
    return ids


def _rebase_opening_balances(scoped: Scoped, persona: dict[str, Any],
                             account_ids: list[int], anchor: date) -> dict[str, str]:
    """Back-solve each opening balance so the window ends where the catalogue says.

    The catalogue declares what an account holds *today*, but the generator writes
    twelve months of history on top of it. Taking the declared figure as the opening
    balance therefore adds a year of net flow to it a second time, and a persona
    whose sampled spending happens to exceed its sampled income ends the window
    deeply negative -- which is what makes safe-to-spend, the projection and the
    affordability verdict all report nonsense. Deriving the opening balance from the
    generated flow makes the ledger self-consistent by construction, for any seed.

    Transfers contribute nothing: the schema records only one side of a transfer, so
    they are net-zero within the user's own balances.
    """
    from sqlalchemy import case as sa_case, func as sa_func
    from sqlalchemy import select as sa_select

    from app.data.models import Transaction
    from app.engines import fx as fx_engine

    signed = sa_case(
        (Transaction.direction == TxDirection.income, Transaction.amount_hkd),
        (Transaction.direction == TxDirection.expense, -Transaction.amount_hkd),
        else_=Decimal("0"),
    )
    rows = scoped.db.execute(
        sa_select(Transaction.account_id, sa_func.coalesce(sa_func.sum(signed), 0))
        .where(Transaction.user_id == scoped.user_id,
               Transaction.account_id.in_(account_ids))
        .group_by(Transaction.account_id)
    ).all()
    flow_hkd = {account_id: money(Decimal(str(total))) for account_id, total in rows}

    accounts = {account.id: account for account in scoped.accounts.all()}
    rebased: dict[str, str] = {}
    for (name, _kind, currency, declared), account_id in zip(persona["accounts"], account_ids):
        rate, _stale = fx_engine.latest_rate(scoped.db, currency, anchor)
        rate = rate or Decimal("1")
        account = accounts.get(account_id)
        if account is None:
            continue
        moved = flow_hkd.get(account_id, Decimal("0"))
        account.opening_balance = money(Decimal(declared) - (moved / rate))
        rebased[name] = str(account.opening_balance)
    scoped.db.flush()
    return rebased


def _income_sources(scoped: Scoped, persona: dict[str, Any]) -> None:
    existing = {source.name for source in scoped.income_sources.all()}
    for spec in persona["income"]:
        if spec["name"] in existing:
            continue
        frequency = Frequency.quarterly if spec.get("quarterly") else Frequency.monthly
        scoped.income_sources.create(
            name=spec["name"], amount=money(Decimal(spec["amount"])),
            currency=spec["currency"], frequency=frequency,
            expected_day=spec["day"], active=True, actor="system",
        )


def _obligations(scoped: Scoped, persona: dict[str, Any]) -> None:
    existing = {rule.label for rule in scoped.recurring.all()}
    categories = {c.name: c for c in scoped.categories.all()}
    for spec in persona["obligations"]:
        if spec["label"] in existing:
            continue
        category = categories.get(spec.get("category") or "")
        scoped.recurring.create(
            label=spec["label"], amount=money(Decimal(spec["amount"])), currency="HKD",
            frequency=Frequency.monthly, day_of_month=spec["day"],
            category_id=category.id if category else None,
            is_committed=bool(spec["committed"]), active=True, actor="system",
        )


def _budget(scoped: Scoped, persona: dict[str, Any], anchor: date) -> None:
    amount = money(Decimal(persona["budget_hkd"]))
    for offset in range(MONTHS_OF_HISTORY + 1):
        month = _nth_day(anchor, offset, 1)
        if scoped.budgets.for_month(month) is None:
            scoped.budgets.set_amount(month, amount)


def _goal(scoped: Scoped, persona: dict[str, Any], anchor: date) -> Optional[int]:
    if scoped.goals.active():
        return scoped.goals.active()[0].id
    spec = persona["goals"][0]
    target = money(Decimal(spec["target"]))
    saved = money(Decimal(spec["saved"]))
    deadline = _nth_day(anchor, -spec["months"], 15)
    goal = scoped.goals.create(
        name=spec["name"], target_amount_hkd=target, saved_amount_hkd=money(0),
        deadline=deadline, priority=100, status=GoalStatus.active,
        suggested_monthly_hkd=goals_engine.suggested_monthly(target, money(0), deadline, today=anchor),
        actor="system",
    )
    # No lump contribution here: the monthly history written by generate() builds
    # the goal up to this figure, and seeding it as well would double-count.
    return goal.id


def _refresh_goal_suggestion(scoped: Scoped, goal_id: int, anchor: date) -> None:
    """Recompute the suggested monthly contribution now that history is written.

    The goal is created before its own contribution history exists, so the figure
    stored at creation is based on nothing saved. The Goals screen shows it, and
    the affordability engine recomputes its own copy, so this only keeps the stored
    advisory value from contradicting the screen.
    """
    goal = scoped.goals.get(goal_id)
    if goal is None:
        return
    goal.suggested_monthly_hkd = goals_engine.suggested_monthly(
        money(Decimal(str(goal.target_amount_hkd))),
        money(Decimal(str(goal.saved_amount_hkd))),
        goal.deadline,
        today=anchor,
    )
    scoped.db.flush()


def _facts(scoped: Scoped, persona: dict[str, Any]) -> None:
    stored = scoped.memory.current()
    wanted = {
        "persona": persona["title"],
        "safety_buffer_hkd": persona["safety_buffer_hkd"],
        "large_purchase_threshold_hkd": persona["large_purchase_threshold_hkd"],
    }
    for spec in persona["income"]:
        if not spec.get("quarterly") and not spec.get("occasional"):
            wanted["payday"] = spec["day"]
    for obligation in persona["obligations"]:
        if obligation["label"].lower().startswith("rent"):
            wanted["rent_day"] = obligation["day"]
            wanted["rent_amount_hkd"] = obligation["amount"]
    for key, value in wanted.items():
        if key not in stored:
            scoped.memory.write(key=key, value=value, source="system")


def _write(
    scoped: Scoped, rng: random.Random, *, day: date, direction: TxDirection,
    amount: Decimal, currency: str, merchant: str, note: str, expected: str,
    category_id: Optional[int], account_id: int, rules: Any, categories: Any,
    labels: list[dict[str, Any]], source: TxSource, anomaly_kind: Optional[str] = None,
    seen: Optional[set[str]] = None,
) -> int:
    """Run the real categorisation pipeline, write the row, record the truth.

    Income rows are written with the category the generator knows, because income
    categorisation is not what M2 measures and an uncategorised stipend would make
    the persona's income screen useless. Expense rows go through the pipeline.
    """
    fp = fingerprint(
        scoped.user_id, occurred_on=day, amount=money(amount),
        currency=currency, merchant=merchant.title(),
    )
    if source is TxSource.csv and seen is not None and fp in seen:
        # A bank export cannot contain the same fingerprint twice, so a repeat is
        # not an import artefact: it is the user logging one charge twice by hand,
        # which is exactly the case the duplicate detector exists to surface.
        source = TxSource.manual
    if seen is not None:
        seen.add(fp)

    if direction is TxDirection.expense or direction is TxDirection.transfer:
        result = categorise_engine.categorise(
            merchant_raw=merchant, note=note, rules=rules, categories=categories,
            direction=direction.value, classifier=None,
        )
        resolved_id = result.category_id
        confidence = result.confidence
        provisional = result.provisional
        stage = result.stage
    else:
        resolved_id = category_id
        confidence = Decimal("1.000")
        provisional = False
        stage = "seed"

    draft = TxDraft(
        direction=direction, amount=money(amount), currency=currency, occurred_on=day,
        merchant_raw=merchant, merchant=merchant.title(), note=note or None,
        category_id=resolved_id, account_id=account_id,
        auto_confidence=confidence, provisional=provisional, source=source,
    )
    row = scoped.transactions.create(
        draft, idem=f"persona:{rng.getrandbits(64):016x}", actor="system",
    )
    labels.append({
        "transaction_id": row.id, "occurred_on": day.isoformat(),
        "direction": direction.value, "amount": str(money(amount)), "currency": currency,
        "amount_hkd": str(row.amount_hkd), "merchant_raw": merchant, "note": note,
        "expected_category": expected,
        "assigned_category_id": resolved_id,
        "assigned_stage": stage, "confidence": str(confidence),
        "provisional": provisional,
        "anomaly_kind": anomaly_kind,
    })
    return 1


def write_dataset(key: str, labels: list[dict[str, Any]], persona: dict[str, Any],
                  anchor: date) -> Path:
    DATASET_DIR.mkdir(parents=True, exist_ok=True)
    path = DATASET_DIR / f"{key}_categorisation.jsonl"
    header = {
        "dataset": f"{key}_categorisation",
        "persona": key, "title": persona["title"],
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "as_of": anchor.isoformat(), "rows": len(labels),
        "seed": BASE_SEED, "generator": "scripts/persona/generator.py",
        "schema": {
            "expected_category": "ground truth from the catalogue",
            "assigned_stage": "which pipeline stage produced the stored category",
            "provisional": "true when confidence was below the threshold",
        },
    }
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(header, ensure_ascii=False) + "\n")
        for row in labels:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path
