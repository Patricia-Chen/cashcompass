"""The single definition of "now" for the whole application.

Every engine, tool, view model and route that needs the current date resolves it
here. Previously the engines used ``datetime.now(UTC).date()`` while the tools,
view models and routes used ``datetime.now().date()`` or ``date.today()``. For a
user in UTC+8 those two disagree during the first eight hours of each local day,
with concrete consequences: the ledger snapshot was built for "yesterday" while new
rows were stamped "today", so a purchase made this morning fell outside the
snapshot window, and the projection reported a first shortfall date that had
already passed.

Timestamps that record *when something happened* for audit purposes (row
created_at, an undo window, a data export) stay in UTC and are not routed through
here; this module is about the product's current date.
"""
from __future__ import annotations

from datetime import date, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

from app.config import get_settings


@lru_cache
def app_tz() -> ZoneInfo:
    """The configured application timezone, resolved once."""
    return ZoneInfo(get_settings().app_timezone)


def now() -> datetime:
    """Timezone-aware current time in the application timezone."""
    return datetime.now(app_tz())


def today() -> date:
    """The product's current date. Prefer this over date.today() and now(UTC).date()."""
    return datetime.now(app_tz()).date()
