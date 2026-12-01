"""The in-process scheduler (PRD section 9.5, doc 04 section 3.3).

Jobs live in the `scheduled_job` table, not in the scheduler's memory, so they
survive a restart and every execution leaves a `scheduled_job_run` row that can be
inspected afterwards. APScheduler provides only the 30-second tick; the due-time
arithmetic, the locking and the retry counter are ours, which keeps the persisted
state authoritative.

Locking uses `SELECT ... FOR UPDATE SKIP LOCKED` on the job row plus a
`locked_until` timestamp. With one worker (NFR-07) this never contends; with two,
the second one skips rather than double-runs, which is the property that matters.
"""
from __future__ import annotations

import logging
import socket
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data.models import JobKind, JobStatus, ScheduledJob, ScheduledJobRun, User
from app.data.repositories import Scoped
from app.data.session import SessionFactory, session_scope
from app.scheduler import jobs as job_handlers

log = logging.getLogger(__name__)

TICK_SECONDS = 30
LOCK_MINUTES = 10
WORKER_ID = f"{socket.gethostname()}:{uuid.uuid4().hex[:6]}"

# kind, cron, scope. The three system jobs the projection and alert features depend
# on, plus the two scheduled reports (weekly Monday 08:00, monthly day 1 09:00 per
# PRD section 9.5). The report jobs call the deterministic generator in jobs.py.
SPEC: list[tuple[JobKind, str, str]] = [
    (JobKind.fx_refresh, "0 3 * * *", "global"),
    (JobKind.projection_refresh, "0 4 * * *", "user"),
    (JobKind.alert_eval, "10 4 * * *", "user"),
    (JobKind.weekly_summary, "0 20 * * 0", "user"),
    (JobKind.monthly_report, "0 9 1 * *", "user"),
]

HANDLERS: dict[JobKind, Callable[..., Any]] = {
    JobKind.fx_refresh: lambda db, scoped: job_handlers.run_fx_refresh(db),
    JobKind.projection_refresh: lambda db, scoped: job_handlers.run_projection_refresh(scoped),
    JobKind.alert_eval: lambda db, scoped: job_handlers.run_alert_eval(scoped),
    JobKind.weekly_summary: lambda db, scoped: job_handlers.run_weekly_summary(scoped),
    JobKind.monthly_report: lambda db, scoped: job_handlers.run_monthly_report(scoped),
}


def next_run(cron: str, after: Optional[datetime] = None) -> datetime:
    base = after or datetime.now(UTC)
    if base.tzinfo is None:
        base = base.replace(tzinfo=UTC)
    result = CronTrigger.from_crontab(cron).get_next_fire_time(None, base)
    return result or base + timedelta(days=1)


def ensure_jobs(db: Session) -> int:
    """Create the job rows that do not exist yet. Idempotent, so it runs on every
    start and a redeploy cannot duplicate a job."""
    created = 0
    user_ids = list(db.scalars(select(User.id)).all())
    for kind, cron, scope in SPEC:
        owners: list[Optional[int]] = [None] if scope == "global" else list(user_ids)
        for owner in owners:
            exists = db.scalars(
                select(ScheduledJob).where(
                    ScheduledJob.kind == kind,
                    ScheduledJob.cron == cron,
                    ScheduledJob.user_id.is_(None) if owner is None
                    else ScheduledJob.user_id == owner,
                )
            ).first()
            if exists is not None:
                continue
            db.add(ScheduledJob(
                user_id=owner, kind=kind, cron=cron, enabled=True,
                next_run_at=next_run(cron),
            ))
            created += 1
    db.commit()
    if created:
        log.info("scheduler: created %d job row(s)", created)
    return created


def tick() -> dict[str, Any]:
    """One scheduler pass: run every job that is due, record each execution."""
    summary = {"ran": 0, "failed": 0, "skipped": 0}
    now = datetime.now(UTC)
    try:
        with session_scope() as db:
            ensure_jobs(db)
            due = db.execute(
                select(ScheduledJob)
                .where(ScheduledJob.enabled.is_(True), ScheduledJob.next_run_at <= now)
                .with_for_update(skip_locked=True)
                .limit(20)
            ).scalars().all()
            for job in due:
                if job.locked_until is not None and job.locked_until > now:
                    summary["skipped"] += 1
                    continue
                job.locked_by = WORKER_ID
                job.locked_until = now + timedelta(minutes=LOCK_MINUTES)
                db.flush()
                _run_one(db, job, summary)
    except Exception:  # noqa: BLE001 - a bad tick must not kill the scheduler
        log.exception("scheduler tick failed")
    return summary


def _run_one(db: Session, job: ScheduledJob, summary: dict[str, Any]) -> None:
    trace_id = uuid.uuid4().hex
    run = ScheduledJobRun(job_id=job.id, status=JobStatus.running, trace_id=trace_id)
    db.add(run)
    db.flush()

    started = datetime.now(UTC)
    error: Optional[str] = None
    try:
        handler = HANDLERS[job.kind]
        if job.user_id is None:
            result = handler(db, None)
        else:
            scoped = Scoped(db, job.user_id)
            result = handler(db, scoped)
        job.last_status = JobStatus.succeeded
        job.attempts = 0
        summary["ran"] += 1
        log.info("job %s (%s) ok: %s", job.kind.value, job.user_id or "global", result)
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        job.last_status = JobStatus.failed
        job.attempts = int(job.attempts or 0) + 1
        summary["failed"] += 1
        log.exception("job %s (%s) failed", job.kind.value, job.user_id or "global")

    run.status = job.last_status
    run.finished_at = datetime.now(UTC)
    run.error = error
    job.last_run_at = started
    job.locked_by = None
    job.locked_until = None
    # A failing job backs off instead of retrying every tick: attempts grow, so the
    # delay grows, capped at a day so it can never fall permanently behind.
    backoff = timedelta(minutes=min(60 * 24, TICK_SECONDS / 60 * (2 ** max(job.attempts, 1))))
    job.next_run_at = (
        started + backoff if job.last_status is JobStatus.failed else next_run(job.cron, started)
    )
    db.commit()


_scheduler: Optional[BackgroundScheduler] = None


def start() -> Optional[BackgroundScheduler]:
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    try:
        with session_scope() as db:
            ensure_jobs(db)
    except Exception:  # noqa: BLE001 - the app must still boot without a scheduler
        log.exception("scheduler: could not initialise job rows; running without it")
        return None
    _scheduler = BackgroundScheduler(timezone="UTC")
    _scheduler.add_job(tick, "interval", seconds=TICK_SECONDS, id="scheduler_tick",
                       max_instances=1, coalesce=True, misfire_grace_time=TICK_SECONDS * 2)
    _scheduler.start()
    log.info("scheduler started (worker %s, tick %ds)", WORKER_ID, TICK_SECONDS)
    return _scheduler


def stop() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        log.info("scheduler stopped")


def run_now(kind: str, user_id: Optional[int] = None) -> dict[str, Any]:
    """Manual trigger, used by the demo and by tests."""
    with session_scope() as db:
        job = db.scalars(
            select(ScheduledJob).where(
                ScheduledJob.kind == JobKind(kind),
                ScheduledJob.user_id.is_(None) if user_id is None
                else ScheduledJob.user_id == user_id,
            )
        ).first()
        if job is None:
            return {"error": f"no job row for {kind}"}
        summary: dict[str, Any] = {}
        _run_one(db, job, summary)
        return {"summary": summary, "next_run_at": job.next_run_at.isoformat()}
