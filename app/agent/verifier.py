"""Output verification: reconcile every numeric claim against tool output.

PRD section 9.6 and NFR-02 require that a figure in the answer can be traced to a
tool result. This module is the enforcement point. It is deliberately strict about
money and percentages -- the two kinds of number that can cause real harm -- and
merely notes other numbers, because a date or a count is usually restated from the
tool result anyway and a false positive there would gut otherwise correct answers.

Three outcomes:
  * pass      -- every money and percentage claim matched a value a tool returned;
  * regenerate -- at least one did not, and the model gets one more attempt with
                 the offending claims named;
  * reduced   -- the second attempt still failed, so the sentences carrying
                 untraceable figures are withheld in place and the answer says
                 what was dropped. The user never sees a number the system
                 cannot source.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Optional

MONEY_KEY = re.compile(
    r"(hkd|amount|value|spent|spend|balance|remaining|target|saved|cost|price|"
    r"budget|total|shortfall|allowance|contribution|cap|gap|net|income|expense|"
    r"median|mean|max|min|daily|monthly|opening|closing|safe|surplus|deficit)",
    re.I,
)
PERCENT_KEY = re.compile(r"(percent|pct|ratio|share|used|utilisation|utilization)", re.I)
PERCENT_EXCLUDE = re.compile(r"(fx_rate|exchange|confidence)", re.I)

# A number with optional comma grouping. Both spellings have to be accepted:
# engines emit plain decimals ("3062.45") while format_hkd emits grouped ones
# ("HKD 8,582.00"). A pattern that only allowed grouping silently truncated
# 3062.45 to "306" and then failed a sentence quoting a figure the tool returned.
_NUMBER = r"-?(?:\d{1,3}(?:,\d{3})+|\d+)"
_GROUPED = r"-?\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?"

HKD_DISPLAY = re.compile(rf"HKD\s*({_NUMBER}(?:\.\d{1,2})?)")

# A currency-marked number, or a thousands-separated number standing alone. The
# standalone arm still requires a comma group on purpose: without it every bare
# integer in the prose ("19 days") would be read as a money claim.
MONEY_CLAIM = re.compile(
    rf"(?:HKD|USD|CNY|US\$|\$)\s*({_NUMBER}(?:\.\d{{1,2}})?)|({_GROUPED})"
)
PERCENT_CLAIM = re.compile(rf"({_NUMBER}(?:\.\d{{1,3}})?)\s*%")

# Blanked out before scanning so a quoted period is not read as three numbers.
ISO_DATE = re.compile(r"\d{4}-\d{2}(?:-\d{2})?")

SENTENCE_SPLIT = re.compile(r"(?<=[.!?\n])\s+")

# In-place placeholder for a figure the tools never returned. Replacing the
# number keeps the rest of the sentence, including any traceable figure in it.
WITHHELD = "[figure withheld: no tool result contains it]"


def _dec(text: str) -> Optional[Decimal]:
    try:
        return Decimal(text.replace(",", "").replace("+", ""))
    except (InvalidOperation, ValueError):
        return None


def _looks_numeric(text: str) -> bool:
    """True for a bare numeric string such as "1234.56" or "62.5"."""
    stripped = text.strip()
    if not stripped or not re.fullmatch(r"-?\d{1,3}(?:,\d{3})*(?:\.\d+)?|-?\d+(?:\.\d+)?", stripped):
        return False
    return True


def _add_percent(target: set[Decimal], value: Decimal) -> None:
    """Accept the exact figure and its whole-number rounding, so a faithful
    restatement ("62%" for 62.5) passes while an invented one does not."""
    quantised = value.quantize(Decimal("0.1"))
    target.add(quantised)
    target.add(value.quantize(Decimal("1")))


def _quant(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"))


@dataclass(frozen=True, slots=True)
class Allowed:
    """The set of numbers this turn's tools actually returned."""

    money: frozenset[Decimal] = frozenset()
    percent: frozenset[Decimal] = frozenset()
    any_number: frozenset[Decimal] = frozenset()
    sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Claim:
    raw: str
    value: Decimal
    kind: str          # money | percent
    sentence: str


@dataclass(slots=True)
class Verdict:
    ok: bool
    claims: tuple[Claim, ...] = ()
    unmatched: tuple[Claim, ...] = ()
    untraceable_other: tuple[str, ...] = ()
    allowed: Optional[Allowed] = None
    text: str = ""
    regenerated: bool = False
    note: str = ""

    @property
    def money_claims(self) -> int:
        return sum(1 for claim in self.claims if claim.kind == "money")


def collect_allowed(envelopes: Iterable[Any]) -> Allowed:
    """Walk every tool envelope and harvest the numbers, classifying by key name.

    Display strings are parsed too, because `format_hkd` output ("HKD 1,234.56")
    is exactly what the model tends to copy back.
    """
    money: set[Decimal] = set()
    percent: set[Decimal] = set()
    numbers: set[Decimal] = set()
    sources: list[str] = []

    def walk(node: Any, key: str = "") -> None:
        if isinstance(node, dict):
            for child_key, child in node.items():
                walk(child, str(child_key))
        elif isinstance(node, (list, tuple)):
            for child in node:
                walk(child, key)
        elif isinstance(node, bool) or node is None:
            return
        elif isinstance(node, (int, float)):
            value = _quant(Decimal(str(node)))
            numbers.add(value)
            if key and MONEY_KEY.search(key):
                money.add(value)
                money.add(abs(value))
            if key and PERCENT_KEY.search(key) and not PERCENT_EXCLUDE.search(key):
                _add_percent(percent, Decimal(str(node)))
        elif isinstance(node, Decimal):
            walk(float(node), key)
        elif isinstance(node, str):
            as_number = _dec(node.strip()) if _looks_numeric(node) else None
            if as_number is not None:
                numbers.add(_quant(as_number))
                if key and MONEY_KEY.search(key):
                    money.add(_quant(as_number))
                    money.add(abs(_quant(as_number)))
                if key and PERCENT_KEY.search(key) and not PERCENT_EXCLUDE.search(key):
                    _add_percent(percent, as_number)
            for match in HKD_DISPLAY.finditer(node):
                value = _dec(match.group(1))
                if value is not None:
                    value = _quant(value)
                    money.add(value)
                    money.add(abs(value))
                    numbers.add(value)

    for envelope in envelopes:
        if isinstance(envelope, dict):
            tool_name = str((envelope.get("meta") or {}).get("tool", "?"))
            sources.append(tool_name)
            walk(envelope.get("data"))
            walk(envelope.get("meta"))
        else:
            walk(envelope)

    return Allowed(
        money=frozenset(money), percent=frozenset(percent),
        any_number=frozenset(numbers), sources=tuple(dict.fromkeys(sources)),
    )


def _mask_dates(text: str) -> str:
    """Blank ISO dates in place, preserving length so offsets still map to sentences.

    "2026-10-01" would otherwise contribute an untraceable 2026 and fail a sentence
    that is faithfully quoting the period a tool returned.
    """
    return ISO_DATE.sub(lambda match: " " * len(match.group(0)), text)


def extract_claims(text: str, allowed: Allowed) -> tuple[list[Claim], list[str]]:
    """Money and percentage claims are strict; everything else is only noted."""
    sentences = [part for part in SENTENCE_SPLIT.split(text) if part.strip()]
    scan_text = _mask_dates(text)

    def sentence_of(index: int) -> str:
        cursor = 0
        for sentence in sentences:
            start = text.find(sentence, cursor)
            if start < 0:
                continue
            end = start + len(sentence)
            if start <= index < end:
                return sentence.strip()
            cursor = end
        return text.strip()

    claims: list[Claim] = []
    for match in MONEY_CLAIM.finditer(scan_text):
        raw = match.group(1) or match.group(2)
        value = _dec(raw)
        if value is None:
            continue
        claims.append(Claim(match.group(0).strip(), _quant(value), "money", sentence_of(match.start())))
    for match in PERCENT_CLAIM.finditer(scan_text):
        value = _dec(match.group(1))
        if value is None:
            continue
        claims.append(Claim(match.group(0).strip(), value.quantize(Decimal("0.1")),
                            "percent", sentence_of(match.start())))

    other: list[str] = []
    for match in re.finditer(r"(?<![\d.,$-])\d{1,7}(?:\.\d+)?(?![\d.,%])", scan_text):
        value = _dec(match.group(0))
        if value is None or _quant(value) in allowed.any_number:
            continue
        other.append(match.group(0))
    return claims, tuple(dict.fromkeys(other))


def _matched(claim: Claim, allowed: Allowed) -> bool:
    if claim.kind == "money":
        return claim.value in allowed.money or abs(claim.value) in allowed.money
    rounded = claim.value.quantize(Decimal("0.1"))
    for candidate in allowed.percent:
        if abs(candidate - rounded) <= Decimal("0.1"):
            return True
    # A percentage the model restated as a money-adjacent ratio still has to
    # trace; if it does not, it fails. There is no lenient path on purpose.
    return False


def reconcile(text: str, envelopes: Iterable[Any]) -> Verdict:
    allowed = collect_allowed(envelopes)
    claims, other = extract_claims(text, allowed)
    unmatched = tuple(claim for claim in claims if not _matched(claim, allowed))
    return Verdict(
        ok=not unmatched,
        claims=tuple(claims),
        unmatched=unmatched,
        untraceable_other=other,
        allowed=allowed,
        text=text,
    )


def regeneration_instruction(verdict: Verdict) -> str:
    """Fed back to the model on the single allowed retry (PRD section 9.6)."""
    listed = "; ".join(f'"{claim.raw}"' for claim in verdict.unmatched[:12])
    return (
        "Your previous draft was rejected by the figure verifier. These numbers do "
        f"not appear in any tool result for this turn: {listed}. Rewrite the answer "
        "using only figures returned by a tool. If a needed figure was never "
        "returned, either call the tool that produces it or say explicitly that you "
        "do not have it. Do not estimate, round differently, or restate a figure "
        "from an earlier turn."
    )


def reduce(verdict: Verdict) -> str:
    """Last resort: withhold the figures that cannot be traced, and say so.

    Sentences are edited rather than dropped: a sentence that mixes one
    traceable figure with one invented figure still carries the traceable one,
    and dropping the whole sentence punishes the correct half -- the balance
    question of 2026-11-02 lost a perfectly good HKD 6,987.66 exactly this way.
    """
    bad = {claim.sentence.strip() for claim in verdict.unmatched}
    sentences = [part for part in SENTENCE_SPLIT.split(verdict.text) if part.strip()]
    kept: list[str] = []
    withheld = 0
    for sentence in sentences:
        text = sentence.strip()
        if text in bad:
            for claim in verdict.unmatched:
                if claim.sentence.strip() == text and claim.raw in text:
                    text = text.replace(claim.raw, WITHHELD)
                    withheld += 1
        kept.append(text)
    body = " ".join(kept).strip()
    survived = any(claim not in set(verdict.unmatched) for claim in verdict.claims)
    if not body or not survived:
        body = (
            "I could not verify any of the figures for that question against the "
            "data I retrieved, so I am not going to state them. Ask again and I "
            "will re-run the calculation, or check the Dashboard and Forecast "
            "screens, which show the same numbers directly from the ledger."
        )
    note = (
        f"{withheld} figure(s) withheld by the figure verifier because no tool "
        "result in this turn contains them."
    )
    return f"{body}\n\n_{note}_"


def summarise(verdict: Verdict) -> dict[str, Any]:
    """Persisted with the assistant message so metric M7 can be recomputed."""
    return {
        "ok": verdict.ok,
        "claims": len(verdict.claims),
        "money_claims": verdict.money_claims,
        "unmatched": [
            {"raw": claim.raw, "value": str(claim.value), "kind": claim.kind}
            for claim in verdict.unmatched
        ],
        "untraceable_other": list(verdict.untraceable_other),
        "regenerated": verdict.regenerated,
        "reduced": bool(verdict.note),
        "note": verdict.note,
        "tool_sources": list(verdict.allowed.sources) if verdict.allowed else [],
    }
