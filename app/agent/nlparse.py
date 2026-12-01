"""Deterministic natural-language transaction parsing.

This module exists for two reasons:

1. **NFR-08 degradation.** When the model provider is unavailable the product
   still captures transactions. It degrades in quality, never in honesty.
2. **A measurable baseline.** Metric M1 (extraction F1) needs a non-model
   reference implementation to compare against, and the evaluation harness needs
   something that runs offline and deterministically.

When a model IS configured, `parse_natural_transaction` prefers it and uses this
module only as a fallback and as a cross-check. Nothing here guesses: an
unparseable sentence returns `needs_clarification` listing exactly which fields
are missing (US-1.1 AC2).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Optional

from app import clock

REQUIRED_FIELDS = ("amount",)

CURRENCY_SYMBOLS = {
    "hk$": "HKD", "hkd": "HKD", "$": "HKD",
    "rmb": "CNY", "cny": "CNY", "\u00a5": "CNY", "cn\u00a5": "CNY",
    "us$": "USD", "usd": "USD",
}

EXPENSE_VERBS = {
    "spent", "spend", "paid", "pay", "bought", "buy", "purchase", "purchased",
    "ordered", "cost", "charged", "booked", "topped", "top",
}
INCOME_VERBS = {
    "received", "receive", "got", "get", "earned", "earn", "salary", "stipend",
    "scholarship", "allowance", "refund", "reimbursed", "income", "paid me",
}
TRANSFER_VERBS = {"transfer", "transferred", "moved", "move", "sent to savings"}

WEEKDAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}
MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

_AMOUNT_RE = re.compile(
    r"(?:(?P<cur>hk\$|hkd|us\$|usd|rmb|cny|cn\u00a5|\u00a5|\$)\s*)?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
    r"(?:\s*(?P<cur2>hkd|usd|rmb|cny))?",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_SLASH_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b")
_MONTH_DAY_RE = re.compile(
    r"\b(?:on\s+)?(" + "|".join(MONTHS) + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(20\d{2}))?\b",
    re.IGNORECASE,
)
_DAYS_AGO_RE = re.compile(r"\b(\d{1,2})\s+days?\s+ago\b", re.IGNORECASE)
_ON_PREPOSITIONS = ("for", "on", "at", "to", "from", "with")


@dataclass(slots=True)
class ParsedTransaction:
    """The structured draft this module produces. Mirrors repositories.TxDraft."""

    direction: Optional[str] = None
    amount: Optional[Decimal] = None
    currency: str = "HKD"
    occurred_on: Optional[date] = None
    merchant_raw: Optional[str] = None
    merchant: Optional[str] = None
    note: Optional[str] = None
    date_confidence: float = 0.0
    amount_confidence: float = 0.0
    needs_clarification: list[str] = field(default_factory=list)
    matched_text: str = ""

    @property
    def is_complete(self) -> bool:
        return self.amount is not None and self.direction is not None

    def missing_fields(self) -> list[str]:
        missing: list[str] = []
        if self.amount is None:
            missing.append("amount")
        if self.direction is None:
            missing.append("direction (was this money in or money out?)")
        return missing



# Temporal expressions that must never be mistaken for a merchant or description.
_TEMPORAL_RE = re.compile(
    r"\b(?:"
    r"today|yesterday|tonight|just now|right now|this morning|this afternoon|"
    r"this evening|last night|last week|last month|the day before yesterday|"
    r"(?:today|yesterday|tomorrow|tonight)\s+(?:morning|afternoon|evening|night)|"
    r"(?:early|late)\s+(?:morning|afternoon|evening|night)|"
    r"\d{1,2}\s+days?\s+ago|\d{1,2}\s+weeks?\s+ago|"
    r"(?:last|past|this|next)\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
    r"(?:on\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}"
    r"(?:st|nd|rd|th)?(?:,?\s*20\d{2})?|"
    r"20\d{2}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/20\d{2}"
    r")\b",
    re.IGNORECASE,
)
_STOPWORD_PREFIX = re.compile(
    r"^(?:i|just|a|an|the|and|then|also|paid|pay|spent|spend|bought|buy|"
    r"received|receive|got|get|earned|earn|transferred|transfer|moved|move)\b",
    re.IGNORECASE,
)


def strip_temporal(text: str) -> str:
    """Remove date words so they cannot be picked up as a merchant."""
    cleaned = _TEMPORAL_RE.sub(" ", text)
    return re.sub(r"\s+", " ", cleaned).strip(" ,.;:-")


def _parse_amount(text: str) -> tuple[Optional[Decimal], str, float, Optional[re.Match[str]]]:
    """Return (amount, currency, confidence, match). Picks the most plausible
    money token: the first one with an explicit currency marker, else the first."""
    matches = list(_AMOUNT_RE.finditer(text))
    if not matches:
        return None, "HKD", 0.0, None
    chosen: Optional[re.Match[str]] = None
    for match in matches:
        if match.group("cur") or match.group("cur2"):
            chosen = match
            break
    if chosen is None:
        chosen = matches[0]
    raw_number = (chosen.group("num") or "").replace(",", "")
    try:
        amount = Decimal(raw_number)
    except InvalidOperation:
        return None, "HKD", 0.0, None
    marker = (chosen.group("cur") or chosen.group("cur2") or "").lower().strip()
    currency = CURRENCY_SYMBOLS.get(marker, "HKD")
    # A bare "$" is ambiguous between HKD and USD; the product default is HKD
    # ([D7]) but the confidence is lowered so the UI can ask.
    confidence = 0.99 if marker and marker != "$" else (0.80 if marker == "$" else 0.70)
    return amount, currency, confidence, chosen


def _parse_date(text: str, today: date) -> tuple[Optional[date], float]:
    lowered = text.lower()

    if "today" in lowered or "just now" in lowered or "right now" in lowered:
        return today, 0.98
    if "yesterday" in lowered:
        return today - timedelta(days=1), 0.98
    if "the day before yesterday" in lowered:
        return today - timedelta(days=2), 0.95

    match = _DAYS_AGO_RE.search(lowered)
    if match:
        return today - timedelta(days=int(match.group(1))), 0.95

    match = _ISO_DATE_RE.search(text)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3))), 0.99
        except ValueError:
            pass

    match = _SLASH_DATE_RE.search(text)
    if match:
        try:
            return date(int(match.group(3)), int(match.group(2)), int(match.group(1))), 0.9
        except ValueError:
            pass

    match = _MONTH_DAY_RE.search(lowered)
    if match:
        month = MONTHS[match.group(1)]
        day = int(match.group(2))
        year = int(match.group(3)) if match.group(3) else today.year
        try:
            candidate = date(year, month, day)
        except ValueError:
            candidate = None
        if candidate is not None:
            # A bare "on Oct 5" with no year means the most recent such date.
            if not match.group(3) and candidate > today:
                candidate = date(year - 1, month, day)
            return candidate, 0.92

    for name, weekday in WEEKDAYS.items():
        pattern = rf"\b(?:last|past)\s+{name}\b"
        if re.search(pattern, lowered):
            delta = (today.weekday() - weekday) % 7
            delta = delta or 7
            return today - timedelta(days=delta), 0.9
        if re.search(rf"\b{name}\b", lowered):
            delta = (today.weekday() - weekday) % 7
            delta = delta or 7
            return today - timedelta(days=delta), 0.75

    if "this morning" in lowered or "this afternoon" in lowered or "tonight" in lowered:
        return today, 0.9
    if "last week" in lowered:
        return today - timedelta(days=7), 0.7
    if "last month" in lowered:
        return (today.replace(day=1) - timedelta(days=1)), 0.7
    return None, 0.0


def _detect_direction(text: str) -> tuple[Optional[str], float]:
    lowered = text.lower()
    for verb in TRANSFER_VERBS:
        if re.search(rf"\b{re.escape(verb)}\b", lowered):
            return "transfer", 0.9
    for verb in INCOME_VERBS:
        if re.search(rf"\b{re.escape(verb)}\b", lowered):
            return "income", 0.92
    for verb in EXPENSE_VERBS:
        if re.search(rf"\b{re.escape(verb)}\b", lowered):
            return "expense", 0.92
    # "rent 5500", "salary 8000" -- noun-only phrasing.
    if re.search(r"\b(salary|stipend|scholarship|allowance|refund|rebate|income)\b", lowered):
        return "income", 0.8
    if re.search(r"\b(rent|lunch|dinner|coffee|groceries|taxi|uber|mtr|bus|bill)\b", lowered):
        return "expense", 0.75
    return None, 0.0


# Words that carry no description value and must never become a merchant.
_CURRENCY_TOKENS = {"hkd", "usd", "cny", "rmb", "$", "hk$", "us$", "\u00a5", "cn\u00a5"}
_BOUNDARY_WORDS = {
    "for", "on", "at", "to", "from", "with", "and", "then", "in", "of",
    "yesterday", "today", "tonight",
}
_ARTICLES = {"a", "an", "the"}
# Exact weekday names only. A trailing "[a-z]*" here would swallow real words:
# "friends" fullmatches "fri" + "ends", which is exactly the bug this avoids.
_WEEKDAY_RE = re.compile(
    r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"mon|tues|tue|wed|thurs|thur|thu|fri|sat|sun)"
)
_STRONG_PREPOSITIONS = ("at", "from")
_WEAK_PREPOSITIONS = ("on", "for", "to", "with")


def _clean_candidate(candidate: str) -> Optional[str]:
    """Reject empty, numeric, currency-only, weekday-only and temporal candidates."""
    candidate = re.sub(r"\s+", " ", candidate).strip(" .,;:-")
    if not candidate or len(candidate) < 2:
        return None
    if candidate.replace(".", "").replace(",", "").isdigit():
        return None
    lowered = candidate.lower()
    if lowered in _CURRENCY_TOKENS:
        return None
    if _WEEKDAY_RE.fullmatch(lowered):
        return None
    if _TEMPORAL_RE.fullmatch(candidate):
        return None
    return candidate


def _useful_tokens(chunk: str) -> list[str]:
    """Tokens that could form a description, stopping at the first boundary word."""
    out: list[str] = []
    for token in chunk.split():
        lowered = token.strip(" .,;:-").lower()
        if not lowered:
            continue
        if lowered in _BOUNDARY_WORDS or lowered in _CURRENCY_TOKENS:
            break
        if lowered in _ARTICLES or _STOPWORD_PREFIX.fullmatch(lowered):
            continue
        if lowered.replace(",", "").replace(".", "").isdigit():
            continue
        out.append(token.strip(" .,;:-"))
    return out


def _extract_merchant(text: str, amount_match: Optional[re.Match[str]] = None
                      ) -> tuple[Optional[str], Optional[str]]:
    """Pull a merchant or description out of one English sentence.

    Order matters and is deliberately conservative -- this is the degraded path
    (NFR-08), so a missing description is acceptable but a wrong one is not:
      1. a strong merchant preposition ("at Starbucks", "from Wellcome")
      2. the words before the amount ("MTR top up 200", "CNY 88 dinner")
      3. the words after the amount ("paid HKD 5500 rent", "got USD 300 refund")
      4. a weak preposition ("spent 35 on lunch", "transfer 500 to savings")

    Runs on temporally-stripped text, so "paid HKD 5500 rent on Oct 1" yields
    "rent" and not "Oct 1".
    """
    cleaned = strip_temporal(text)

    for preposition in _STRONG_PREPOSITIONS:
        match = re.search(
            rf"\b{preposition}\s+([A-Za-z0-9\u4e00-\u9fff'&.\- ]{{2,40}})", cleaned, re.IGNORECASE
        )
        if match:
            tokens = _useful_tokens(match.group(1))
            found = _clean_candidate(" ".join(tokens[:3]))
            if found:
                return found, found

    # Re-locate the amount on the cleaned text: the caller's match offsets refer
    # to the original string and would slice the wrong prefix.
    local_match = _AMOUNT_RE.search(cleaned) or amount_match
    prefix = cleaned[: local_match.start()] if local_match else cleaned
    suffix = cleaned[local_match.end():] if local_match else ""

    prefix_tokens = _useful_tokens(strip_temporal(prefix))
    if prefix_tokens:
        found = _clean_candidate(" ".join(prefix_tokens[-3:]))
        if found:
            return found, found

    suffix_tokens = _useful_tokens(strip_temporal(suffix))
    if suffix_tokens:
        found = _clean_candidate(" ".join(suffix_tokens[:3]))
        if found:
            return found, found

    for preposition in _WEAK_PREPOSITIONS:
        match = re.search(
            rf"\b{preposition}\s+([A-Za-z0-9\u4e00-\u9fff'&.\- ]{{2,40}})", cleaned, re.IGNORECASE
        )
        if match:
            tokens = _useful_tokens(match.group(1))
            found = _clean_candidate(" ".join(tokens[:3]))
            if found:
                return found, found

    return None, None

def parse(text: str, *, today: date | None = None) -> ParsedTransaction:
    """Parse one English sentence into a transaction draft."""
    today = today or clock.today()
    result = ParsedTransaction(matched_text=text.strip())
    if not text or not text.strip():
        result.needs_clarification = ["the message was empty"]
        return result

    amount, currency, amount_confidence, amount_match = _parse_amount(text)
    result.amount = amount
    result.currency = currency
    result.amount_confidence = amount_confidence

    occurred_on, date_confidence = _parse_date(text, today)
    result.occurred_on = occurred_on or today
    result.date_confidence = date_confidence if occurred_on else 0.5

    direction, direction_confidence = _detect_direction(text)
    result.direction = direction

    merchant_raw, merchant = _extract_merchant(text, amount_match)
    result.merchant_raw = merchant_raw
    result.merchant = merchant
    result.note = text.strip()[:500]

    if amount is None:
        result.needs_clarification.append("amount")
    if direction is None:
        result.needs_clarification.append("direction (was this money in or money out?)")
    if occurred_on is None and amount is not None:
        # Defaulting to today is a guess we surface rather than hide (US-1.1 AC2).
        result.needs_clarification.append(
            "date (no date was recognised, so today is assumed - confirm or correct it)"
        )
    return result
