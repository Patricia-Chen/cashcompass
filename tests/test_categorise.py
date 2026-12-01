"""Categorisation pipeline tests (PRD §9.12).

These are regression tests for the matcher, which is the stage that decides
whether a real bank descriptor lands in a category or in the review queue.
The pipeline is pure code, so no database is involved.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.data.models import CategoryKind, RuleSource
from app.engines import categorise as engine


class Category:
    """Stand-in for the ORM row: the engine only reads id, name and kind."""

    def __init__(self, cid: int, name: str, kind=CategoryKind.expense) -> None:
        self.id = cid
        self.name = name
        self.kind = kind


class Rule:
    """Stand-in for a category_rule row."""

    _next_id = 1

    def __init__(self, category_id: int, *, merchant: str | None = None,
                 keyword: str | None = None, source=RuleSource.system,
                 priority: int = 30, revoked: bool = False) -> None:
        self.id = Rule._next_id
        Rule._next_id += 1
        self.category_id = category_id
        self.match_merchant = merchant
        self.match_keyword = keyword
        self.source = source
        self.priority = priority
        self.revoked_at = "revoked" if revoked else None
        self.hits = 0


CATEGORIES = [
    Category(7, "Dining"), Category(8, "Groceries"),
    Category(9, "Transport"), Category(11, "Shopping"),
    Category(12, "Entertainment"), Category(20, "Uncategorised"),
]


def run(merchant_raw: str, rules: list[Rule], note: str | None = None):
    return engine.categorise(
        merchant_raw=merchant_raw, note=note, rules=rules,
        categories=CATEGORIES, direction="expense", classifier=None,
    )


# A merchant pattern has to survive the store numbers and settlement suffixes a
# real descriptor carries. Exact equality against the brand never fires.
@pytest.mark.parametrize("descriptor,expected", [
    ("MCDONALDS HKS042", "Dining"),
    ("MCDONALDS", "Dining"),
    ("7-ELEVEN STORE 1188", "Groceries"),
    ("NETFLIX.COM", "Entertainment"),
    ("SUSHIRO HONG KONG", "Dining"),
    ("UNIQLO HONG KONG", "Shopping"),
    ("TAXI HK 4482", "Transport"),
    ("CITYSUPER LOG-ON", "Groceries"),
    ("SAMSUNG EXPERIENCE STORE", "Shopping"),
])
def test_brand_rule_matches_a_real_descriptor(descriptor: str, expected: str) -> None:
    # CITYSUPER LOG-ON matches both "city super" and "log on"; the longer pattern
    # wins, which is the tie-break documented in _merchant_match.
    rules = [
        Rule(7, merchant="mcdonalds"), Rule(7, merchant="sushiro"),
        Rule(8, merchant="7-eleven"), Rule(8, merchant="city super"),
        Rule(9, merchant="taxi"), Rule(11, merchant="uniqlo"),
        Rule(11, merchant="samsung"), Rule(11, merchant="log-on"),
        Rule(12, merchant="netflix"),
    ]
    result = run(descriptor, rules)
    assert result.category_name == expected, result.reason


def test_noise_word_asymmetry_is_covered_by_the_spaced_pattern() -> None:
    """The noise filter strips "shop" out of the descriptor PARKN SHOP but not
    out of the single token "parknshop". The shipped taxonomy lists both
    spellings for exactly this reason, and the spaced one is what matches."""
    result = run("PARKN SHOP", [Rule(8, merchant="parknshop"), Rule(8, merchant="park n shop")])
    assert result.category_name == "Groceries"
    assert result.confidence == Decimal("0.960")


def test_unspaced_brand_alone_does_not_match_a_split_descriptor() -> None:
    """Documents the limit of the tier above, so a future taxonomy entry that
    relies on it ships both spellings instead."""
    assert run("PARKN SHOP", [Rule(8, merchant="parknshop")]).category_id is None


def test_exact_match_scores_higher_than_a_substring() -> None:
    rules = [Rule(7, merchant="starbucks")]
    assert run("STARBUCKS", rules).confidence == Decimal("1.000")
    assert run("STARBUCKS RESERVE 123", rules).confidence == Decimal("0.980")


def test_short_pattern_does_not_match_inside_a_word() -> None:
    """"taxi" must not fire on a descriptor that merely contains those letters."""
    result = run("TAXIDERMY SUPPLY", [Rule(9, merchant="taxi")])
    assert result.category_name is None


def test_most_specific_pattern_wins_within_a_priority_band() -> None:
    rules = [Rule(11, merchant="apple"), Rule(11, merchant="apple store", priority=30)]
    assert run("APPLE STORE HK", rules).category_name == "Shopping"
    ordered = [Rule(7, merchant="apple store"), Rule(11, merchant="apple")]
    assert run("APPLE STORE HK", ordered).category_name == "Dining"


def test_user_rule_outranks_system_rule() -> None:
    rules = [
        Rule(12, merchant="netflix", source=RuleSource.system, priority=30),
        Rule(7, merchant="netflix", source=RuleSource.user, priority=10),
    ]
    result = run("NETFLIX.COM", rules)
    assert result.category_name == "Dining"
    assert result.stage == engine.STAGE_USER


def test_learned_rule_outranks_system_but_not_user() -> None:
    rules = [
        Rule(12, merchant="netflix", source=RuleSource.system, priority=30),
        Rule(7, merchant="netflix", source=RuleSource.learned, priority=20),
    ]
    assert run("NETFLIX.COM", rules).stage == engine.STAGE_LEARNED


def test_revoked_rule_is_ignored() -> None:
    result = run("NETFLIX.COM", [Rule(12, merchant="netflix", revoked=True)])
    assert result.category_name is None
    assert result.stage == engine.STAGE_FALLBACK


def test_keyword_matches_in_the_note() -> None:
    result = run("SOME TRADER", [Rule(8, keyword="groceries")], note="weekly groceries")
    assert result.category_name == "Groceries"
    assert result.confidence == Decimal("0.950")


def test_unmatched_descriptor_falls_through_honestly() -> None:
    """Stage 5 must report Uncategorised rather than guess (PRD §9.12)."""
    result = run("TPV TECHNOLOGY LTD", [Rule(7, merchant="mcdonalds")])
    assert result.category_id is None
    assert result.stage == engine.STAGE_FALLBACK
    assert result.provisional is True
    assert result.confidence == Decimal("0")


def test_model_stage_is_used_when_no_rule_fires() -> None:
    def classifier(merchant: str, note: str, candidates):
        return 9, Decimal("0.82")

    result = engine.categorise(
        merchant_raw="UNKNOWN TRADER", note=None, rules=[], categories=CATEGORIES,
        direction="expense", classifier=classifier,
    )
    assert result.stage == engine.STAGE_MODEL
    assert result.category_name == "Transport"


def test_low_confidence_model_result_is_provisional() -> None:
    def classifier(merchant: str, note: str, candidates):
        return 9, Decimal("0.40")

    result = engine.categorise(
        merchant_raw="UNKNOWN TRADER", note=None, rules=[], categories=CATEGORIES,
        direction="expense", classifier=classifier, threshold=Decimal("0.70"),
    )
    assert result.provisional is True


def test_normalise_merchant_keeps_non_latin_characters() -> None:
    """NFR-22: matching needs a stable normal form, but CJK must survive it."""
    normalised = engine.normalise_merchant("大家樂 CAFÉ")
    assert "大家樂" in normalised
    assert "cafe" in normalised


def test_normalise_merchant_strips_accents_and_corporate_noise() -> None:
    assert engine.normalise_merchant("Café Deluxe Ltd.") == "cafe deluxe"