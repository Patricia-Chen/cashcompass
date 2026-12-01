"""Create all tables from the ORM metadata.

The v1 schema path (PRD §16): `create_all` at bootstrap, invoked by
scripts/seed.py, which the container entrypoint runs before the server binds --
so `docker compose up` on a fresh host volume is self-initialising
(NFR-20). Alembic is deferred; migrations/ is the scaffold it returns to when
the schema must evolve against live data.
"""
from __future__ import annotations

from sqlalchemy import inspect, text

from app.data.models import Base
from app.data.session import engine


def main() -> None:
    Base.metadata.create_all(engine)
    insp = inspect(engine)
    names = sorted(insp.get_table_names())
    print(f"tables present: {len(names)}")
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name, is_generated, generation_expression "
                "FROM information_schema.columns "
                "WHERE table_name = 'transaction' "
                "AND column_name IN ('amount','fx_rate','amount_hkd') "
                "ORDER BY column_name"
            )
        ).fetchall()
        for name, generated, expr in rows:
            print(f"  transaction.{name:<12} generated={generated} expr={expr}")
        idx = conn.execute(
            text(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE tablename = 'transaction' ORDER BY indexname"
            )
        ).fetchall()
        print(f"  indexes on transaction: {len(idx)}")
        for name, _ in idx:
            print(f"    - {name}")
    print("schema ok")


if __name__ == "__main__":
    main()
