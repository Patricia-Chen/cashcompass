"""Report generation tool (PRD section 9.2, US-5.1, S9).

`generate_report` renders the weekly summary or monthly report deterministically
(app/engines/report.py) and stores it in the in-application reader. Every figure
comes from code over stored rows (NFR-01, invariant I1); the model summarises the
returned figures and never recomputes them, so the verifier can reconcile any
number it repeats against this envelope (NFR-02).
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal, Optional

from pydantic import Field

from app.agent.schemas import Envelope, ToolArgs, ToolContext, money_str
from app.agent.tools.registry import tool
from app.data.models import ReportKind
from app.engines import report as report_engine


class GenerateReportArgs(ToolArgs):
    period: Literal["weekly", "monthly"] = Field(
        description="Which report to generate. Uses the most recently completed period."
    )
    month: Optional[str] = Field(
        default=None, pattern=r"^\d{4}-\d{2}$",
        description="For a monthly report only: a specific month YYYY-MM. "
                    "Defaults to the last completed month.",
    )


@tool(
    "generate_report",
    "Generate and store the weekly summary or monthly report, returning its key "
    "figures, up to three observations, and the rendered markdown. The report is "
    "saved to the in-application reader (/reports); there is no PDF or email "
    "(NG9, D12). Figures are computed by code over the ledger (NFR-01) -- "
    "summarise them, never recompute. Idempotent: regenerating a period overwrites "
    "the stored copy.",
    args=GenerateReportArgs, kind="generate", writes=True,
)
def generate_report(ctx: ToolContext, args: GenerateReportArgs) -> Envelope:
    scoped = ctx.scoped
    kind = ReportKind(args.period)
    if args.month and kind is not ReportKind.monthly:
        return Envelope.failed("The 'month' argument only applies to a monthly report.")

    generated = report_engine.generate(scoped, kind, month=args.month)
    row = scoped.reports.save(
        kind=generated.kind, period_start=generated.period_start,
        period_end=generated.period_end, markdown=generated.markdown,
        figures=generated.figures, actor=("agent" if ctx.session_id else "user"),
    )
    scoped.commit()

    figures = generated.figures
    top = (figures["by_category"] or [None])[0]
    data: dict[str, Any] = {
        "report_id": row.id,
        "kind": kind.value,
        "period_start": generated.period_start.isoformat(),
        "period_end": generated.period_end.isoformat(),
        "income_total_hkd": money_str(Decimal(figures["income_total_hkd"])),
        "expense_total_hkd": money_str(Decimal(figures["expense_total_hkd"])),
        "net_change_hkd": money_str(Decimal(figures["net_change_hkd"])),
        "opening_balance_hkd": money_str(Decimal(figures["opening_balance_hkd"])),
        "closing_balance_hkd": money_str(Decimal(figures["closing_balance_hkd"])),
        "safe_to_spend_hkd": money_str(Decimal(figures["safe_to_spend_hkd"])),
        "days_remaining": figures["days_remaining"],
        "daily_allowance_hkd": money_str(Decimal(figures["daily_allowance_hkd"])),
        "projected_first_shortfall": figures["projected_first_shortfall"],
        "budget_used_percent": figures["budget"].get("used_percent"),
        # Every figure the markdown renders is exposed structurally as well, so
        # any number the model repeats is reconcilable by the verifier (NFR-02).
        "previous_expense_total_hkd": money_str(Decimal(figures["previous_expense_total_hkd"])),
        "expense_variance_percent": figures["expense_variance_percent"],
        "expense_variance_direction": figures["expense_variance_direction"],
        "by_category": figures["by_category"],
        "income_lines": figures["income_lines"],
        "budget": figures["budget"],
        "goals": figures["goals"],
        "safety_buffer_hkd": money_str(Decimal(figures["safety_buffer_hkd"])),
        "current_balance_hkd": money_str(Decimal(figures["current_balance_hkd"])),
        "projected_closing_balance_hkd": money_str(
            Decimal(figures["projected_closing_balance_hkd"])),
        "top_category": (
            {"name": top["name"], "total_hkd": money_str(Decimal(top["total_hkd"])),
             "share_percent": top.get("share_percent")} if top else None
        ),
        "goal_count": len(figures["goals"]),
        "observations": figures["observations"],
        "reader_link": "/reports",
        "markdown": generated.markdown,
    }
    return Envelope.ok(
        data, base_currency="HKD",
        presentation_hint=(
            "The full report is stored in the reader at /reports. Summarise the key "
            "figures and observations above; present the markdown only if the user "
            "asks to see the whole report."
        ),
    )
