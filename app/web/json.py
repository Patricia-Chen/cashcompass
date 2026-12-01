"""JSON responses that can encode the types this application actually produces.

Starlette renders a JSONResponse with ``json.dumps`` and no ``default`` hook, so
the first ``datetime`` or ``Decimal`` anywhere in a payload turns a successful
write into a 500 -- which is exactly what ``POST /chat/confirm`` did, *after* the
transaction had already been committed. Every mutating route returns audit rows
(``created_at``, ``reversible_until``) or engine output, so this is the response
class they all use.

Money is emitted as a string, matching the rule that money crosses a serialisation
boundary as a string and is never re-parsed by the model (I1, NFR-01).
"""
from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from starlette.responses import JSONResponse


def _default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


class JsonResponse(JSONResponse):
    """A JSONResponse with a ``default`` hook for Decimal, date and datetime."""

    def render(self, content: Any) -> bytes:
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=False,
            default=_default,
            indent=None,
            separators=(",", ":"),
        ).encode("utf-8")