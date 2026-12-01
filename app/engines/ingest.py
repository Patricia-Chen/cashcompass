"""Statement import: parse a CSV, map its columns, de-duplicate against the
ledger and stage the result for review (PRD US-1.3, S5, FR-04).

Everything here is deterministic and model-free. The file is parsed with the
standard `csv` module, columns are matched by header name, dates and amounts are
parsed with explicit fallbacks, and a row is a duplicate when its fingerprint
(user, date, amount, currency, merchant) already exists in the ledger. Nothing is
written until the user confirms on the import screen, and the confirmed write goes
through the same de-duplicating `create()` the rest of the ledger uses, so an
import can never double-insert (backstopped by the unique csv-fingerprint index).
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from dateutil import parser as date_parser
from sqlalchemy import select

from app.data.models import Transaction, TxDirection, TxSource
from app.data.repositories import Scoped, TxDraft, fingerprint
from app.engines.money import money

# Candidate header names per target field, matched against a normalised header
# (lower-case, punctuation collapsed to spaces). Ordered most-specific first; a
# source column is claimed by at most one target field.
_HEADER_HINTS: dict[str, tuple[str, ...]] = {
    "date": ("transaction date", "posting date", "posted date", "value date",
             "trans date", "date"),
    "debit": ("debit", "withdrawal", "paid out", "outflow", "money out", "withdrawn"),
    "credit": ("credit", "deposit", "paid in", "inflow", "money in", "lodgement"),
    "amount": ("transaction amount", "amount", "net amount"),
    "description": ("description", "merchant", "payee", "narrative", "particulars",
                    "details", "detail", "memo", "reference", "counterparty"),
    "category": ("category", "merchant category", "mcc description"),
    "currency": ("currency", "ccy"),
    "account": ("account name", "account number", "account"),
}
_SUPPORTED_CURRENCIES = {"HKD", "CNY", "USD"}


@dataclass(slots=True)
class ImportRow:
    line_no: int
    raw: dict[str, str]
    draft: Optional[TxDraft] = None
    fingerprint: Optional[str] = None
    is_duplicate: bool = False
    error: Optional[str] = None


@dataclass(slots=True)
class ImportPreview:
    file_name: str
    headers: list[str]
    mapping: dict[str, Optional[str]]
    rows: list[ImportRow] = field(default_factory=list)
    adapter: str = "generic-csv"

    @property
    def read(self) -> int:
        return len(self.rows)

    @property
    def failed(self) -> int:
        return sum(1 for r in self.rows if r.error is not None)

    @property
    def duplicate(self) -> int:
        return sum(1 for r in self.rows if r.error is None and r.is_duplicate)

    @property
    def new(self) -> int:
        return sum(1 for r in self.rows if r.error is None and not r.is_duplicate)


@dataclass(frozen=True, slots=True)
class ImportResult:
    read: int
    inserted: int
    skipped: int
    failed: int


def _normalise(header: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (header or "").lower()).strip()


def parse_csv(text: str) -> tuple[list[str], list[dict[str, str]]]:
    """Return (headers, row-dicts). The delimiter is sniffed so comma, semicolon
    and tab separated exports all work; a sniff failure falls back to a comma."""
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    headers = [h for h in (reader.fieldnames or []) if h is not None and str(h).strip()]
    rows: list[dict[str, str]] = []
    for raw in reader:
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items() if k}
        if any(row.values()):
            rows.append(row)
    return headers, rows


def detect_mapping(headers: list[str]) -> dict[str, Optional[str]]:
    """Match each target field to a source column by normalised header name."""
    normalised = {h: _normalise(h) for h in headers}
    mapping: dict[str, Optional[str]] = {}
    claimed: set[str] = set()
    for target, hints in _HEADER_HINTS.items():
        found: Optional[str] = None
        for hint in hints:
            for header, norm in normalised.items():
                if header in claimed:
                    continue
                if norm == hint or (len(hint) > 4 and hint in norm):
                    found = header
                    break
            if found:
                break
        mapping[target] = found
        if found:
            claimed.add(found)
    return mapping


def _parse_amount(raw: Optional[str]) -> Optional[Decimal]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    negative = text.startswith("(") and text.endswith(")")
    cleaned = re.sub(r"[^0-9.\-+]", "", text.replace("(", "").replace(")", ""))
    cleaned = cleaned.strip()
    if not cleaned or cleaned in {".", "-", "+", "-.", "+."}:
        return None
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    return -value if negative else value


def _parse_date(raw: Optional[str]) -> Optional[date]:
    if raw is None or not str(raw).strip():
        return None
    text = str(raw).strip()
    for dayfirst in (True, False):
        try:
            return date_parser.parse(text, dayfirst=dayfirst).date()
        except (ValueError, OverflowError):
            continue
    try:
        return date_parser.parse(text, fuzzy=True).date()
    except (ValueError, OverflowError):
        return None


def _cell(row: dict[str, str], column: Optional[str]) -> Optional[str]:
    if not column:
        return None
    value = row.get(column)
    return value if value not in (None, "") else None


def build_preview(file_name: str, text: str, scoped: Scoped, *,
                  mapping_override: Optional[dict[str, Optional[str]]] = None,
                  default_direction: TxDirection = TxDirection.expense) -> ImportPreview:
    """Parse + map + de-duplicate a statement file into a reviewable preview."""
    headers, rows = parse_csv(text)
    mapping = detect_mapping(headers)
    if mapping_override:
        for key, value in mapping_override.items():
            mapping[key] = value or None
    preview = ImportPreview(file_name=file_name, headers=headers, mapping=mapping)
    if not headers:
        return preview

    user_id = scoped.user_id
    seen: set[str] = set()
    staged: list[ImportRow] = []
    for index, row in enumerate(rows, start=2):  # line 1 is the header
        item = ImportRow(line_no=index, raw=row)
        staged.append(item)
        occurred_on = _parse_date(_cell(row, mapping.get("date")))
        if occurred_on is None:
            item.error = "could not read a date"
            continue

        direction, amount = _resolve_amount(row, mapping, default_direction)
        if amount is None or amount <= 0:
            item.error = "no usable amount"
            continue
        amount = money(amount)

        description = _cell(row, mapping.get("description")) or "(imported)"
        currency = (_cell(row, mapping.get("currency")) or "HKD").upper()[:3]
        if currency not in _SUPPORTED_CURRENCIES:
            currency = "HKD"
        category_name = _cell(row, mapping.get("category"))
        category = scoped.categories.by_name(category_name) if category_name else None

        item.draft = TxDraft(
            direction=direction, amount=amount, currency=currency, occurred_on=occurred_on,
            merchant_raw=description[:200], merchant=description[:120],
            category_id=category.id if category else None,
            category_name=category.name if category else None,
            source=TxSource.csv,
        )
        fp = fingerprint(user_id, occurred_on=occurred_on, amount=amount,
                         currency=currency, merchant=item.draft.merchant)
        item.fingerprint = fp
        if fp in seen:
            item.is_duplicate = True  # repeated within the same file
        seen.add(fp)

    preview.rows = staged
    _mark_existing_duplicates(scoped, preview)
    return preview


def _resolve_amount(row: dict[str, str], mapping: dict[str, Optional[str]],
                    default_direction: TxDirection) -> tuple[TxDirection, Optional[Decimal]]:
    debit = _parse_amount(_cell(row, mapping.get("debit")))
    credit = _parse_amount(_cell(row, mapping.get("credit")))
    if debit is not None and abs(debit) > 0:
        return TxDirection.expense, abs(debit)
    if credit is not None and abs(credit) > 0:
        return TxDirection.income, abs(credit)
    amount = _parse_amount(_cell(row, mapping.get("amount")))
    if amount is None:
        return default_direction, None
    if amount < 0:
        return TxDirection.expense, abs(amount)
    if amount > 0:
        # A positive amount with no debit/credit split is ambiguous; a statement
        # import is overwhelmingly spending, so default to expense unless the sign
        # said otherwise. Income rows come through the credit/debit columns.
        return default_direction, amount
    return default_direction, None


def _mark_existing_duplicates(scoped: Scoped, preview: ImportPreview) -> None:
    fps = {r.fingerprint for r in preview.rows if r.fingerprint}
    if not fps:
        return
    existing = set(scoped.db.scalars(
        select(Transaction.dedup_fingerprint).where(
            Transaction.user_id == scoped.user_id,
            Transaction.dedup_fingerprint.in_(fps),
        )
    ).all())
    for row in preview.rows:
        if row.fingerprint and row.fingerprint in existing:
            row.is_duplicate = True


def commit(scoped: Scoped, preview: ImportPreview, *, batch_id: int,
           actor: str = "user") -> ImportResult:
    """Insert the non-duplicate rows under an import batch. Idempotent: the
    fingerprint doubles as the idempotency key, so re-committing the same preview
    returns the original rows rather than inserting twice."""
    inserted = skipped = failed = 0
    for row in preview.rows:
        if row.error is not None or row.draft is None:
            failed += 1
            continue
        if row.is_duplicate:
            skipped += 1
            continue
        scoped.transactions.create(
            row.draft, idem=f"csv:{row.fingerprint}", actor=actor, import_batch_id=batch_id,
        )
        inserted += 1
    scoped.commit()
    return ImportResult(read=preview.read, inserted=inserted, skipped=skipped, failed=failed)
