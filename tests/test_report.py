"""Pure coverage for the report generator (app/engines/report.py).

`generate()` reads the ledger, so it is exercised by the live smoke run; these
tests pin the deterministic pieces that decide *which* period is reported, how a
figure becomes a percentage, how user text is escaped before it can reach the
Markdown renderer, and that the rendered document carries every section and every
stored figure (invariant I2: a report is a rendering of computed numbers).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.data.models import ReportKind
from app.engines import report


class _Proj:
    def __init__(self, shortfall: date | None = None, horizon: int = 90) -> None:
        self.first_shortfall_date = shortfall
        self.horizon_days = horizon


def _figures(**over) -> dict:
    base = {
        "kind": "monthly", "period_start": "2026-09-01", "period_end": "2026-09-30",
        "generated_for_today": "2026-10-01",
        "opening_balance_hkd": "4000.00", "closing_balance_hkd": "3800.00",
        "net_change_hkd": "-200.00", "income_total_hkd": "8000.00",
        "expense_total_hkd": "8200.00", "previous_expense_total_hkd": "7000.00",
        "income_lines": [{"label": "Stipend", "amount_hkd": "8000.00", "on": "2026-09-03"}],
        "by_category": [{"name": "Dining", "total_hkd": "3000.00", "count": 10,
                         "share_percent": "36.6"}],
        "budget": {"set": True, "amount_hkd": "5000.00", "spent_hkd": "8200.00",
                   "remaining_hkd": "-3200.00", "used_percent": "164.0"},
        "goals": [{"name": "Laptop", "saved_hkd": "1200.00", "target_hkd": "9000.00",
                   "percent": "13.3", "deadline": "2027-06-15"}],
        "safe_to_spend_hkd": "8000.00", "days_remaining": 18,
        "daily_allowance_hkd": "444.44", "safety_buffer_hkd": "500.00",
        "projection_horizon_days": 90, "projected_first_shortfall": None,
        "projected_closing_balance_hkd": "9000.00", "observations": [],
    }
    base.update(over)
    return base


def test_resolve_period_monthly_defaults_to_last_completed_month() -> None:
    start, end = report.resolve_period(ReportKind.monthly, as_of=date(2026, 10, 13))
    assert (start, end) == (date(2026, 9, 1), date(2026, 9, 30))


def test_resolve_period_monthly_honours_explicit_month() -> None:
    start, end = report.resolve_period(ReportKind.monthly, month="2026-08")
    assert (start, end) == (date(2026, 8, 1), date(2026, 8, 31))


def test_resolve_period_weekly_is_the_week_containing_as_of() -> None:
    # Tuesday 13 Oct 2026 -> Monday 12 .. Sunday 18
    start, end = report.resolve_period(ReportKind.weekly, as_of=date(2026, 10, 13))
    assert (start, end) == (date(2026, 10, 12), date(2026, 10, 18))


def test_pct_and_escape_helpers() -> None:
    assert report._pct(Decimal("50"), Decimal("200")) == Decimal("25.0")
    assert report._pct(Decimal("50"), Decimal("0")) is None
    assert report._esc("<b>&</b>") == "&lt;b&gt;&amp;&lt;/b&gt;"


def test_observations_are_capped_and_grounded() -> None:
    obs = report._observations(ReportKind.monthly, _figures(), _Proj())
    assert 1 <= len(obs) <= 3
    assert all(isinstance(o, str) and o for o in obs)
    assert any("Dining" in o for o in obs)          # top category
    assert any("over budget" in o for o in obs)     # 164% used


def test_render_monthly_carries_every_section_and_figure() -> None:
    figures = _figures()
    md = report._render(ReportKind.monthly, date(2026, 9, 1), date(2026, 9, 30),
                        figures, ["Top spending category was Dining."], _Proj())
    for heading in ("# Monthly report", "## Position", "## Income", "## Spending",
                    "## Variance", "## Next month", "## Observations"):
        assert heading in md
    assert "HKD 8,200.00" in md          # expense total, rendered
    assert "164.0%" in md                # budget used
    assert "Dining" in md


def test_render_weekly_uses_look_ahead_and_shortfall() -> None:
    figures = _figures(kind="weekly")
    md = report._render(ReportKind.weekly, date(2026, 10, 5), date(2026, 10, 11),
                        figures, [], _Proj(shortfall=date(2026, 11, 2)))
    assert "## Look ahead" in md
    assert "## Next month" not in md
    assert "2026-11-02" in md            # projected shortfall date is surfaced


def test_report_envelope_figures_are_reconcilable_by_the_verifier() -> None:
    """Regression: percentages that existed only inside the rendered markdown
    (per-category shares, the expense variance) made the figure verifier fail a
    faithful summary answer, which was then reduced to an empty fallback. Every
    rendered figure must be structurally present in the envelope (NFR-02)."""
    from app.agent import verifier

    figures = _figures()
    envelope = {
        "status": "ok",
        "data": {
            "expense_total_hkd": "8200.00",
            "previous_expense_total_hkd": "7000.00",
            "expense_variance_percent": "17.1",
            "expense_variance_direction": "up",
            "by_category": figures["by_category"],
            "budget": figures["budget"],
            "goals": figures["goals"],
        },
        "meta": {"tool": "generate_report", "base_currency": "HKD"},
    }
    answer = (
        "Spending was up 17.1% versus the previous month (HKD 7,000.00 to "
        "HKD 8,200.00). Dining was 36.6% of spending at HKD 3,000.00, and the "
        "budget is 164.0% used."
    )
    verdict = verifier.reconcile(answer, [envelope])
    assert verdict.ok, [claim.raw for claim in verdict.unmatched]
