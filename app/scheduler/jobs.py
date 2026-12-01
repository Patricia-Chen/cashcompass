"""Scheduled job handlers (PRD section 9.5, doc 04 section 3.3).

Every handler writes rows and nothing else: reports, alert events, notifications.
Nothing is ever sent anywhere (invariant I5). A handler receives a scoped
repository bundle for one user, or the bare session for a global system job.

Weekly and monthly report jobs are registered by the reports milestone; the three
system jobs below are the ones the projection and alert features depend on.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, time as dtime
from typing import Any, Optional

from sqlalchemy.orm import Session

from app import clock
from app.data.models import ReportKind
from app.data.repositories import Scoped
from app.engines import anomaly as anomaly_engine
from app.engines import fx as fx_engine
from app.engines import projection as projection_engine
from app.engines import report as report_engine
from app.engines import safe_to_spend as sts_engine
from app.engines import snapshot as snapshot_builder
from app.engines.money import format_hkd

log = logging.getLogger(__name__)


# ── global system job ─────────────────────────────────────────────────────
def run_fx_refresh(db: Session) -> dict[str, Any]:
    """Daily 03:00. Refreshes the dated rate table; a failure keeps the last
    known rate and records staleness rather than blocking anything (A3)."""
    result = fx_engine.refresh(db)
    db.commit()
    return {"rates": result}


# ── per-user jobs ─────────────────────────────────────────────────────────
def run_projection_refresh(scoped: Scoped) -> dict[str, Any]:
    """Daily 04:00. Recomputes the projection so the dashboard is not the first
    thing to pay for it, and returns the headline figures for the run record."""
    snap = snapshot_builder.build(scoped)
    projection = projection_engine.project(snap)
    return {
        "horizon_days": projection.horizon_days,
        "first_shortfall_date": (
            projection.first_shortfall_date.isoformat()
            if projection.first_shortfall_date else None
        ),
        "min_balance_hkd": str(projection.min_balance_hkd),
        "closing_balance_hkd": str(projection.closing_balance_hkd),
    }


def run_alert_eval(scoped: Scoped) -> dict[str, Any]:
    """Daily 04:00, after the projection refresh. Evaluates exactly the three
    event alerts of section 9.5. All three default to disabled [D5]; a rule that
    is off is never evaluated, and a rule inside its cooldown never re-fires."""
    user = scoped.user
    if _in_quiet_hours(user, clock.now()):
        return {"skipped": "quiet_hours"}

    rules = {rule.type: rule for rule in scoped.alert_rules.all() if rule.enabled}
    if not rules:
        return {"skipped": "no_enabled_rules"}

    snap = snapshot_builder.build(scoped)
    fired: list[str] = []
    now = datetime.now(UTC)

    budget_rule = rules.get(_AlertType.budget_threshold)
    if budget_rule is not None and _cooled_down(budget_rule, now):
        message = _budget_alert(scoped, snap, budget_rule)
        if message:
            _fire(scoped, budget_rule, "budget_threshold", message[0], message[1], "/budgets")
            fired.append("budget_threshold")

    shortfall_rule = rules.get(_AlertType.shortfall_7d)
    if shortfall_rule is not None and _cooled_down(shortfall_rule, now):
        projection = projection_engine.project(snap)
        horizon = int(shortfall_rule.horizon_days or 7)
        if projection.shortfall_within(horizon) and projection.first_shortfall_date:
            balance = projection.balance_on(projection.first_shortfall_date)
            _fire(
                scoped, shortfall_rule, "shortfall_7d",
                f"Projected shortfall on {projection.first_shortfall_date.isoformat()}",
                f"Your balance is projected to fall below your safety buffer of "
                f"{format_hkd(snap.safety_buffer)} on "
                f"{projection.first_shortfall_date.isoformat()}"
                + (f", at {format_hkd(balance)}." if balance is not None else "."),
                "/forecast",
            )
            fired.append("shortfall_7d")

    unusual_rule = rules.get(_AlertType.unusual_transaction)
    if unusual_rule is not None and _cooled_down(unusual_rule, now):
        findings = anomaly_engine.detect(scoped, window_days=14)
        if findings:
            first = findings[0]
            _fire(
                scoped, unusual_rule, "unusual_transaction",
                f"{len(findings)} unusual item(s) in the last 14 days",
                f"Most recent: {first.reason}", "/transactions?review=unusual",
            )
            fired.append("unusual_transaction")

    scoped.commit()
    return {"fired": fired}


# ── scheduled reports (US-5.1, US-5.2, PRD section 9.5) ───────────────────
def run_weekly_summary(scoped: Scoped) -> dict[str, Any]:
    """Monday 08:00. Generates the summary for the week that just ended, stores it
    in the report reader and leaves a notification in the centre. Deterministic and
    model-free, so it is identical whether or not a provider is reachable."""
    return _generate_report(scoped, ReportKind.weekly)


def run_monthly_report(scoped: Scoped) -> dict[str, Any]:
    """Day 1, 09:00 (PRD section 9.5). Generates the report for the month that just
    ended, stores it and leaves a notification. Nothing is ever sent out (I5)."""
    return _generate_report(scoped, ReportKind.monthly)


def _generate_report(scoped: Scoped, kind: ReportKind) -> dict[str, Any]:
    """Shared body of the two report jobs: generate, store, notify.

    The runner commits after the handler returns, so this only flushes through the
    repositories. `reports.save` upserts on (kind, period_start), so a re-run after
    a crash overwrites rather than duplicates.
    """
    generated = report_engine.generate(scoped, kind)
    row = scoped.reports.save(
        kind=generated.kind, period_start=generated.period_start,
        period_end=generated.period_end, markdown=generated.markdown,
        figures=generated.figures, actor="scheduler",
    )
    title = "Weekly summary ready" if kind is ReportKind.weekly else "Monthly report ready"
    body = (
        f"Your {kind.value} report for {generated.period_start.isoformat()} to "
        f"{generated.period_end.isoformat()} is ready to read."
    )
    scoped.notifications.push(
        kind=f"{kind.value}_report", title=title, body=body, link="/reports"
    )
    return {
        "report_id": row.id, "kind": kind.value,
        "period": f"{generated.period_start.isoformat()}/{generated.period_end.isoformat()}",
    }


# ── helpers ───────────────────────────────────────────────────────────────
from app.data.models import AlertType as _AlertType  # noqa: E402  (kept local to avoid a cycle)


def _in_quiet_hours(user: Any, now: datetime) -> bool:
    start: Optional[dtime] = user.quiet_hours_start
    end: Optional[dtime] = user.quiet_hours_end
    if start is None or end is None:
        return False
    current = now.time()
    if start <= end:
        return start <= current <= end
    return current >= start or current <= end


def _cooled_down(rule: Any, now: datetime) -> bool:
    if rule.last_fired_at is None:
        return True
    last = rule.last_fired_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    return (now - last).total_seconds() >= int(rule.cooldown_hours or 0) * 3600


def _budget_alert(scoped: Scoped, snap: Any, rule: Any) -> Optional[tuple[str, str]]:
    month = clock.today().replace(day=1)
    budget = scoped.budgets.for_month(month)
    if budget is None:
        return None
    from decimal import Decimal

    limit = Decimal(str(budget.amount_hkd))
    if limit <= 0:
        return None
    spent = snap.budget_spent_hkd if snap.as_of.replace(day=1) == month else Decimal("0")
    percent = int((spent / limit * 100).to_integral_value())
    threshold = int(rule.threshold_percent or 80)
    if percent < threshold:
        return None
    return (
        f"Budget {percent}% used",
        f"You have spent {format_hkd(spent)} of your {format_hkd(limit)} budget for "
        f"{month.isoformat()[:7]}, which is {percent}%.",
    )


def _fire(scoped: Scoped, rule: Any, kind: str, title: str, body: str, link: str) -> None:
    """One notification plus the alert_event that justifies it.

    The notification is written first so the event can point at it, then the link
    is closed the other way: the two rows reference each other and neither can be
    created without the other being present.
    """
    from app.data.models import AlertEvent

    notification = scoped.notifications.push(kind=kind, title=title, body=body, link=link)
    event = AlertEvent(
        user_id=scoped.user_id, alert_rule_id=rule.id, notification_id=notification.id,
        payload={"kind": kind, "title": title, "body": body, "link": link},
    )
    scoped.db.add(event)
    scoped.db.flush()
    notification.alert_event_id = event.id
    rule.last_fired_at = datetime.now(UTC)
