"""Undo within 24 hours (NFR-16, decision A9).

There is no soft-delete column anywhere in the schema. Reversibility is a property
of the audit log instead: `before_image` holds the prior state, so the inverse of a
write can be replayed. One mechanism therefore covers create, update and delete,
and the undo is itself audited, which keeps the log a complete history rather than
a history with holes in it.

Guards, in order:
  * the entry belongs to the requesting user (the caller passes a scoped session);
  * it is inside `reversible_until`;
  * it has not already been undone (`undone_by_audit_id IS NULL`);
  * only `actor = 'user'` writes are reversible, so an agent or system action
    cannot be silently reverted by this path.

Generated columns are never written back: `transaction.amount_hkd` is
`GENERATED ALWAYS AS (round(amount * fx_rate, 2)) STORED`, so restoring it would
either fail or, worse, break invariant I3.
"""
from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data.models import AuditLog, Base

log = logging.getLogger(__name__)

GENERATED_COLUMNS = frozenset({"amount_hkd"})
NEVER_RESTORED = frozenset({"id", "user_id", "created_at", "updated_at"}) | GENERATED_COLUMNS

MODEL_BY_TABLE: dict[str, Any] = {
    mapper.class_.__tablename__: mapper.class_
    for mapper in Base.registry.mappers
    if hasattr(mapper.class_, "__tablename__")
}

ENUM_COLUMNS: dict[str, dict[str, Any]] = {}


def _enum_types() -> dict[str, dict[str, Any]]:
    """Lazily build {tablename: {column: EnumClass}} so a stored `"expense"` string
    can be turned back into the enum the column expects."""
    if ENUM_COLUMNS:
        return ENUM_COLUMNS
    import enum as enum_module

    for table_name, model in MODEL_BY_TABLE.items():
        columns: dict[str, Any] = {}
        for column in model.__table__.columns:
            column_type = column.type
            enum_class = getattr(column_type, "enum_class", None)
            if enum_class is None and isinstance(column_type, type):
                continue
            if enum_class is not None and issubclass(enum_class, enum_module.Enum):
                columns[column.name] = enum_class
        if columns:
            ENUM_COLUMNS[table_name] = columns
    return ENUM_COLUMNS


def _coerce(table_name: str, column: str, value: Any) -> Any:
    if value is None:
        return None
    enum_class = _enum_types().get(table_name, {}).get(column)
    if enum_class is not None and not isinstance(value, enum_class):
        return enum_class(value)
    model_column = MODEL_BY_TABLE[table_name].__table__.columns[column]
    type_name = type(model_column.type).__name__
    if type_name in ("Date",) and isinstance(value, str):
        return date.fromisoformat(value[:10])
    if type_name.startswith("DateTime") and isinstance(value, str):
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    if type_name in ("Numeric",) and not isinstance(value, Decimal):
        return Decimal(str(value))
    return value


def reversible(db: Session, user_id: int, *, limit: int = 20) -> list[AuditLog]:
    now = datetime.now(UTC)
    return list(db.scalars(
        select(AuditLog).where(
            AuditLog.user_id == user_id,
            AuditLog.actor == "user",
            AuditLog.undone_by_audit_id.is_(None),
            AuditLog.reversible_until.is_not(None),
            AuditLog.reversible_until > now,
            AuditLog.action.in_(["create", "update", "delete"]),
        ).order_by(AuditLog.created_at.desc()).limit(limit)
    ).all())


def undo(db: Session, user_id: int, audit_id: int) -> dict[str, Any]:
    """Replay the inverse of one audited write. Returns a report; raises ValueError
    for anything the caller should show the user as a refusal rather than a 500."""
    entry = db.get(AuditLog, audit_id)
    if entry is None or entry.user_id != user_id:
        raise ValueError("There is no such operation in your history.")
    if entry.undone_by_audit_id is not None:
        raise ValueError("That operation has already been undone.")
    if entry.reversible_until is None:
        raise ValueError("That operation is not reversible.")
    if entry.reversible_until < datetime.now(UTC):
        raise ValueError("The 24-hour undo window for that operation has closed.")
    if entry.actor != "user":
        raise ValueError("Only operations you performed yourself can be undone here.")

    table_name = entry.entity_type
    model = MODEL_BY_TABLE.get(table_name)
    if model is None:
        raise ValueError(f"Undo is not supported for {table_name} yet.")

    action = entry.action
    report: dict[str, Any] = {
        "audit_id": entry.id, "action": action, "entity_type": table_name,
        "entity_id": entry.entity_id,
    }

    if action == "create":
        row = db.get(model, entry.entity_id)
        if row is None:
            raise ValueError("That record no longer exists, so there is nothing to undo.")
        db.delete(row)
        report["effect"] = "deleted the record that was created"

    elif action == "update":
        row = db.get(model, entry.entity_id)
        if row is None:
            raise ValueError("That record no longer exists, so it cannot be restored.")
        before = entry.before_image or {}
        restored: list[str] = []
        for column, value in before.items():
            if column in NEVER_RESTORED or column not in model.__table__.columns:
                continue
            setattr(row, column, _coerce(table_name, column, value))
            restored.append(column)
        report["effect"] = f"restored {len(restored)} field(s)"
        report["restored_fields"] = restored

    elif action == "delete":
        existing = db.get(model, entry.entity_id)
        if existing is not None:
            raise ValueError("A record with that id already exists, so it was not deleted.")
        before = entry.before_image or {}
        if not before:
            raise ValueError("The audit entry has no stored image, so it cannot be restored.")
        row = model()
        for column, value in before.items():
            if column in GENERATED_COLUMNS or column not in model.__table__.columns:
                continue
            setattr(row, column, _coerce(table_name, column, value))
        db.add(row)
        report["effect"] = "restored the deleted record"

    else:
        raise ValueError(f"Undo is not supported for action '{action}'.")

    db.flush()
    inverse = AuditLog(
        user_id=user_id, actor="user", action=f"undo_{action}",
        entity_type=table_name, entity_id=entry.entity_id,
        before_image=entry.after_image, after_image=entry.before_image,
        reason=f"undo of audit {entry.id}", reversible_until=None,
    )
    db.add(inverse)
    db.flush()
    entry.undone_by_audit_id = inverse.id
    db.flush()
    report["inverse_audit_id"] = inverse.id
    log.info("undo audit=%s action=%s entity=%s/%s", entry.id, action, table_name, entry.entity_id)
    return report