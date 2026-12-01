"""Database seed: taxonomy, exchange rates and the three demonstration accounts.

FR-40 requires the three persona logins to exist in every deployed environment, so
this script is idempotent and safe to run from a container entrypoint: it creates
what is missing and leaves what is already there alone.

    python scripts/seed.py                 # create/refresh everything
    python scripts/seed.py --reset         # drop and rebuild, then regenerate
    python scripts/seed.py --personas persona_b
    python scripts/seed.py --no-personas   # taxonomy, rates and empty accounts only

Regenerating a persona wipes that account's ledger first, so the evaluation dataset
in eval/datasets always matches what is in the database.
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime, UTC
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import delete, select  # noqa: E402

from app.auth.passwords import hash_password  # noqa: E402
from app.data.models import (  # noqa: E402
    Account, AlertEvent, AuditLog, Base, Budget, BudgetCategoryCap, Category, CategoryRule,
    Goal, GoalContribution, IncomeSource, MemoryProfile, Message, Notification, RecurringRule,
    Report, Session as ChatSession, Transaction, User,
)
from app.data.repositories import Scoped, UserDirectory  # noqa: E402
from app.data.session import engine, session_scope  # noqa: E402
from app.observability.logging import configure_logging  # noqa: E402
from app.seed.bootstrap import bootstrap_user  # noqa: E402
from app.seed.help import ensure_help_documents  # noqa: E402
from app.seed.taxonomy import ensure_taxonomy  # noqa: E402
from scripts.persona.catalogue import PERSONAS  # noqa: E402
from scripts.persona.generator import generate, seed_exchange_rates  # noqa: E402

log = logging.getLogger("seed")

DEMO_PASSWORD = "demo1234"


def reset_schema() -> None:
    """Drop everything and rebuild. Development and CI only."""
    log.warning("dropping all tables")
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)


def ensure_demo_users(db) -> list[User]:
    directory = UserDirectory(db)
    users: list[User] = []
    for key, persona in PERSONAS.items():
        user = directory.by_username(key)
        if user is None:
            user = directory.create(
                username=key, password_hash=hash_password(DEMO_PASSWORD),
                display_name=persona["display_name"],
            )
            db.commit()
            log.info("created demo login %s", key)
        users.append(user)
    return users


def clear_ledger(db, user_id: int) -> int:
    """Wipe one account's generated data so a regeneration is not additive."""
    tables = [
        Message, ChatSession, Notification, AlertEvent, Report, GoalContribution, Goal,
        BudgetCategoryCap, Budget, AuditLog, MemoryProfile, Transaction,
        RecurringRule, IncomeSource, Account, Category,
    ]
    removed = 0
    for model in tables:
        if not hasattr(model, "user_id"):
            continue
        result = db.execute(delete(model).where(model.user_id == user_id))
        removed += int(result.rowcount or 0)
    db.commit()
    return removed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reset", action="store_true", help="drop and rebuild the schema first")
    parser.add_argument("--personas", default="", help="comma-separated subset, e.g. persona_b")
    parser.add_argument("--no-personas", action="store_true", help="taxonomy and rates only")
    parser.add_argument("--months", type=int, default=12)
    args = parser.parse_args()

    configure_logging("INFO")
    started = time.monotonic()

    if args.reset:
        reset_schema()
    else:
        Base.metadata.create_all(engine)

    with session_scope() as db:
        taxonomy = ensure_taxonomy(db)
        log.info("taxonomy: %s", taxonomy)
        help_count = ensure_help_documents(db)
        log.info("help documents: %d file(s)", help_count)
        rates = seed_exchange_rates(db)
        log.info("exchange rates: %d new row(s)", rates)

        if args.no_personas:
            print(f"seed complete in {time.monotonic() - started:.1f}s (no personas)")
            return 0

        wanted = [key.strip() for key in args.personas.split(",") if key.strip()] or list(PERSONAS)
        unknown = [key for key in wanted if key not in PERSONAS]
        if unknown:
            print(f"unknown persona(s): {', '.join(unknown)}; have {', '.join(PERSONAS)}")
            return 2

        users = {user.username: user for user in ensure_demo_users(db)}

    summaries = []
    for key in wanted:
        with session_scope() as db:
            user = db.get(User, users[key].id)
            cleared = clear_ledger(db, user.id)
            # Name the bootstrap account after the persona's own first account.
            # bootstrap_user creates a default "Everyday" so a fresh signup is never
            # account-less; with a persona that default would otherwise survive as a
            # stray empty account (persona_c declares "Payroll account" first).
            bootstrap_user(db, user.id,
                           account_name=PERSONAS[key]["accounts"][0][0])
            scoped = Scoped(db, user.id)
            log.info("generating %s (cleared %d row(s))", key, cleared)
            summary = generate(scoped, key, months=args.months)
            summaries.append(summary)

    elapsed = time.monotonic() - started
    print()
    print("seed complete in %.1fs" % elapsed)
    for summary in summaries:
        print("  {persona:<12} {transactions:>5} transactions  window {window[0]}..{window[1]}".format(**summary))
        print("  {0:<12} dataset -> {1}".format("", summary["dataset"]))
    print()
    print("demo logins: " + ", ".join(f"{key} / {DEMO_PASSWORD}" for key in PERSONAS))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
