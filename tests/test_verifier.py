"""Figure-verifier tests (NFR-02, invariant I2).

Every one of these is a regression for a way the verifier was observed to get it
wrong: truncating an ungrouped decimal, or reading the year out of an ISO date as
an untraceable number. A verifier that fails faithful answers is as harmful as one
that passes invented ones, because the loop then strips correct sentences.
"""
from __future__ import annotations

from app.agent import verifier
from app.agent.schemas import Envelope


def envelope(**data) -> dict:
    return Envelope.ok(data).to_dict()


def meta_envelope(**meta) -> dict:
    return Envelope.ok({"value": "1.00"}, **meta).to_dict()


BUDGET = envelope(
    month="2026-10-01",
    safe_to_spend_hkd="8582.00",
    safe_to_spend_display="HKD 8,582.00",
    period_end="2026-10-31",
    days_remaining=19,
    budget={"amount_hkd": "5000.00", "spent_hkd": "3062.45", "used_percent": "61.2"},
)


def test_ungrouped_decimal_is_read_whole() -> None:
    """3062.45 must not be truncated to 306 and then rejected."""
    verdict = verifier.reconcile("You have spent HKD 3062.45 this month.", [BUDGET])
    assert verdict.ok, [c.raw for c in verdict.unmatched]


def test_grouped_display_string_is_accepted() -> None:
    verdict = verifier.reconcile("You can safely spend HKD 8,582.00.", [BUDGET])
    assert verdict.ok, [c.raw for c in verdict.unmatched]


def test_both_spellings_of_the_same_figure_pass() -> None:
    verdict = verifier.reconcile("Safe to spend HKD 8582.00, budget HKD 5000.00.", [BUDGET])
    assert verdict.ok, [c.raw for c in verdict.unmatched]


def test_invented_amount_is_rejected() -> None:
    verdict = verifier.reconcile("You can safely spend HKD 9,999.99.", [BUDGET])
    assert not verdict.ok
    assert any(c.value == verifier._quant(verifier._dec("9999.99")) for c in verdict.unmatched)


def test_iso_date_does_not_create_an_untraceable_number() -> None:
    verdict = verifier.reconcile("Your budget for 2026-10-01 is HKD 5000.00.", [BUDGET])
    assert verdict.ok, [c.raw for c in verdict.unmatched]
    assert verdict.untraceable_other == ()


def test_bare_integer_is_not_treated_as_money() -> None:
    """"19 days" is a count, not an amount, so it must not be held to money rules."""
    verdict = verifier.reconcile("That covers the 19 days until 2026-10-31.", [BUDGET])
    assert verdict.ok, [c.raw for c in verdict.unmatched]


def test_percentage_restated_rounded_passes() -> None:
    assert verifier.reconcile("You have used 61.2% of it.", [BUDGET]).ok
    assert verifier.reconcile("You have used 61% of it.", [BUDGET]).ok


def test_invented_percentage_is_rejected() -> None:
    assert not verifier.reconcile("You have used 87% of it.", [BUDGET]).ok


def test_figures_in_meta_are_allowed() -> None:
    verdict = verifier.reconcile("The rate applied was HKD 120.50.", [meta_envelope(rate_hkd="120.50")])
    assert verdict.ok, [c.raw for c in verdict.unmatched]


def test_negative_amount_traces_to_its_signed_term() -> None:
    data = envelope(breakdown=[{"label": "Committed", "signed_hkd": "-118.00"}])
    assert verifier.reconcile("Committed expenses are HKD -118.00.", [data]).ok


def test_reduce_withholds_only_the_offending_figure() -> None:
    text = "You can safely spend HKD 8,582.00. You also have HKD 4,000.00 spare."
    verdict = verifier.reconcile(text, [BUDGET])
    assert not verdict.ok
    reduced = verifier.reduce(verdict)
    assert "HKD 8,582.00" in reduced
    assert "4,000.00" not in reduced
    assert "1 figure(s) withheld" in reduced


def test_reduce_keeps_a_traceable_figure_sharing_a_sentence() -> None:
    """Regression 2026-11-02: dropping the whole sentence also deleted the
    traceable half of a mixed sentence, so a balance question lost its balance."""
    text = "You hold HKD 8,582.00 today, rising to HKD 4,000.00 after rent."
    verdict = verifier.reconcile(text, [BUDGET])
    assert not verdict.ok
    reduced = verifier.reduce(verdict)
    assert "HKD 8,582.00" in reduced
    assert "4,000.00" not in reduced
    assert "figure withheld" in reduced


def test_reduce_says_so_when_nothing_survives() -> None:
    verdict = verifier.reconcile("You have HKD 12,345.67 left.", [BUDGET])
    assert "could not verify any of the figures" in verifier.reduce(verdict)


def test_summarise_records_the_rejection_for_m7() -> None:
    summary = verifier.summarise(verifier.reconcile("Spend HKD 1,000.00.", [BUDGET]))
    assert summary["ok"] is False
    assert summary["money_claims"] == 1
    assert summary["unmatched"][0]["value"] == "1000.00"


def test_regeneration_instruction_names_the_bad_figure() -> None:
    verdict = verifier.reconcile("You have HKD 7,777.77 left.", [BUDGET])
    instruction = verifier.regeneration_instruction(verdict)
    assert "7,777.77" in instruction
    assert "figure verifier" in instruction


def test_no_tool_output_means_no_figure_is_allowed() -> None:
    assert not verifier.reconcile("You have HKD 10.00.", []).ok
