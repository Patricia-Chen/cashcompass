"""Tool registration side effects.

Importing this package imports every tool module, which registers its tools.
The registry itself is the permission allowlist (L3-02): a name that was never
registered here cannot be called, and every executor receives a ToolContext that
is already bound to one user (I4).
"""
from __future__ import annotations

from app.agent.tools import ledger as _ledger  # noqa: F401  (registration)
from app.agent.tools import help as _help  # noqa: F401  (registration)
from app.agent.tools import ingest as _ingest  # noqa: F401  (registration)
from app.agent.tools import planning as _planning  # noqa: F401  (registration)
from app.agent.tools import reports as _reports  # noqa: F401  (registration)
from app.agent.tools import skills as _skills  # noqa: F401  (registration)
from app.agent.tools.registry import execute, get, names, openai_tools, specs

__all__ = ["execute", "get", "names", "openai_tools", "specs"]
