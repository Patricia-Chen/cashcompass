"""Readiness probe.

`/healthz` answers "the process is alive" and touches nothing. `/readyz` answers
"this instance can serve a request", which means the database responds and the
schema is present. The model is deliberately NOT part of readiness: a model
outage degrades the product to rule-based operation (NFR-08), it does not take it
down, so failing readiness on it would turn a degraded service into no service.
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import text

from app.data.session import SessionFactory

log = logging.getLogger(__name__)


def readiness() -> dict[str, Any]:
    report: dict[str, Any] = {"database": "unknown", "schema": "unknown", "model": "unknown"}
    try:
        with SessionFactory() as session:
            session.execute(text("SELECT 1"))
            report["database"] = "ok"
            count = session.execute(
                text("SELECT count(*) FROM information_schema.tables "
                     "WHERE table_schema = 'public'")
            ).scalar()
            report["schema"] = "ok" if int(count or 0) >= 20 else f"only {count} tables"
    except Exception as exc:  # noqa: BLE001
        report["database"] = f"error: {type(exc).__name__}"
        report["schema"] = "unknown"

    from app.llm import client as llm

    if not llm.is_configured():
        report["model"] = "not configured (degraded mode)"
    elif not llm.is_available():
        report["model"] = (
            f"unavailable - circuit open for {llm.breaker_open_seconds():.0f}s "
            f"after {llm.consecutive_failures()} failure(s) (degraded mode)"
        )
    else:
        report["model"] = "configured"
    report["ready"] = report["database"] == "ok" and report["schema"] == "ok"
    return report