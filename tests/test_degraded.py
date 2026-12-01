"""Reduced-mode intent classifier tests (NFR-08).

When the model is unavailable the classifier is the whole routing layer, so a
missed intent is not a degradation in quality, it is a dead end. The phrase the
unknown-intent fallback advertises is asserted here on purpose: it was observed to
be a phrase the classifier itself did not recognise.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.agent import degraded
from app.agent.schemas import Envelope
from app.engines.affordability import (
    AffordabilityResult,
    Alternative,
    BudgetImpact,
    GoalImpact,
    Verdict,
)


@pytest.mark.parametrize("utterance,expected", [
    # safe-to-spend, including the adverbial forms a real user types
    ("how much can I safely spend today?", "safe_to_spend"),
    ("how much can I spend this month?", "safe_to_spend"),
    ("what is my safe to spend?", "safe_to_spend"),
    ("how much is left of my budget?", "safe_to_spend"),
    ("how much do I have left to spend?", "safe_to_spend"),
    # projection
    ("when will I run out of money?", "forecast"),
    ("will I hit a shortfall before payday?", "forecast"),
    ("show me the 90 day forecast", "forecast"),
    ("can I make rent next month?", "forecast"),
    # affordability needs an amount, otherwise it is not a simulation
    ("can I afford a 9000 HKD laptop next month?", "affordability"),
    ("should I buy a 4000 dollar flight?", "affordability"),
    # anomalies
    ("did I get charged twice recently?", "anomaly"),
    ("any unusual transactions this week?", "anomaly"),
    ("is there a duplicate charge?", "anomaly"),
    # capture
    ("spent 45 on lunch at canteen today", "capture"),
    ("paid 118 for mobile", "capture"),
    ("got 6000 from parents", "capture"),
])
def test_intent_classification(utterance: str, expected: str) -> None:
    assert degraded.classify(utterance) == expected


def test_a_number_inside_a_question_is_not_an_amount_to_capture() -> None:
    """Regression: "show me the 90 day forecast" used to route to capture, because
    the parser reads 90 as an amount and capture was checked before the question
    keywords. That would have offered to write a transaction nobody asked for."""
    for utterance in ("show me the 90 day forecast",
                      "what does the next 3 months look like",
                      "did I get charged twice for the 45 lunch?"):
        assert degraded.classify(utterance) != "capture", utterance


def test_affordability_without_an_amount_is_not_a_simulation() -> None:
    """"can I afford it" with no price has nothing to simulate."""
    assert degraded.classify("can I afford a new laptop?") != "affordability"


def test_capture_outranks_a_spending_question_containing_an_amount() -> None:
    assert degraded.classify("I spent 200 at ikea yesterday") == "capture"


def test_prospective_question_with_an_amount_is_a_simulation() -> None:
    """The parser finds an amount and a merchant in this too; intent must win."""
    assert degraded.classify("can I afford 4000 at cathay pacific?") == "affordability"


def test_the_advertised_example_phrases_all_classify() -> None:
    """The unknown-intent fallback tells the user exactly what to ask.

    Every phrase it offers has to route somewhere, or the fallback is advertising
    a dead end.
    """
    advertised = [
        "how much can I safely spend",
        "when will I run out of money",
        "can I afford HKD 4,000",
        "did I get charged twice",
    ]
    for phrase in advertised:
        assert degraded.classify(phrase) != "unknown", phrase


def test_unrecognisable_text_degrades_to_unknown_not_a_guess() -> None:
    assert degraded.classify("tell me a joke about accounting") == "unknown"


def test_month_label_renders_a_period_as_prose() -> None:
    assert degraded._month_label("2026-10-01") == "October 2026"
    assert degraded._month_label("2026-01-01") == "January 2026"
    assert degraded._month_label("nonsense") == "nonsense"
    assert degraded._month_label(None) == ""


def _affordability_envelope() -> Envelope:
    """A result with every field populated, so a key this renderer reads but the
    engine never emits cannot hide behind a `None` default."""
    result = AffordabilityResult(
        amount_hkd=Decimal("9000"), currency="HKD", original_amount=Decimal("9000"),
        on=date(2026, 10, 20), verdict=Verdict.affordable_with_adjustments,
        safe_to_spend_before=Decimal("8700"), safe_to_spend_after=Decimal("-300"),
        shortfall_date_before=None, shortfall_date_after=date(2026, 10, 21),
        closing_balance_before=Decimal("8700"), closing_balance_after=Decimal("-300"),
        breaches_committed_obligation=True,
        breached_obligation_label="Hall fee on 2026-11-01",
        goal_impacts=[GoalImpact(
            goal_id=1, name="New laptop", months_delayed=1,
            contribution_reduction_hkd=Decimal("37.50"),
            contribution_increase_required_hkd=Decimal("0"),
            detail="Funding this purchase from New laptop delays it by about 1 month(s).",
        )],
        budget_impact=BudgetImpact(
            monthly_total_breached=True, monthly_budget_hkd=Decimal("5000"),
            monthly_spent_before_hkd=Decimal("3107.45"),
            monthly_spent_after_hkd=Decimal("12107.45"),
            over_by_hkd=Decimal("7107.45"),
        ),
        alternatives=[Alternative(
            kind="defer", summary="Waiting 82 day(s) makes this plainly affordable.",
        )],
        funding_gap_hkd=Decimal("300"),
        reasons=["It would breach a committed obligation (Hall fee on 2026-11-01)."],
    )
    return Envelope.ok(result.as_tool_data())


def test_reduced_mode_affordability_reads_the_keys_the_engine_emits() -> None:
    """Regression: this renderer read `goal`, `effect`, `safe_to_spend_before_hkd`
    and `shortfall_date`, none of which `as_tool_data()` produces. Reduced mode
    therefore printed "Goal 'None': None" and dropped the before/after figures and
    the shortfall date altogether -- in the one mode that must never look broken
    (NFR-08), and with no test covering the rendered text to notice.
    """
    text = degraded._affordability_text(_affordability_envelope(), {})

    assert "None" not in text
    assert "New laptop" in text
    assert "8700" in text and "-300" in text
    assert "2026-10-21" in text
    assert "Hall fee on 2026-11-01" in text
    assert "Waiting 82 day(s)" in text


def test_reduced_mode_anomaly_reports_the_findings_the_tool_returned() -> None:
    """Regression, and the more dangerous half of the same bug. This renderer read
    `duplicates` and `unusual`, keys `detect_anomalies` never emits -- it returns a
    single `findings` list -- so reduced mode answered "no duplicate charges and no
    unusual amounts" for every window. That is a false all-clear on the one feature
    whose job is to catch a charge the user did not mean to pay. It also
    interpolated each finding whole, which would have printed a dict repr the
    moment the keys lined up.
    """
    envelope = Envelope.ok({
        "findings": [
            {"kind": "duplicate_charge", "transaction_id": 729,
             "occurred_on": "2026-09-09", "amount_hkd": "78.00", "currency": "HKD",
             "merchant": "Netflix.Com", "category_id": 12,
             "explanation": ("Two charges of HKD 78.00 at 'netflix com' 0 day(s) "
                             "apart, inside the 48-hour duplicate window."),
             "evidence": {"gap_days": 0, "window_hours": 48}},
            {"kind": "unusual_amount", "transaction_id": 1790,
             "occurred_on": "2026-10-07", "amount_hkd": "245.39", "currency": "HKD",
             "merchant": "Steam Games", "category_id": 12,
             "explanation": "HKD 245.39 exceeds mean + 3 sigma for this category.",
             "evidence": {"threshold_hkd": "241.91"}},
        ],
        "count": 2, "window_days": 30,
        "by_kind": {"duplicate_charge": 1, "unusual_amount": 1},
        "summary": "2 finding(s) in the last 30 days: 1 duplicate charge(s) and 1 unusual amount(s).",
    })
    text = degraded._anomaly_text(envelope)

    assert "2 finding(s) in the last 30 days" in text
    assert "Possible duplicate: Netflix.Com on 2026-09-09" in text
    assert "Unusual amount: Steam Games on 2026-10-07" in text
    assert "48-hour duplicate window" in text
    assert "No duplicate charges" not in text
    # a finding is a dict; none of its structure may reach the user
    assert "{" not in text and "}" not in text


def test_reduced_mode_anomaly_reports_a_clean_window_as_clean() -> None:
    """The converse, so the test above is not passing by inverting the old bug."""
    text = degraded._anomaly_text(Envelope.ok({
        "findings": [], "count": 0, "window_days": 30,
        "summary": "No duplicate charges or unusual amounts in the last 30 days.",
    }))
    assert "No duplicate charges or unusual amounts in the last 30 days." in text


def test_reduced_mode_anomaly_says_when_it_truncated() -> None:
    findings = [
        {"kind": "unusual_amount", "occurred_on": "2026-10-01", "amount_hkd": "10.00",
         "merchant": f"Shop {index}", "explanation": "over the threshold"}
        for index in range(degraded.MAX_FINDINGS_SHOWN + 3)
    ]
    text = degraded._anomaly_text(Envelope.ok({
        "findings": findings, "count": len(findings), "window_days": 30,
        "summary": f"{len(findings)} finding(s).",
    }))
    assert "3 further finding(s)" in text
