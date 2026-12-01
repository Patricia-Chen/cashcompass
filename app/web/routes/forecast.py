"""Forecast (S8): the full projection, its shortfall marker and its assumptions.

The assumption list is read-only (FR-21). The projection is computed by exactly one
function (PRD section 9.9), so the chart, the shortfall date and the agent's
`forecast_cashflow` tool cannot disagree.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from app.auth.deps import CurrentUser, ScopedDep
from app.config import get_settings
from app.web import viewmodels
from app.web.render import render

settings = get_settings()
router = APIRouter(tags=["forecast"])


@router.get("/forecast", response_class=HTMLResponse)
def forecast(
    request: Request, user: CurrentUser, scoped: ScopedDep,
    horizon: int = Query(default=settings.projection_horizon_days, ge=7, le=365),
) -> Any:
    projection = viewmodels.projection_view(scoped, horizon_days=horizon)
    safe = viewmodels.safe_to_spend_view(scoped)
    obligations = _upcoming_obligations(scoped, horizon)
    return render(
        request, "forecast.html", active="forecast", scoped=scoped,
        projection=projection, safe=safe, obligations=obligations, horizon=horizon,
        chart_labels=[day["on"].isoformat() for day in projection["days"]],
        chart_balances=[str(day["balance"]) for day in projection["days"]],
        chart_income=[str(day["income"]) for day in projection["days"]],
        chart_obligations=[str(day["obligations"]) for day in projection["days"]],
        chart_buffer=[str(projection["safety_buffer"])] * len(projection["days"]),
        shortfall_date=(
            projection["first_shortfall_date"].isoformat()
            if projection["first_shortfall_date"] else None
        ),
    )


def _upcoming_obligations(scoped: Any, horizon: int) -> list[dict[str, Any]]:
    from datetime import timedelta

    from app import clock
    from app.engines import snapshot as snapshot_builder
    from app.engines.money import format_hkd

    snap = snapshot_builder.build(scoped, horizon_days=horizon)
    start = clock.today()
    end = start + timedelta(days=horizon)
    return [
        {"on": item.on, "label": item.label, "amount_hkd": item.amount_hkd,
         "kind": item.kind, "deferrable": item.deferrable,
         "display": format_hkd(item.amount_hkd)}
        for item in sorted(snap.obligations, key=lambda entry: entry.on)
        if start <= item.on <= end
    ]
