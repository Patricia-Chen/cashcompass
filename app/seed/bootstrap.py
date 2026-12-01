"""Per-account bootstrap: the rows a brand-new user needs before any screen works.

Registration creates the user; this creates the default account, the three alert
rules (all disabled, [D5]) and the initial profile facts. Keeping it in one place
means the seed script and the registration route cannot drift apart, which is how
a demo account ends up with screens the reviewer cannot use.
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session

from app.data.models import AlertType
from app.data.repositories import AccountRepo, AlertRuleRepo, MemoryProfileRepo
from app.seed.taxonomy import ensure_taxonomy

log = logging.getLogger(__name__)

DEFAULT_ACCOUNT = "Everyday"


def bootstrap_user(
    db: Session,
    user_id: int,
    *,
    account_name: str = DEFAULT_ACCOUNT,
    facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ensure_taxonomy(db)

    accounts = AccountRepo(db, user_id)
    if not accounts.all():
        accounts.create(name=account_name, type="debit", currency="HKD", actor="system")

    AlertRuleRepo(db, user_id).ensure_defaults()

    memory = MemoryProfileRepo(db, user_id)
    for key, value in (facts or {}).items():
        existing = memory.current().get(key)
        if existing is None:
            memory.write(key=key, value=value, source="system")

    db.commit()
    return {
        "user_id": user_id,
        "accounts": len(accounts.all()),
        "alert_rules": len([r for r in AlertRuleRepo(db, user_id).all()]),
        "alert_types": [alert.value for alert in AlertType],
    }