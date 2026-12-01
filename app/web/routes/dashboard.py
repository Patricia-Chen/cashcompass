"""Dashboard (S3): safe-to-spend as the hero figure, with everything behind it.

The hero number is expandable into its five terms (FR-19) so the most-quoted
figure in the product is also the most traceable. Every value on this page comes
from the same engines the agent's tools call, through the same view models.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.auth.deps import CurrentUser, ScopedDep
from app.web import viewmodels
from app.web.render import render

router = APIRouter(tags=["dashboard"])


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, user: CurrentUser, scoped: ScopedDep) -> Any:
    from app.engines import snapshot as snapshot_builder
    from app.config import get_settings

    settings = get_settings()
    snap = snapshot_builder.build(scoped, horizon_days=settings.projection_horizon_days)

    safe = viewmodels.safe_to_spend_view(scoped, snap=snap)
    month = viewmodels.month_view(scoped, snap=snap)
    projection = viewmodels.projection_view(scoped, snap=snap)
    balances = viewmodels.balances_view(scoped)
    goals = viewmodels.goals_view(scoped)

    has_data = bool(scoped.income_sources.all()) or month["expense_total"] > 0
    return render(
        request, "dashboard.html", active="dashboard", scoped=scoped,
        safe=safe, month=month, projection=projection, balances=balances,
        goals=goals, has_data=has_data,
        # The projection chart is drawn client-side from these three arrays; they
        # are the engine's own output, not a second calculation.
        chart_labels=[day["on"].isoformat() for day in projection["days"]],
        chart_balances=[str(day["balance"]) for day in projection["days"]],
        chart_buffer=[str(projection["safety_buffer"])] * len(projection["days"]),
        shortfall_date=(
            projection["first_shortfall_date"].isoformat()
            if projection["first_shortfall_date"] else None
        ),
    )