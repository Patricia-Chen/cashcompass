"""Categorisation pipeline (PRD §9.12). Ordered; the earliest confident stage wins.

    1. user rule       explicit merchant override set by the user -- always wins
    2. learned rule    created ONLY after explicit confirmation of a correction [D8]
    3. system rule     keyword and merchant-pattern table shipped with the product
    4. model           constrained to the existing taxonomy, returns a confidence
    5. fallback        Uncategorised, surfaced in the review queue on S4

Confidence below the threshold marks the transaction provisional; provisional
transactions are excluded from category-level analytics until confirmed.

Stages 1-3 and 5 are pure code. Stage 4 is injected as a callable so this module
stays testable and so the model can be absent entirely (NFR-08 degradation: the
pipeline still produces a category or an honest Uncategorised).
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from functools import lru_cache
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from app.config import get_settings
from app.data.models import Category, CategoryRule, RuleSource

settings = get_settings()

STAGE_USER = "user_rule"
STAGE_LEARNED = "learned_rule"
STAGE_SYSTEM = "system_rule"
STAGE_MODEL = "model"
STAGE_FALLBACK = "fallback"

_PUNCT = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_NOISE = re.compile(
    r"\b(ltd|limited|llc|inc|co|company|hk|hkex|store|shop|online|payment|pay|"
    r"alipay|wechat|wxpay|card|pos|order|txn|transaction)\b"
)


def normalise_merchant(raw: str | None) -> str:
    """Lowercase, strip accents and punctuation, drop corporate noise words.

    Non-Latin characters are *kept* (NFR-22: raw values are preserved verbatim
    elsewhere, but matching needs a stable normal form). The unmodified string
    always stays in `merchant_raw`.
    """
    if not raw:
        return ""
    text = unicodedata.normalize("NFKC", raw).strip()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = _PUNCT.sub(" ", text).strip()
    text = _NOISE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


@lru_cache(maxsize=4096)
def _normalise_pattern(raw: str) -> str:
    """The rule side of the comparison, normalised exactly like the merchant side."""
    return normalise_merchant(raw)


def _merchant_match(pattern: str, merchant: str) -> Optional[Decimal]:
    """Confidence that a stored brand pattern describes this merchant, or None.

    Bank descriptors carry store numbers and settlement suffixes --
    "MCDONALDS HKS042", "7-ELEVEN STORE 1188", "UNIQLO HONG KONG" -- so an exact
    comparison against the brand never fires on real data, and every one of those
    rows would fall through to Uncategorised. Matching is therefore tiered:

      exact normalised equality   1.000
      whole-token substring       0.980   the ordinary case
      despaced substring (>=6)    0.960   "parknshop" vs "PARKN SHOP"

    Token boundaries keep a short pattern such as "taxi" from firing inside an
    unrelated word, and the despaced tier is length-gated for the same reason.
    """
    if not pattern or not merchant:
        return None
    if pattern == merchant:
        return Decimal("1.000")
    if re.search(rf"(?<![a-z0-9]){re.escape(pattern)}(?![a-z0-9])", merchant):
        return Decimal("0.980")
    squeezed_pattern, squeezed_merchant = pattern.replace(" ", ""), merchant.replace(" ", "")
    # Five characters is enough to be a brand rather than a fragment: "parknshop"
    # normalises to itself while "PARKN SHOP" loses "shop" to the noise filter, so
    # the two only meet once spacing is ignored.
    if len(squeezed_pattern) >= 5 and squeezed_pattern in squeezed_merchant:
        return Decimal("0.960")
    return None


@dataclass(frozen=True, slots=True)
class Categorisation:
    category_id: int | None
    category_name: str | None
    stage: str
    confidence: Decimal
    provisional: bool
    reason: str

    def as_tool_data(self) -> dict[str, object]:
        return {
            "category_id": self.category_id,
            "category_name": self.category_name,
            "stage": self.stage,
            "confidence": str(self.confidence),
            "provisional": self.provisional,
            "reason": self.reason,
        }


# A model classifier takes (merchant, note, candidate categories) and returns
# (category_id, confidence) or (None, 0). Injected so the pipeline never imports
# the LLM client directly, which keeps degradation (NFR-08) a one-line change.
ModelClassifier = Callable[[str, str, Sequence[Category]], tuple[Optional[int], Decimal]]


def categorise(
    *,
    merchant_raw: str | None,
    note: str | None,
    rules: Sequence[CategoryRule],
    categories: Sequence[Category],
    direction: str,
    classifier: ModelClassifier | None = None,
    threshold: Decimal | None = None,
) -> Categorisation:
    threshold = (
        threshold if threshold is not None
        else Decimal(str(settings.categorisation_confidence_threshold))
    )
    merchant = normalise_merchant(merchant_raw)
    by_id = {category.id: category for category in categories}

    # Stage 1-3: rules, lowest priority number first (user 10 < learned 20 < system 30).
    # Within a priority band the most specific pattern wins, so a brand rule can
    # never be shadowed by a shorter one that happens to have a lower id.
    for rule in sorted(
        rules,
        key=lambda r: (r.priority, -len(_normalise_pattern(r.match_merchant or "")), r.id),
    ):
        if rule.revoked_at is not None:
            continue
        category = by_id.get(rule.category_id)
        if category is None:
            continue
        match_confidence = (
            _merchant_match(_normalise_pattern(rule.match_merchant), merchant)
            if rule.match_merchant else None
        )
        if match_confidence is not None:
            stage = {
                RuleSource.user: STAGE_USER,
                RuleSource.learned: STAGE_LEARNED,
                RuleSource.system: STAGE_SYSTEM,
            }.get(rule.source, STAGE_SYSTEM)
            return Categorisation(
                category_id=category.id, category_name=category.name, stage=stage,
                confidence=match_confidence, provisional=False,
                reason=f"Matched {stage.replace('_', ' ')} on merchant '{rule.match_merchant}'.",
            )
        if rule.match_keyword:
            keyword = rule.match_keyword.strip().lower()
            haystack = f"{merchant} {normalise_merchant(note)}"
            if keyword and keyword in haystack:
                return Categorisation(
                    category_id=category.id, category_name=category.name, stage=STAGE_SYSTEM,
                    confidence=Decimal("0.950"), provisional=False,
                    reason=f"Matched system keyword '{keyword}'.",
                )

    # Stage 4: model classification, constrained to the existing taxonomy.
    if classifier is not None:
        candidates = [
            category for category in categories
            if category.kind.value == direction or direction == "transfer"
        ] or list(categories)
        try:
            category_id, confidence = classifier(merchant_raw or "", note or "", candidates)
        except Exception:
            category_id, confidence = None, Decimal("0")
        if category_id is not None and category_id in by_id:
            category = by_id[category_id]
            provisional = confidence < threshold
            return Categorisation(
                category_id=category.id, category_name=category.name, stage=STAGE_MODEL,
                confidence=confidence, provisional=provisional,
                reason=(
                    f"Model classified as '{category.name}' with confidence {confidence:.2f}."
                    + (
                        f" Below the {threshold:.2f} threshold, so it is provisional and excluded "
                        "from category analytics until confirmed."
                        if provisional else ""
                    )
                ),
            )

    # Stage 5: honest fallback.
    return Categorisation(
        category_id=None, category_name=None, stage=STAGE_FALLBACK,
        confidence=Decimal("0.000"), provisional=True,
        reason="No rule matched and no confident classification was available. "
               "Left as Uncategorised and queued for review.",
    )