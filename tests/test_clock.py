"""One clock for the whole product (app/clock.py).

Regression guard. The engines resolved the current date with
``datetime.now(UTC).date()`` while the tools, view models and routes used
``date.today()``/``datetime.now().date()``. For a user in UTC+8 those disagree
during the first eight hours of every local day, with two visible consequences:
the ledger snapshot was built for "yesterday" while rows written this morning were
stamped "today", so the snapshot missed them, and the projection reported a first
shortfall date that had already passed.
"""
from __future__ import annotations

import re
from pathlib import Path

from app import clock
from app.config import get_settings

APP_DIR = Path(__file__).resolve().parent.parent / "app"
RESOLVES_ITS_OWN_TODAY = re.compile(r"date\.today\(\)|now\(\)\.date\(\)|now\(UTC\)\.date\(\)")


def test_today_agrees_with_the_configured_zone() -> None:
    assert clock.today() == clock.now().date()
    assert str(clock.app_tz()) == get_settings().app_timezone


def test_no_module_resolves_the_current_date_on_its_own() -> None:
    """Every current-date read goes through app.clock, or the disagreement above
    comes back the first time someone adds an engine. clock.py is the definition
    and is the only file allowed to ask the standard library."""
    offenders: list[str] = []
    for path in sorted(APP_DIR.rglob("*.py")):
        if path.name == "clock.py":
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if RESOLVES_ITS_OWN_TODAY.search(line):
                offenders.append(f"{path.relative_to(APP_DIR.parent)}:{lineno}")
    assert not offenders, f"resolve the current date through app.clock: {offenders}"
