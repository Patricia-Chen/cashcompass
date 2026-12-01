"""SQLAlchemy 2.0 models for the 25 entities listed in PRD §11.

Invariants enforced here rather than in application code:
  I3  transaction.amount_hkd is a GENERATED STORED column - it cannot drift
      from the fx_rate snapshot taken at write time (NFR-03, A5).
  I4  every user-owned table carries user_id; access goes through Scoped (see
      repositories.py). There is no unscoped session factory in the app.
"""
from __future__ import annotations

import enum
from datetime import date, datetime, time
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

MONEY = Numeric(14, 2)
RATE = Numeric(18, 8)


class Base(DeclarativeBase):
    pass


class BigIntPK(BigInteger):
    pass


# ── enums ─────────────────────────────────────────────────────────────────
class AccountType(str, enum.Enum):
    cash = "cash"
    debit = "debit"
    credit = "credit"      # [D1] an ordinary account: no billing cycle, no rewards
    ewallet = "ewallet"


class TxDirection(str, enum.Enum):
    income = "income"
    expense = "expense"
    transfer = "transfer"


class TxSource(str, enum.Enum):
    nl = "nl"
    receipt = "receipt"
    csv = "csv"
    manual = "manual"
    api = "api"


class CategoryKind(str, enum.Enum):
    income = "income"
    expense = "expense"
    transfer = "transfer"


class RuleSource(str, enum.Enum):
    system = "system"
    learned = "learned"
    user = "user"


class Frequency(str, enum.Enum):
    weekly = "weekly"
    monthly = "monthly"
    quarterly = "quarterly"
    yearly = "yearly"
    once = "once"


class GoalStatus(str, enum.Enum):
    active = "active"
    paused = "paused"
    achieved = "achieved"
    abandoned = "abandoned"


class AlertType(str, enum.Enum):
    budget_threshold = "budget_threshold"
    shortfall_7d = "shortfall_7d"
    unusual_transaction = "unusual_transaction"


class ReportKind(str, enum.Enum):
    weekly = "weekly"
    monthly = "monthly"


class JobKind(str, enum.Enum):
    fx_refresh = "fx_refresh"
    projection_refresh = "projection_refresh"
    weekly_summary = "weekly_summary"
    monthly_report = "monthly_report"
    alert_eval = "alert_eval"


class JobStatus(str, enum.Enum):
    pending = "pending"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"
    skipped = "skipped"


class MessageRole(str, enum.Enum):
    system = "system"
    user = "user"
    assistant = "assistant"
    tool = "tool"


class MemorySource(str, enum.Enum):
    stated = "stated"
    inferred = "inferred"
    imported = "imported"
    system = "system"

# PostgreSQL enum types shared by more than one table. Declared once so that
# create_all() emits a single CREATE TYPE and both tables reference it.
FREQUENCY_ENUM = Enum(Frequency, name="frequency")
JOB_STATUS_ENUM = Enum(JobStatus, name="job_status")


# ── user & auth ───────────────────────────────────────────────────────────
class User(Base):
    """No email, no role, no invite code, no base currency. [D13] [D10] [D7]"""

    __tablename__ = "app_user"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[Optional[str]] = mapped_column(String(120))
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Hong_Kong")

    safety_buffer_hkd: Mapped[Decimal] = mapped_column(
        MONEY, nullable=False, default=Decimal("500")
    )
    large_purchase_threshold_hkd: Mapped[Decimal] = mapped_column(
        MONEY, nullable=False, default=Decimal("2000")
    )
    quiet_hours_start: Mapped[Optional[time]] = mapped_column(Time)
    quiet_hours_end: Mapped[Optional[time]] = mapped_column(Time)
    daily_token_budget: Mapped[int] = mapped_column(Integer, nullable=False, default=10_000_000)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("uq_user_username_lower", func.lower(username), unique=True),
        CheckConstraint("safety_buffer_hkd >= 0", name="ck_user_buffer_non_negative"),
    )


class AppSession(Base):
    """Physical table behind A6: server-side sessions (NFR-09)."""

    __tablename__ = "app_session"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    csrf_token: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


# ── accounts, income, categories ──────────────────────────────────────────
class Account(Base):
    __tablename__ = "account"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    type: Mapped[AccountType] = mapped_column(
        Enum(AccountType, name="account_type"), nullable=False, default=AccountType.debit
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="HKD")
    opening_balance: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_account_user_name"),)


class IncomeSource(Base):
    __tablename__ = "income_source"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="HKD")
    frequency: Mapped[Frequency] = mapped_column(FREQUENCY_ENUM, nullable=False,
                                                 default=Frequency.monthly)
    expected_day: Mapped[Optional[int]] = mapped_column(SmallInteger)
    account_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("account.id", ondelete="SET NULL")
    )
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    valid_from: Mapped[Optional[date]] = mapped_column(Date)
    valid_to: Mapped[Optional[date]] = mapped_column(Date)

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_income_amount_positive"),
        CheckConstraint("expected_day IS NULL OR (expected_day BETWEEN 1 AND 28)",
                        name="ck_income_expected_day"),
    )


class Category(Base):
    """user_id NULL means a system-provided taxonomy row (PRD §17.1)."""

    __tablename__ = "category"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), index=True
    )
    parent_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("category.id", ondelete="SET NULL")
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    kind: Mapped[CategoryKind] = mapped_column(Enum(CategoryKind, name="category_kind"), nullable=False)
    is_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    sort_order: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)


class CategoryRule(Base):
    """Procedural memory: PRD §9.12 stages 1-3. Lower priority number wins."""

    __tablename__ = "category_rule"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), index=True
    )
    source: Mapped[RuleSource] = mapped_column(Enum(RuleSource, name="rule_source"), nullable=False)
    match_merchant: Mapped[Optional[str]] = mapped_column(Text)
    match_keyword: Mapped[Optional[str]] = mapped_column(Text)
    category_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("category.id", ondelete="CASCADE"), nullable=False
    )
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=100)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    hits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_category_rule_lookup", "user_id", "match_merchant",
              postgresql_where=revoked_at.is_(None)),
    )

# ── imports & exchange rates ──────────────────────────────────────────────
class ImportBatch(Base):
    __tablename__ = "import_batch"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    file_name: Mapped[str] = mapped_column(Text, nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_path: Mapped[str] = mapped_column(Text, nullable=False)
    adapter: Mapped[Optional[str]] = mapped_column(String(40))
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    inserted_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped_duplicate_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="uploaded")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (UniqueConstraint("user_id", "file_sha256", name="uq_import_user_file"),)


class ExchangeRate(Base):
    """System table: no user_id. One row per (currency, date)."""

    __tablename__ = "exchange_rate"

    currency: Mapped[str] = mapped_column(String(3), primary_key=True)
    rate_date: Mapped[date] = mapped_column(Date, primary_key=True)
    rate_to_hkd: Mapped[Decimal] = mapped_column(RATE, nullable=False)
    source: Mapped[str] = mapped_column(String(40), nullable=False, default="frankfurter")
    is_stale_fallback: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ── transactions ──────────────────────────────────────────────────────────
class Transaction(Base):
    """The ledger. amount is always positive; direction carries the sign.

    amount_hkd is GENERATED STORED from (amount * fx_rate) so invariant I3 is
    structural: no code path can write an HKD figure that disagrees with the
    rate snapshotted at write time.
    """

    __tablename__ = "transaction"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False
    )
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    category_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("category.id", ondelete="SET NULL")
    )
    direction: Mapped[TxDirection] = mapped_column(
        Enum(TxDirection, name="tx_direction"), nullable=False
    )
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="HKD")
    fx_rate: Mapped[Decimal] = mapped_column(RATE, nullable=False, default=Decimal("1"))
    amount_hkd: Mapped[Decimal] = mapped_column(
        MONEY, Computed("round(amount * fx_rate, 2)", persisted=True), nullable=False
    )
    occurred_on: Mapped[date] = mapped_column(Date, nullable=False)
    merchant_raw: Mapped[Optional[str]] = mapped_column(Text)
    merchant: Mapped[Optional[str]] = mapped_column(Text)
    note: Mapped[Optional[str]] = mapped_column(Text)
    source: Mapped[TxSource] = mapped_column(Enum(TxSource, name="tx_source"), nullable=False)
    import_batch_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("import_batch.id", ondelete="SET NULL")
    )
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(128))
    dedup_fingerprint: Mapped[Optional[str]] = mapped_column(String(64))
    auto_confidence: Mapped[Optional[Decimal]] = mapped_column(Numeric(4, 3))
    provisional: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    user_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    category: Mapped[Optional[Category]] = relationship(lazy="joined")
    account: Mapped[Account] = relationship(lazy="joined")

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_tx_amount_positive"),
        UniqueConstraint("user_id", "idempotency_key", name="uq_tx_user_idempotency"),
        Index("ix_tx_user_date", "user_id", occurred_on.desc()),
        Index("ix_tx_user_cat_date", "user_id", "category_id", occurred_on.desc()),
        Index("ix_tx_user_merchant", "user_id", "merchant"),
        Index("ix_tx_import_dedup", "user_id", "dedup_fingerprint",
              unique=True, postgresql_where=(source == TxSource.csv)),
        Index("ix_tx_provisional", "user_id", postgresql_where=(provisional.is_(True))),
        Index("ix_tx_uncategorised", "user_id", postgresql_where=category_id.is_(None)),
    )


# ── budgets, goals, recurring obligations ─────────────────────────────────
class Budget(Base):
    """[D2] a simple monthly total. There is deliberately no rollover column."""

    __tablename__ = "budget"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    period_month: Mapped[date] = mapped_column(Date, nullable=False)
    amount_hkd: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("amount_hkd > 0", name="ck_budget_positive"),
        UniqueConstraint("user_id", "period_month", name="uq_budget_user_month"),
    )


class BudgetCategoryCap(Base):
    """FR-18 (Should)."""

    __tablename__ = "budget_category_cap"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    budget_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("budget.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    category_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("category.id", ondelete="CASCADE"), nullable=False
    )
    amount_hkd: Mapped[Decimal] = mapped_column(MONEY, nullable=False)

    __table_args__ = (
        CheckConstraint("amount_hkd > 0", name="ck_cap_positive"),
        UniqueConstraint("budget_id", "category_id", name="uq_cap_budget_category"),
    )


class Goal(Base):
    __tablename__ = "goal"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    target_amount_hkd: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    saved_amount_hkd: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    deadline: Mapped[date] = mapped_column(Date, nullable=False)
    suggested_monthly_hkd: Mapped[Optional[Decimal]] = mapped_column(MONEY)
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=100)
    status: Mapped[GoalStatus] = mapped_column(
        Enum(GoalStatus, name="goal_status"), nullable=False, default=GoalStatus.active
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (CheckConstraint("target_amount_hkd > 0", name="ck_goal_target_positive"),)


class GoalContribution(Base):
    __tablename__ = "goal_contribution"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    goal_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("goal.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    amount_hkd: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    contributed_on: Mapped[date] = mapped_column(Date, nullable=False)
    transaction_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("transaction.id", ondelete="SET NULL")
    )
    note: Mapped[Optional[str]] = mapped_column(Text)


class RecurringRule(Base):
    """User-declared obligations consumed by the projection engine (§7.2)."""

    __tablename__ = "recurring_rule"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    label: Mapped[str] = mapped_column(String(160), nullable=False)
    category_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("category.id", ondelete="SET NULL")
    )
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="HKD")
    frequency: Mapped[Frequency] = mapped_column(FREQUENCY_ENUM, nullable=False,
                                                 default=Frequency.monthly)
    day_of_month: Mapped[Optional[int]] = mapped_column(SmallInteger)
    account_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("account.id", ondelete="SET NULL")
    )
    is_committed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    valid_from: Mapped[Optional[date]] = mapped_column(Date)
    valid_to: Mapped[Optional[date]] = mapped_column(Date)

    __table_args__ = (CheckConstraint("amount > 0", name="ck_recurring_amount_positive"),)

# ── alerts, notifications, reports ────────────────────────────────────────
class AlertRule(Base):
    """Exactly the three event alerts of PRD §9.5. All default to disabled [D5]."""

    __tablename__ = "alert_rule"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    type: Mapped[AlertType] = mapped_column(Enum(AlertType, name="alert_type"), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    threshold_percent: Mapped[Optional[int]] = mapped_column(SmallInteger)
    threshold_hkd: Mapped[Optional[Decimal]] = mapped_column(MONEY)
    horizon_days: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=7)
    cooldown_hours: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=24)
    last_fired_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("user_id", "type", "threshold_percent", name="uq_alert_rule"),
    )


class Notification(Base):
    """In-application only. `link` is an internal route; nothing is sent out (I5)."""

    __tablename__ = "notification"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[Optional[dict]] = mapped_column(JSONB)
    link: Mapped[Optional[str]] = mapped_column(Text)
    alert_event_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    read_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index("ix_notification_unread", "user_id", created_at.desc(),
              postgresql_where=read_at.is_(None)),
    )


class AlertEvent(Base):
    __tablename__ = "alert_event"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    alert_rule_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("alert_rule.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    fired_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    notification_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("notification.id", ondelete="SET NULL")
    )


class Report(Base):
    """A10: markdown stored, rendered on read. No artefact, no file, no PDF."""

    __tablename__ = "report"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[ReportKind] = mapped_column(Enum(ReportKind, name="report_kind"), nullable=False)
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    markdown: Mapped[str] = mapped_column(Text, nullable=False)
    figures: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    prompt_version: Mapped[Optional[str]] = mapped_column(String(40))
    model: Mapped[Optional[str]] = mapped_column(String(80))
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("user_id", "kind", "period_start", name="uq_report_period"),
    )


# ── scheduler ─────────────────────────────────────────────────────────────
class ScheduledJob(Base):
    """user_id NULL means a global system job (fx_refresh)."""

    __tablename__ = "scheduled_job"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[JobKind] = mapped_column(Enum(JobKind, name="job_kind"), nullable=False)
    cron: Mapped[str] = mapped_column(String(60), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[Optional[JobStatus]] = mapped_column(JOB_STATUS_ENUM)
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    locked_by: Mapped[Optional[str]] = mapped_column(String(80))
    locked_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    __table_args__ = (UniqueConstraint("user_id", "kind", "cron", name="uq_job_user_kind"),)


class ScheduledJobRun(Base):
    """Physical table: PRD §9.5 requires every execution to be recorded. Append-only."""

    __tablename__ = "scheduled_job_run"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("scheduled_job.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[JobStatus] = mapped_column(JOB_STATUS_ENUM, nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    error: Mapped[Optional[str]] = mapped_column(Text)
    trace_id: Mapped[Optional[str]] = mapped_column(String(64))

    __table_args__ = (Index("ix_job_run_job_started", "job_id", started_at.desc()),)


# ── memory ────────────────────────────────────────────────────────────────
class MemoryProfile(Base):
    """Versioned facts. A contradiction closes the old row; it never overwrites."""

    __tablename__ = "memory_profile"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False
    )
    key: Mapped[str] = mapped_column(String(60), nullable=False)
    value: Mapped[dict] = mapped_column(JSONB, nullable=False)
    confidence: Mapped[Optional[Decimal]] = mapped_column(Numeric(4, 3))
    source: Mapped[MemorySource] = mapped_column(
        Enum(MemorySource, name="memory_source"), nullable=False, default=MemorySource.stated
    )
    valid_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    valid_to: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    superseded_by: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("memory_profile.id", ondelete="SET NULL")
    )
    session_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_memory_profile_current", "user_id", "key", unique=True,
              postgresql_where=valid_to.is_(None)),
        Index("ix_memory_profile_recent", "user_id", valid_from.desc()),
    )


class MemoryEpisode(Base):
    """A2: the table and the write are Must; vector retrieval is Should."""

    __tablename__ = "memory_episode"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[Optional[list[float]]] = mapped_column(JSONB)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ── conversation ──────────────────────────────────────────────────────────
class Session(Base):
    __tablename__ = "chat_session"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[Optional[str]] = mapped_column(String(200))
    summary: Mapped[Optional[str]] = mapped_column(Text)
    summarized_through_message_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class Message(Base):
    """Append-only. tool_envelopes keeps every {status,data,error?,meta} so the
    verifier and metric M7 can be recomputed offline from the row alone."""

    __tablename__ = "message"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chat_session.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[MessageRole] = mapped_column(Enum(MessageRole, name="message_role"), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    tool_calls: Mapped[Optional[list]] = mapped_column(JSONB)
    tool_envelopes: Mapped[Optional[list]] = mapped_column(JSONB)
    prompt_version: Mapped[Optional[str]] = mapped_column(String(40))
    model: Mapped[Optional[str]] = mapped_column(String(80))
    input_tokens: Mapped[Optional[int]] = mapped_column(Integer)
    output_tokens: Mapped[Optional[int]] = mapped_column(Integer)
    latency_ms: Mapped[Optional[int]] = mapped_column(Integer)
    first_token_ms: Mapped[Optional[int]] = mapped_column(Integer)
    trace_id: Mapped[Optional[str]] = mapped_column(String(64))
    feedback_score: Mapped[Optional[int]] = mapped_column(SmallInteger)
    feedback_text: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("ix_message_session_id", "session_id", "id"),)


# ── audit ─────────────────────────────────────────────────────────────────
class AuditLog(Base):
    """Append-only (NFR-16). before_image is what makes the 24 h undo work (A9)."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False
    )
    actor: Mapped[str] = mapped_column(String(20), nullable=False)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(40), nullable=False)
    entity_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    before_image: Mapped[Optional[dict]] = mapped_column(JSONB)
    after_image: Mapped[Optional[dict]] = mapped_column(JSONB)
    reason: Mapped[Optional[str]] = mapped_column(Text)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(128))
    trace_id: Mapped[Optional[str]] = mapped_column(String(64))
    reversible_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    undone_by_audit_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("audit_log.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_audit_user_created", "user_id", created_at.desc()),
        Index("ix_audit_undoable", "user_id", "reversible_until",
              postgresql_where=undone_by_audit_id.is_(None)),
    )


# ── knowledge & evaluation ────────────────────────────────────────────────
class HelpDocument(Base):
    """System table. FR-36 (Should)."""

    __tablename__ = "help_document"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    slug: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str] = mapped_column(String(20), nullable=False, default="1")
    effective_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class HelpDocumentChunk(Base):
    """Physical child of help_document."""

    __tablename__ = "help_document_chunk"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    help_document_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("help_document.id", ondelete="CASCADE"), nullable=False
    )
    ordinal: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[Optional[list[float]]] = mapped_column(JSONB)

    __table_args__ = (
        UniqueConstraint("help_document_id", "ordinal", name="uq_chunk_ordinal"),
    )


class EvalRun(Base):
    """System table. NFR-18: every run is bound to a SHA, prompt and model."""

    __tablename__ = "eval_run"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    git_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(40), nullable=False)
    model: Mapped[str] = mapped_column(String(80), nullable=False)
    dataset_version: Mapped[str] = mapped_column(String(40), nullable=False)
    metrics: Mapped[dict] = mapped_column(JSONB, nullable=False)
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
