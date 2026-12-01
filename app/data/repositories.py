"""Ownership-scoped data access (invariant I4, NFR-10, FR-38).

The rule this module exists to enforce: **a route or template never writes a
user_id filter.** It calls a repository that already has one bound. There is no
unscoped variant of any repository in the application, so cross-user access is
not a bug that tests might miss - it is not expressible.

The single exception is `UserDirectory`, used only by the auth layer to look a
user up *by username* before a user identity exists. It can read `app_user` and
nothing else.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import Select, and_, case, delete, func, or_, select, update
from sqlalchemy.orm import Session

from app import clock
from app.data.models import (
    Account,
    AlertRule,
    AlertType,
    AuditLog,
    Budget,
    BudgetCategoryCap,
    Category,
    CategoryKind,
    CategoryRule,
    ExchangeRate,
    Frequency,
    Goal,
    GoalContribution,
    GoalStatus,
    HelpDocument,
    HelpDocumentChunk,
    IncomeSource,
    MemoryProfile,
    Message,
    Notification,
    RecurringRule,
    Report,
    ReportKind,
    RuleSource,
    Session as ChatSession,
    Transaction,
    TxDirection,
    TxSource,
    User,
)

UNDO_WINDOW = timedelta(hours=24)


def _jsonable(value: Any) -> Any:
    """Best-effort conversion of an ORM row to a JSON-safe dict for audit images."""
    if value is None:
        return None
    out: dict[str, Any] = {}
    for column in value.__table__.columns:
        raw = getattr(value, column.name)
        if isinstance(raw, Decimal):
            raw = str(raw)
        elif isinstance(raw, (datetime, date)):
            raw = raw.isoformat()
        elif hasattr(raw, "value"):
            raw = raw.value
        out[column.name] = raw
    return out


class AuditedMixin:
    """Shared helpers for repositories that write."""

    _db: Session
    _user_id: int

    def _audit(
        self,
        *,
        action: str,
        entity: Any,
        actor: str = "user",
        before: Optional[dict[str, Any]] = None,
        reason: Optional[str] = None,
        idem: Optional[str] = None,
        reversible: bool = True,
    ) -> AuditLog:
        entry = AuditLog(
            user_id=self._user_id,
            actor=actor,
            action=action,
            entity_type=entity.__tablename__,
            entity_id=entity.id,
            before_image=before,
            after_image=_jsonable(entity),
            reason=reason,
            idempotency_key=idem,
            reversible_until=(datetime.now(UTC) + UNDO_WINDOW)
            if (reversible and actor == "user")
            else None,
        )
        self._db.add(entry)
        self._db.flush()
        return entry


class Repo(AuditedMixin):
    """Base class: binds a user once, and every query is filtered by it."""

    model: type[Any]

    def __init__(self, db: Session, user_id: int) -> None:
        self._db = db
        self._user_id = user_id

    def _base(self) -> Select:
        return select(self.model).where(self.model.user_id == self._user_id)

    def get(self, entity_id: int) -> Optional[Any]:
        return self._db.scalars(self._base().where(self.model.id == entity_id)).first()

    def require(self, entity_id: int) -> Any:
        row = self.get(entity_id)
        if row is None:
            # Deliberately a 404 and not a 403: existence of another user's row
            # must not be observable.
            raise KeyError(f"{self.model.__tablename__}/{entity_id} not found")
        return row

    def all(self) -> Sequence[Any]:
        return self._db.scalars(self._base()).all()


class AccountRepo(Repo):
    model = Account

    def create(
        self, *, name: str, type: str = "debit", currency: str = "HKD",
        opening_balance: Decimal = Decimal("0"), actor: str = "user",
    ) -> Account:
        row = Account(
            user_id=self._user_id, name=name, type=type, currency=currency,
            opening_balance=opening_balance,
        )
        self._db.add(row)
        self._db.flush()
        self._audit(action="create", entity=row, actor=actor)
        return row

    def balances_hkd(self) -> dict[int, Decimal]:
        """Opening balance plus signed transaction totals, per account, in HKD."""
        signed = case(
            (Transaction.direction == TxDirection.income, Transaction.amount_hkd),
            (Transaction.direction == TxDirection.expense, -Transaction.amount_hkd),
            else_=Decimal("0"),
        )
        rows = self._db.execute(
            select(Transaction.account_id, func.coalesce(func.sum(signed), 0))
            .where(Transaction.user_id == self._user_id)
            .group_by(Transaction.account_id)
        ).all()
        deltas = {account_id: Decimal(str(total)) for account_id, total in rows}
        out: dict[int, Decimal] = {}
        for account in self.all():
            opening = account.opening_balance * _rate_for(account.currency, self._db)
            out[account.id] = (opening + deltas.get(account.id, Decimal("0"))).quantize(
                Decimal("0.01")
            )
        return out

    def total_balance_hkd(self) -> Decimal:
        return sum(self.balances_hkd().values(), Decimal("0"))


def _rate_for(currency: str, db: Session) -> Decimal:
    """Latest known rate for a currency; 1 for HKD. Never raises (§9.13)."""
    if currency == "HKD":
        return Decimal("1")
    row = db.execute(
        select(ExchangeRate.rate_to_hkd)
        .where(ExchangeRate.currency == currency)
        .order_by(ExchangeRate.rate_date.desc())
        .limit(1)
    ).scalar_one_or_none()
    return Decimal("1") if row is None else Decimal(str(row))


class IncomeSourceRepo(Repo):
    model = IncomeSource

    def create(self, **kwargs: Any) -> IncomeSource:
        actor = kwargs.pop("actor", "user")
        row = IncomeSource(user_id=self._user_id, **kwargs)
        self._db.add(row)
        self._db.flush()
        self._audit(action="create", entity=row, actor=actor)
        return row

    def active(self, as_of: date) -> Sequence[IncomeSource]:
        return self._db.scalars(
            self._base().where(
                IncomeSource.active.is_(True),
                or_(IncomeSource.valid_from.is_(None), IncomeSource.valid_from <= as_of),
                or_(IncomeSource.valid_to.is_(None), IncomeSource.valid_to >= as_of),
            )
        ).all()


class CategoryRepo(Repo):
    """Categories are user-owned *or* system-owned. A user sees the union."""

    model = Category

    def _visible(self) -> Select:
        return select(Category).where(
            or_(Category.user_id == self._user_id, Category.is_system.is_(True))
        )

    def all(self) -> Sequence[Category]:  # type: ignore[override]
        return self._db.scalars(self._visible().order_by(Category.kind, Category.sort_order)).all()

    def get(self, entity_id: int) -> Optional[Category]:  # type: ignore[override]
        return self._db.scalars(self._visible().where(Category.id == entity_id)).first()

    def by_name(self, name: str, kind: Optional[CategoryKind] = None) -> Optional[Category]:
        stmt = self._visible().where(func.lower(Category.name) == name.lower())
        if kind is not None:
            stmt = stmt.where(Category.kind == kind)
        return self._db.scalars(stmt).first()

    def create(self, *, name: str, kind: CategoryKind, parent_id: Optional[int] = None) -> Category:
        row = Category(user_id=self._user_id, name=name, kind=kind, parent_id=parent_id)
        self._db.add(row)
        self._db.flush()
        self._audit(action="create", entity=row)
        return row


class CategoryRuleRepo(Repo):
    """Procedural memory. Priority: user(10) < learned(20) < system(30). Lower wins."""

    model = CategoryRule

    def _active(self) -> Select:
        return select(CategoryRule).where(
            CategoryRule.revoked_at.is_(None),
            or_(CategoryRule.user_id == self._user_id, CategoryRule.source == RuleSource.system),
        )

    def all(self) -> Sequence[CategoryRule]:  # type: ignore[override]
        return self._db.scalars(
            self._active().order_by(CategoryRule.priority, CategoryRule.id)
        ).all()

    def learn(
        self, *, merchant: str, category_id: int, source: RuleSource = RuleSource.learned
    ) -> CategoryRule:
        """[D8] Only ever called after an explicit user confirmation."""
        priority = {"user": 10, "learned": 20, "system": 30}[source.value]
        existing = self._db.scalars(
            self._active().where(
                CategoryRule.user_id == self._user_id,
                CategoryRule.match_merchant == merchant,
            )
        ).first()
        if existing is not None:
            existing.category_id = category_id
            existing.source = source
            existing.priority = priority
            self._db.flush()
            return existing
        row = CategoryRule(
            user_id=self._user_id, source=source, match_merchant=merchant,
            category_id=category_id, priority=priority,
        )
        self._db.add(row)
        self._db.flush()
        self._audit(action="rule_learn", entity=row, reason="[D8] explicit user opt-in")
        return row

    def revoke(self, rule_id: int) -> None:
        row = self.require(rule_id)
        before = _jsonable(row)
        row.revoked_at = datetime.now(UTC)
        self._db.flush()
        self._audit(action="rule_revoke", entity=row, before=before)


@dataclass(slots=True)
class TxDraft:
    """A parsed, not-yet-persisted transaction. Produced by the parse tools."""

    direction: TxDirection
    amount: Decimal
    currency: str = "HKD"
    occurred_on: date | None = None
    merchant_raw: str | None = None
    merchant: str | None = None
    note: str | None = None
    category_id: int | None = None
    category_name: str | None = None
    account_id: int | None = None
    auto_confidence: Decimal | None = None
    provisional: bool = False
    source: TxSource = TxSource.nl
    needs_clarification: list[str] | None = None

    def as_kwargs(self) -> dict[str, Any]:
        return {
            "direction": self.direction, "amount": self.amount, "currency": self.currency,
            "occurred_on": self.occurred_on, "merchant_raw": self.merchant_raw,
            "merchant": self.merchant, "note": self.note, "category_id": self.category_id,
            "account_id": self.account_id, "auto_confidence": self.auto_confidence,
            "provisional": self.provisional, "source": self.source,
        }


def fingerprint(user_id: int, *, occurred_on: date, amount: Decimal,
                currency: str, merchant: str | None) -> str:
    """Import de-duplication key (FR-04). Stable across re-imports of the same file."""
    payload = "|".join([
        str(user_id), occurred_on.isoformat(), f"{amount:.2f}", currency, (merchant or "").lower(),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class TransactionRepo(Repo):
    model = Transaction

    def __init__(self, db: Session, user_id: int) -> None:
        super().__init__(db, user_id)
        self._accounts = AccountRepo(db, user_id)

    def list(
        self, *, since: date | None = None, until: date | None = None,
        category_id: int | None = None, account_id: int | None = None,
        direction: TxDirection | None = None, merchant: str | None = None,
        min_amount_hkd: Decimal | None = None, max_amount_hkd: Decimal | None = None,
        provisional_only: bool = False, uncategorised_only: bool = False,
        limit: int = 200, offset: int = 0,
    ) -> Sequence[Transaction]:
        stmt = self._base()
        if since:
            stmt = stmt.where(Transaction.occurred_on >= since)
        if until:
            stmt = stmt.where(Transaction.occurred_on <= until)
        if category_id:
            stmt = stmt.where(Transaction.category_id == category_id)
        if account_id:
            stmt = stmt.where(Transaction.account_id == account_id)
        if direction:
            stmt = stmt.where(Transaction.direction == direction)
        if merchant:
            stmt = stmt.where(Transaction.merchant.ilike(f"%{merchant}%"))
        if min_amount_hkd is not None:
            stmt = stmt.where(Transaction.amount_hkd >= min_amount_hkd)
        if max_amount_hkd is not None:
            stmt = stmt.where(Transaction.amount_hkd <= max_amount_hkd)
        if provisional_only:
            stmt = stmt.where(Transaction.provisional.is_(True))
        if uncategorised_only:
            stmt = stmt.where(Transaction.category_id.is_(None))
        return self._db.scalars(
            stmt.order_by(Transaction.occurred_on.desc(), Transaction.id.desc())
            .limit(limit).offset(offset)
        ).all()

    def create(
        self, draft: TxDraft, *, idem: str, actor: str = "user",
        import_batch_id: int | None = None, fx_rate: Decimal | None = None,
    ) -> Transaction:
        # Idempotency (§9.6): a replayed key returns the original row.
        existing = self._db.scalars(
            self._base().where(Transaction.idempotency_key == idem)
        ).first()
        if existing is not None:
            return existing

        account_id = draft.account_id or self._default_account_id()
        rate = fx_rate if fx_rate is not None else _rate_for(draft.currency, self._db)
        fields = draft.as_kwargs()
        fields["account_id"] = account_id
        row = Transaction(
            user_id=self._user_id, idempotency_key=idem,
            fx_rate=rate, import_batch_id=import_batch_id,
            dedup_fingerprint=fingerprint(
                self._user_id, occurred_on=draft.occurred_on or clock.today(),
                amount=draft.amount, currency=draft.currency, merchant=draft.merchant,
            ),
            **fields,
        )
        self._db.add(row)
        self._db.flush()  # populates the GENERATED amount_hkd column (A5)
        self._audit(action="create", entity=row, actor=actor, idem=idem)
        return row

    def update(self, tx_id: int, patch: dict[str, Any], *, actor: str = "user") -> Transaction:
        row = self.require(tx_id)
        before = _jsonable(row)
        for key, value in patch.items():
            if key in {"id", "user_id", "amount_hkd"}:
                continue  # amount_hkd is generated; user_id is the scope
            setattr(row, key, value)
        self._db.flush()
        self._audit(action="update", entity=row, actor=actor, before=before)
        return row

    def delete(self, tx_id: int, *, actor: str = "user", reason: str | None = None) -> int:
        row = self.require(tx_id)
        before = _jsonable(row)
        entity_id = row.id
        self._audit(action="delete", entity=row, actor=actor, before=before, reason=reason)
        self._db.delete(row)
        self._db.flush()
        return entity_id

    def sum_hkd(
        self, *, direction: TxDirection, since: date, until: date,
        category_id: int | None = None, exclude_provisional: bool = True,
    ) -> Decimal:
        stmt = (
            select(func.coalesce(func.sum(Transaction.amount_hkd), 0))
            .where(
                Transaction.user_id == self._user_id,
                Transaction.direction == direction,
                Transaction.occurred_on >= since,
                Transaction.occurred_on <= until,
            )
        )
        if category_id is not None:
            stmt = stmt.where(Transaction.category_id == category_id)
        if exclude_provisional:
            stmt = stmt.where(Transaction.provisional.is_(False))
        return Decimal(str(self._db.execute(stmt).scalar_one()))

    def group_hkd(
        self, *, direction: TxDirection, since: date, until: date,
        exclude_provisional: bool = True,
    ) -> Sequence[tuple[int | None, str | None, Decimal, int]]:
        """Totals grouped by category. All figures in HKD (FR-43)."""
        signed = Transaction.amount_hkd
        stmt = (
            select(
                Transaction.category_id, Category.name,
                func.coalesce(func.sum(signed), 0), func.count(Transaction.id),
            )
            .outerjoin(Category, Category.id == Transaction.category_id)
            .where(
                Transaction.user_id == self._user_id,
                Transaction.direction == direction,
                Transaction.occurred_on >= since,
                Transaction.occurred_on <= until,
            )
            .group_by(Transaction.category_id, Category.name)
            .order_by(func.sum(signed).desc())
        )
        if exclude_provisional:
            stmt = stmt.where(Transaction.provisional.is_(False))
        return [
            (cid, name, Decimal(str(total)), int(count))
            for cid, name, total, count in self._db.execute(stmt).all()
        ]

    def daily_discretionary(self, since: date, until: date) -> dict[date, Decimal]:
        """Per-day discretionary (non-committed, non-provisional) spend in HKD."""
        committed_categories = select(RecurringRule.category_id).where(
            RecurringRule.user_id == self._user_id,
            RecurringRule.is_committed.is_(True),
            RecurringRule.active.is_(True),
        )
        rows = self._db.execute(
            select(Transaction.occurred_on, func.sum(Transaction.amount_hkd)).where(
                Transaction.user_id == self._user_id,
                Transaction.direction == TxDirection.expense,
                Transaction.occurred_on >= since,
                Transaction.occurred_on <= until,
                Transaction.provisional.is_(False),
                or_(
                    Transaction.category_id.is_(None),
                    Transaction.category_id.not_in(committed_categories),
                ),
            ).group_by(Transaction.occurred_on)
        ).all()
        return {day: Decimal(str(total)) for day, total in rows}

    def _default_account_id(self) -> int:
        account = self._db.scalars(
            select(Account).where(Account.user_id == self._user_id).order_by(Account.id).limit(1)
        ).first()
        if account is None:
            raise ValueError("no account exists; create one before recording transactions")
        return account.id


class BudgetRepo(Repo):
    model = Budget

    def for_month(self, month: date) -> Optional[Budget]:
        return self._db.scalars(
            self._base().where(Budget.period_month == month)
        ).first()

    def set_amount(self, month: date, amount_hkd: Decimal) -> Budget:
        row = self.for_month(month)
        if row is None:
            row = Budget(user_id=self._user_id, period_month=month, amount_hkd=amount_hkd)
            self._db.add(row)
            self._db.flush()
            self._audit(action="create", entity=row)
        else:
            before = _jsonable(row)
            row.amount_hkd = amount_hkd
            self._db.flush()
            self._audit(action="update", entity=row, before=before)
        return row

    def caps(self, budget_id: int) -> Sequence[BudgetCategoryCap]:
        return self._db.scalars(
            select(BudgetCategoryCap).where(
                BudgetCategoryCap.user_id == self._user_id,
                BudgetCategoryCap.budget_id == budget_id,
            )
        ).all()


class GoalRepo(Repo):
    model = Goal

    def create(self, **kwargs: Any) -> Goal:
        actor = kwargs.pop("actor", "user")
        row = Goal(user_id=self._user_id, **kwargs)
        self._db.add(row)
        self._db.flush()
        self._audit(action="create", entity=row, actor=actor)
        return row

    def active(self) -> Sequence[Goal]:
        return self._db.scalars(self._base().where(Goal.status == GoalStatus.active)).all()

    def contribute(self, goal_id: int, amount_hkd: Decimal, on: date) -> GoalContribution:
        goal = self.require(goal_id)
        row = GoalContribution(
            goal_id=goal.id, user_id=self._user_id, amount_hkd=amount_hkd, contributed_on=on,
        )
        goal.saved_amount_hkd = (Decimal(str(goal.saved_amount_hkd)) + amount_hkd).quantize(
            Decimal("0.01")
        )
        if goal.saved_amount_hkd >= goal.target_amount_hkd:
            goal.status = GoalStatus.achieved
        self._db.add(row)
        self._db.flush()
        self._audit(action="create", entity=row)
        return row


class RecurringRuleRepo(Repo):
    model = RecurringRule

    def create(self, **kwargs: Any) -> RecurringRule:
        actor = kwargs.pop("actor", "user")
        row = RecurringRule(user_id=self._user_id, **kwargs)
        self._db.add(row)
        self._db.flush()
        self._audit(action="create", entity=row, actor=actor)
        return row

    def active(self, as_of: date) -> Sequence[RecurringRule]:
        return self._db.scalars(
            self._base().where(
                RecurringRule.active.is_(True),
                or_(RecurringRule.valid_from.is_(None), RecurringRule.valid_from <= as_of),
                or_(RecurringRule.valid_to.is_(None), RecurringRule.valid_to >= as_of),
            )
        ).all()

class NotificationRepo(Repo):
    model = Notification

    def push(
        self, *, kind: str, title: str, body: str, link: str | None = None,
        payload: dict[str, Any] | None = None, alert_event_id: int | None = None,
    ) -> Notification:
        """Write an in-application notification. This never sends anything (I5)."""
        row = Notification(
            user_id=self._user_id, kind=kind, title=title, body=body,
            link=link, payload=payload or {}, alert_event_id=alert_event_id,
        )
        self._db.add(row)
        self._db.flush()
        return row

    def unread_count(self) -> int:
        return int(
            self._db.execute(
                select(func.count(Notification.id)).where(
                    Notification.user_id == self._user_id, Notification.read_at.is_(None)
                )
            ).scalar_one()
        )

    def list(self, *, unread_only: bool = False, limit: int = 50) -> Sequence[Notification]:
        stmt = self._base()
        if unread_only:
            stmt = stmt.where(Notification.read_at.is_(None))
        return self._db.scalars(
            stmt.order_by(Notification.created_at.desc()).limit(limit)
        ).all()

    def mark_read(self, notification_id: int | None = None) -> int:
        stmt = (
            update(Notification)
            .where(Notification.user_id == self._user_id, Notification.read_at.is_(None))
            .values(read_at=datetime.now(UTC))
        )
        if notification_id is not None:
            stmt = stmt.where(Notification.id == notification_id)
        return int(self._db.execute(stmt).rowcount or 0)


class ReportRepo(Repo):
    model = Report

    def save(
        self, *, kind: ReportKind, period_start: date, period_end: date,
        markdown: str, figures: dict[str, Any], prompt_version: str | None = None,
        model: str | None = None, actor: str = "scheduler",
    ) -> Report:
        existing = self._db.scalars(
            self._base().where(
                Report.kind == kind, Report.period_start == period_start
            )
        ).first()
        if existing is not None:
            existing.markdown = markdown
            existing.figures = figures
            existing.generated_at = datetime.now(UTC)
            self._db.flush()
            return existing
        row = Report(
            user_id=self._user_id, kind=kind, period_start=period_start, period_end=period_end,
            markdown=markdown, figures=figures, prompt_version=prompt_version, model=model,
        )
        self._db.add(row)
        self._db.flush()
        self._audit(action="create", entity=row, actor=actor, reversible=False)
        return row

    def list(self, *, limit: int = 50) -> Sequence[Report]:
        return self._db.scalars(
            self._base().order_by(Report.generated_at.desc()).limit(limit)
        ).all()


class AlertRuleRepo(Repo):
    model = AlertRule

    def ensure_defaults(self) -> Sequence[AlertRule]:
        """[D5] the three event alerts exist for every user, all disabled."""
        existing = {rule.type for rule in self.all()}
        for alert_type in AlertType:
            if alert_type not in existing:
                self._db.add(
                    AlertRule(
                        user_id=self._user_id, type=alert_type, enabled=False,
                        threshold_percent=80 if alert_type is AlertType.budget_threshold else None,
                        horizon_days=7, cooldown_hours=24,
                    )
                )
        self._db.flush()
        return self.all()

    def set_enabled(self, alert_type: AlertType, enabled: bool) -> AlertRule:
        row = self._db.scalars(
            self._base().where(AlertRule.type == alert_type)
        ).first()
        if row is None:
            row = AlertRule(user_id=self._user_id, type=alert_type, enabled=enabled)
            self._db.add(row)
        else:
            row.enabled = enabled
        self._db.flush()
        self._audit(action="alert_change", entity=row)
        return row


class MemoryProfileRepo(Repo):
    """Versioned facts (PRD §9.4). A contradiction closes the old row."""

    model = MemoryProfile

    def current(self) -> dict[str, Any]:
        rows = self._db.scalars(
            self._base().where(MemoryProfile.valid_to.is_(None))
        ).all()
        return {row.key: row.value for row in rows}

    def current_rows(self) -> Sequence[MemoryProfile]:
        return self._db.scalars(
            self._base().where(MemoryProfile.valid_to.is_(None)).order_by(MemoryProfile.key)
        ).all()

    def write(
        self, *, key: str, value: Any, source: str = "stated",
        confidence: Decimal | None = None, session_id: int | None = None,
    ) -> MemoryProfile:
        """Never overwrites: closes the in-force row and opens a new one."""
        previous = self._db.scalars(
            self._base().where(MemoryProfile.key == key, MemoryProfile.valid_to.is_(None))
        ).first()
        row = MemoryProfile(
            user_id=self._user_id, key=key, value=value, source=source,
            confidence=confidence, session_id=session_id,
        )
        self._db.add(row)
        self._db.flush()
        if previous is not None:
            previous.valid_to = datetime.now(UTC)
            previous.superseded_by = row.id
        self._db.flush()
        self._audit(action="memory_write", entity=row, actor="agent", reversible=False)
        return row

    def revoke(self, key: str) -> bool:
        row = self._db.scalars(
            self._base().where(MemoryProfile.key == key, MemoryProfile.valid_to.is_(None))
        ).first()
        if row is None:
            return False
        before = _jsonable(row)
        row.valid_to = datetime.now(UTC)
        self._db.flush()
        self._audit(action="memory_revoke", entity=row, before=before)
        return True


class ChatSessionRepo(Repo):
    model = ChatSession

    def start(self, title: str | None = None) -> ChatSession:
        row = ChatSession(user_id=self._user_id, title=title)
        self._db.add(row)
        self._db.flush()
        return row

    def latest(self) -> Optional[ChatSession]:
        return self._db.scalars(
            self._base().order_by(ChatSession.started_at.desc()).limit(1)
        ).first()

    def list(self, limit: int = 30) -> Sequence[ChatSession]:
        return self._db.scalars(
            self._base().order_by(ChatSession.started_at.desc()).limit(limit)
        ).all()


class MessageRepo(Repo):
    model = Message

    def add(self, **kwargs: Any) -> Message:
        row = Message(user_id=self._user_id, **kwargs)
        self._db.add(row)
        self._db.flush()
        return row

    def for_session(self, session_id: int, limit: int = 40) -> Sequence[Message]:
        return self._db.scalars(
            self._base()
            .where(Message.session_id == session_id)
            .order_by(Message.id.desc())
            .limit(limit)
        ).all()[::-1]


class AuditRepo(Repo):
    model = AuditLog

    def list(self, limit: int = 50) -> Sequence[AuditLog]:
        return self._db.scalars(
            self._base().order_by(AuditLog.created_at.desc()).limit(limit)
        ).all()

    def undoable(self) -> Sequence[AuditLog]:
        now = datetime.now(UTC)
        return self._db.scalars(
            self._base().where(
                AuditLog.undone_by_audit_id.is_(None),
                AuditLog.reversible_until.is_not(None),
                AuditLog.reversible_until > now,
                AuditLog.actor == "user",
            ).order_by(AuditLog.created_at.desc())
        ).all()


def split_chunks(body: str, size: int = 900) -> list[str]:
    """Split a help-document body into retrieval chunks on paragraph boundaries.

    Paragraphs are kept intact; a paragraph longer than `size` is broken on
    sentence boundaries and, as a last resort, hard-wrapped. The result is
    deterministic, so seeding the same document twice yields identical ordinals.
    """
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", body.strip()) if part.strip()]
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        if len(paragraph) > size:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_split_long(paragraph, size))
            continue
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) <= size:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = paragraph
    if current:
        chunks.append(current)
    return chunks


def _split_long(paragraph: str, size: int) -> list[str]:
    sentences = re.split(r"(?<=[.!?])\s+", paragraph)
    out: list[str] = []
    current = ""
    for sentence in sentences:
        while len(sentence) > size:
            if current:
                out.append(current)
                current = ""
            out.append(sentence[:size])
            sentence = sentence[size:]
        candidate = f"{current} {sentence}" if current else sentence
        if len(candidate) <= size:
            current = candidate
        else:
            out.append(current)
            current = sentence
    if current:
        out.append(current)
    return out


def _help_hit(doc: HelpDocument, text: str, score: float) -> dict[str, Any]:
    return {
        "slug": doc.slug, "title": doc.title, "version": doc.version,
        "excerpt": text.strip()[:900], "score": round(score, 4),
    }


def _excerpt_around(body: str, needle: str, width: int = 400) -> str:
    at = body.lower().find(needle.lower())
    if at < 0:
        return body[:width]
    start = max(0, at - width // 2)
    return body[start:start + width]


class HelpRepo:
    """The system help knowledge base (FR-36).

    Read-only for every application path; rows are written only by the seed
    script. Help documents are system content rather than user data, so no
    user binding applies -- but the repo is still reachable only through
    `Scoped`, which keeps the "one handle on the database" rule intact.

    Retrieval is PostgreSQL full-text search over pre-chunked bodies
    (`websearch_to_tsquery`, so a natural-language question works verbatim),
    with a substring fallback for short or stopword-only queries. Deterministic
    and model-free; embedding retrieval is deferred (PRD §16, A11).
    """

    model = HelpDocument

    def __init__(self, db: Session) -> None:
        self._db = db

    def by_slug(self, slug: str) -> Optional[HelpDocument]:
        return self._db.scalars(
            select(HelpDocument).where(HelpDocument.slug == slug)).first()

    def upsert(self, *, slug: str, title: str, body: str, version: str = "1") -> HelpDocument:
        """Seeding path: idempotent. A document whose content is unchanged is left alone."""
        doc = self.by_slug(slug)
        if doc is not None and (doc.title, doc.body, doc.version) == (title, body, version):
            return doc
        if doc is None:
            doc = HelpDocument(slug=slug, title=title, body=body, version=version)
            self._db.add(doc)
            self._db.flush()
        else:
            doc.title, doc.body, doc.version = title, body, version
            self._db.flush()
            self._db.execute(
                delete(HelpDocumentChunk).where(HelpDocumentChunk.help_document_id == doc.id)
            )
        for ordinal, text in enumerate(split_chunks(body)):
            self._db.add(HelpDocumentChunk(help_document_id=doc.id, ordinal=ordinal, text=text))
        self._db.flush()
        return doc

    @staticmethod
    def _words(query: str) -> list[str]:
        return re.findall(r"[A-Za-z0-9]+", query.lower())[:24]

    def search(self, query: str, limit: int = 3) -> list[dict[str, Any]]:
        """Ranked excerpts, at most one per document, each carrying its citation data.

        The tsquery ORs its terms on purpose: AND semantics silently drop the
        document that lacks one word of the question ("photo" for "image"), so
        retrieval recalls broadly and `ts_rank` plus a title boost does the
        ordering. A per-word substring search is the last resort.
        """
        words = list(dict.fromkeys(self._words(query)))
        if not words:
            return []
        ts_query = func.to_tsquery("english", " | ".join(f"'{w}'" for w in words))
        vector = func.to_tsvector("english", HelpDocumentChunk.text)
        rank = func.ts_rank(vector, ts_query) + func.ts_rank(
            func.to_tsvector("english", HelpDocument.title), ts_query)
        rows = self._db.execute(
            select(HelpDocument, HelpDocumentChunk.text, rank.label("rank"))
            .join(HelpDocumentChunk,
                  HelpDocumentChunk.help_document_id == HelpDocument.id)
            .where(vector.op("@@")(ts_query))
            .order_by(rank.desc())
            .limit(limit * 3)
        ).all()
        results: list[dict[str, Any]] = []
        seen: set[int] = set()
        for doc, text, score in rows:
            if doc.id in seen:
                continue
            seen.add(doc.id)
            results.append(_help_hit(doc, text, float(score or 0.0)))
            if len(results) >= limit:
                break
        if not results:
            conditions = [
                or_(HelpDocument.title.ilike(f"%{word}%"),
                    HelpDocument.body.ilike(f"%{word}%"))
                for word in words
            ]
            docs = self._db.scalars(
                select(HelpDocument).where(or_(*conditions)).limit(limit)
            ).all()
            for doc in docs:
                needle = next(
                    (word for word in words if word in doc.body.lower()
                     or word in doc.title.lower()), words[0])
                results.append(_help_hit(doc, _excerpt_around(doc.body, needle), 0.0))
        return results


class Scoped:
    """The only handle application code gets on the database.

    Constructed once per request from the authenticated user. Every repository
    it hands out is already bound to that user, so no caller can forget a filter.
    """

    def __init__(self, db: Session, user_id: int) -> None:
        self._db = db
        self._user_id = user_id

    @property
    def db(self) -> Session:
        return self._db

    @property
    def user_id(self) -> int:
        return self._user_id

    @property
    def user(self) -> User:
        return self._db.get(User, self._user_id)

    @property
    def accounts(self) -> AccountRepo:
        return AccountRepo(self._db, self._user_id)

    @property
    def income_sources(self) -> IncomeSourceRepo:
        return IncomeSourceRepo(self._db, self._user_id)

    @property
    def categories(self) -> CategoryRepo:
        return CategoryRepo(self._db, self._user_id)

    @property
    def category_rules(self) -> CategoryRuleRepo:
        return CategoryRuleRepo(self._db, self._user_id)

    @property
    def transactions(self) -> TransactionRepo:
        return TransactionRepo(self._db, self._user_id)

    @property
    def budgets(self) -> BudgetRepo:
        return BudgetRepo(self._db, self._user_id)

    @property
    def goals(self) -> GoalRepo:
        return GoalRepo(self._db, self._user_id)

    @property
    def recurring(self) -> RecurringRuleRepo:
        return RecurringRuleRepo(self._db, self._user_id)

    @property
    def notifications(self) -> NotificationRepo:
        return NotificationRepo(self._db, self._user_id)

    @property
    def reports(self) -> ReportRepo:
        return ReportRepo(self._db, self._user_id)

    @property
    def alert_rules(self) -> AlertRuleRepo:
        return AlertRuleRepo(self._db, self._user_id)

    @property
    def memory(self) -> MemoryProfileRepo:
        return MemoryProfileRepo(self._db, self._user_id)

    @property
    def chat_sessions(self) -> ChatSessionRepo:
        return ChatSessionRepo(self._db, self._user_id)

    @property
    def messages(self) -> MessageRepo:
        return MessageRepo(self._db, self._user_id)

    @property
    def audit(self) -> AuditRepo:
        return AuditRepo(self._db, self._user_id)

    @property
    def help(self) -> HelpRepo:
        # System knowledge base: not user-owned, read-only for application code.
        return HelpRepo(self._db)

    def commit(self) -> None:
        self._db.commit()

    def rollback(self) -> None:
        self._db.rollback()


class UserDirectory:
    """The single unscoped accessor, used only by the auth layer.

    It can read and create `app_user` rows and nothing else. It exists because
    login must look a user up by username before an identity is established.
    """

    def __init__(self, db: Session) -> None:
        self._db = db

    def by_username(self, username: str) -> Optional[User]:
        return self._db.scalars(
            select(User).where(func.lower(User.username) == username.lower())
        ).first()

    def by_id(self, user_id: int) -> Optional[User]:
        return self._db.get(User, user_id)

    def create(self, *, username: str, password_hash: str, display_name: str | None = None) -> User:
        row = User(username=username, password_hash=password_hash, display_name=display_name)
        self._db.add(row)
        self._db.flush()
        return row

    def username_taken(self, username: str) -> bool:
        return self.by_username(username) is not None
