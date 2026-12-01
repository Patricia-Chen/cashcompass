"""Pure-function coverage for the CSV import engine (app/engines/ingest.py).

The de-duplication query and the commit both need a database, so they are covered
by the live smoke run; these tests pin the deterministic parsing that decides what
a row *means* -- delimiter sniffing, column mapping, amount and date parsing and
direction inference -- which is where an import silently corrupting the ledger
would start.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.data.models import TxDirection
from app.engines import ingest


def test_parse_csv_sniffs_semicolon_delimiter() -> None:
    headers, rows = ingest.parse_csv("Date;Description;Amount\n2026-10-01;Coffee;-4.50\n")
    assert headers == ["Date", "Description", "Amount"]
    assert rows == [{"Date": "2026-10-01", "Description": "Coffee", "Amount": "-4.50"}]


def test_parse_csv_skips_blank_rows() -> None:
    _headers, rows = ingest.parse_csv("Date,Amount\n2026-10-01,5.00\n,\n\n2026-10-02,6.00\n")
    assert len(rows) == 2


def test_detect_mapping_matches_by_header_name() -> None:
    mapping = ingest.detect_mapping(
        ["Transaction Date", "Payee", "Amount (HKD)", "Category", "Notes"]
    )
    assert mapping["date"] == "Transaction Date"
    assert mapping["description"] == "Payee"
    assert mapping["amount"] == "Amount (HKD)"
    assert mapping["category"] == "Category"


def test_detect_mapping_claims_each_column_once() -> None:
    mapping = ingest.detect_mapping(["Date", "Debit", "Credit", "Description"])
    assert mapping["date"] == "Date"
    assert mapping["debit"] == "Debit"
    assert mapping["credit"] == "Credit"
    assert mapping["description"] == "Description"
    assert mapping["amount"] is None


def test_parse_amount_handles_symbols_commas_and_parentheses() -> None:
    assert ingest._parse_amount("(HKD 1,234.50)") == Decimal("-1234.50")
    assert ingest._parse_amount("-45.00") == Decimal("-45.00")
    assert ingest._parse_amount(" 1,000 ") == Decimal("1000")
    assert ingest._parse_amount("") is None
    assert ingest._parse_amount("abc") is None


def test_parse_date_accepts_iso_and_dmy() -> None:
    assert ingest._parse_date("2026-10-13") == date(2026, 10, 13)
    assert ingest._parse_date("13/10/2026") == date(2026, 10, 13)
    assert ingest._parse_date("nonsense") is None


def test_resolve_amount_signed_column_infers_direction() -> None:
    mapping = {"amount": "Amount", "debit": None, "credit": None}
    assert ingest._resolve_amount({"Amount": "-18.50"}, mapping, TxDirection.expense) == (
        TxDirection.expense, Decimal("18.50"))
    assert ingest._resolve_amount({"Amount": "1200"}, mapping, TxDirection.expense) == (
        TxDirection.expense, Decimal("1200"))


def test_resolve_amount_prefers_debit_credit_columns() -> None:
    mapping = {"amount": None, "debit": "Debit", "credit": "Credit"}
    assert ingest._resolve_amount({"Debit": "30.00", "Credit": ""}, mapping,
                                  TxDirection.expense) == (TxDirection.expense, Decimal("30.00"))
    assert ingest._resolve_amount({"Debit": "", "Credit": "5000"}, mapping,
                                  TxDirection.expense) == (TxDirection.income, Decimal("5000"))


def test_resolve_amount_returns_none_when_unusable() -> None:
    mapping = {"amount": "Amount", "debit": None, "credit": None}
    direction, amount = ingest._resolve_amount({"Amount": ""}, mapping, TxDirection.expense)
    assert amount is None
