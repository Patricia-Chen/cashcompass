"""Profile-fact extraction (PRD section 9.4, Principle P8).

Extraction is rule-based on purpose. A fact that changes future behaviour -- the
rent amount, the payday, the safety buffer -- feeds straight into safe-to-spend
and the projection, so a mis-extracted number becomes a confidently wrong answer.
Regular expressions over explicit statements are auditable and cannot be talked
into inventing a fact; a model-based extractor would need its own evaluation set
to be trusted with that.

The confirmation rule from section 9.4 is implemented literally:
  * a candidate that restates what is already stored is written directly;
  * a candidate that is new or contradicts a stored fact is **not** written. It is
    returned as `needs_confirmation` and the client asks at the next interaction.
    Confirming goes through `manage_memory`, which versions the row.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from app.agent.schemas import ToolContext

log = logging.getLogger(__name__)

MONEY = re.compile(r"(?:hkd\s*)?(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)", re.I)
ORDINAL = re.compile(
    r"\b(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?\b(?:\s+of\s+(?:the\s+)?month)?", re.I
)

PATTERNS: list[tuple[str, str, str]] = [
    # key, human label, regex with one capture group
    ("payday", "Payday (day of month)",
     r"(?:i\s+get\s+paid|payday|my\s+(?:salary|stipend|wage)\s+(?:comes|arrives|lands)|"
     r"paid)\s+(?:on\s+)?(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?"),
    ("rent_day", "Rent due day",
     r"(?:rent\s+is\s+due|pay\s+(?:my\s+)?rent|rent\s+due)\s+(?:on\s+)?(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?"),
    # "... rent is HKD 6,500 due on the 1st" -- the amount comes first here, so
    # the explicit pattern above does not match and this looser one does.
    ("rent_day", "Rent due day",
     r"rent[^.\n]{0,60}?\bdue\s+(?:on\s+)?(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?"),
    ("rent_amount_hkd", "Rent amount (HKD)",
     r"rent\s+(?:is|of|costs|at)\s+(?:hkd\s*)?\$?\s*(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"),
    ("safety_buffer_hkd", "Safety buffer (HKD)",
     r"(?:safety\s+buffer|buffer|cushion|keep\s+(?:at\s+least|a\s+reserve\s+of))\s+"
     r"(?:of|at|to|is)?\s*(?:hkd\s*)?\$?\s*(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"),
    ("large_purchase_threshold_hkd", "Large-purchase threshold (HKD)",
     r"(?:anything|a\s+purchase|spending)\s+(?:over|above|more\s+than)\s+"
     r"(?:hkd\s*)?\$?\s*(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)\s+"
     r"(?:is|counts\s+as)\s+(?:a\s+)?(?:big|large)"),
    ("income_currency", "Usual income currency",
     r"(?:paid|stipend|salary)\s+in\s+(hkd|usd|cny|rmb|yuan|dollars?)"),
]

CURRENCY_NORMALISE = {
    "rmb": "CNY", "yuan": "CNY", "cny": "CNY",
    "usd": "USD", "dollars": "USD", "hkd": "HKD",
}

DAY_KEYS = {"payday", "rent_day"}


@dataclass(frozen=True, slots=True)
class Candidate:
    key: str
    label: str
    value: Any
    matched_text: str


def extract_candidates(text: str) -> list[Candidate]:
    found: list[Candidate] = []
    seen: set[str] = set()
    for key, label, pattern in PATTERNS:
        match = re.search(pattern, text, re.I)
        if match is None or key in seen:
            continue
        raw = match.group(1)
        value: Any
        if key in DAY_KEYS:
            try:
                day = int(raw)
            except ValueError:
                continue
            if not 1 <= day <= 31:
                continue
            value = day
        elif key == "income_currency":
            value = CURRENCY_NORMALISE.get(raw.strip().lower(), raw.strip().upper())
        else:
            try:
                value = str(Decimal(raw.replace(",", "")).quantize(Decimal("0.01")))
            except (InvalidOperation, ValueError):
                continue
        seen.add(key)
        found.append(Candidate(key=key, label=label, value=value, matched_text=match.group(0)))
    return found


def _same(stored: Any, candidate: Any) -> bool:
    if stored is None:
        return False
    if isinstance(candidate, str) and isinstance(stored, (int, float)):
        try:
            return Decimal(candidate) == Decimal(str(stored))
        except (InvalidOperation, ValueError):
            return False
    if isinstance(candidate, int) and isinstance(stored, str):
        return str(candidate) == stored.strip()
    return str(stored).strip().lower() == str(candidate).strip().lower()


def apply(ctx: ToolContext, text: str, *, session_id: Optional[int] = None) -> list[dict[str, Any]]:
    """Extract, then write only the facts that merely restate what is stored.

    Returns a list of dicts for the client: one per candidate, each saying whether
    it was stored or is awaiting confirmation.
    """
    candidates = extract_candidates(text)
    if not candidates:
        return []
    scoped = ctx.scoped
    stored = scoped.memory.current()
    outcomes: list[dict[str, Any]] = []

    for candidate in candidates:
        previous = stored.get(candidate.key)
        if _same(previous, candidate.value):
            outcomes.append({
                "key": candidate.key, "label": candidate.label,
                "value": candidate.value, "status": "unchanged",
                "matched_text": candidate.matched_text,
            })
            continue
        # A new or contradicting fact changes future behaviour, so P8 requires
        # confirmation before it is written. Nothing is persisted here.
        outcomes.append({
            "key": candidate.key, "label": candidate.label,
            "value": candidate.value, "status": "needs_confirmation",
            "previous": previous, "matched_text": candidate.matched_text,
            "question": (
                f"Should I remember that your {candidate.label.lower()} is "
                f"{candidate.value}?"
                + (f" It is currently recorded as {previous}." if previous is not None else "")
            ),
        })
    return outcomes