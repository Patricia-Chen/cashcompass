"""Template rendering: shared context, money filters, the navigation model.

`hkd()` is the only place a Decimal becomes text in a template, and it is the same
`format_hkd` the engines and the tools use. That is what makes invariant I2
("every displayed figure is traceable") hold on screen as well as in the agent's
answer: a template cannot round, convert or reformat a number on its own.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
import markdown as _markdown

from app.config import BASE_CURRENCY, get_settings
from app.engines.money import format_hkd

settings = get_settings()

NAV: list[tuple[str, str, str]] = [
    ("chat", "Chat", "/chat"),
    ("dashboard", "Dashboard", "/dashboard"),
    ("transactions", "Transactions", "/transactions"),
    ("import", "Import", "/import"),
    ("budgets", "Budgets", "/budgets"),
    ("goals", "Goals", "/goals"),
    ("forecast", "Forecast", "/forecast"),
    ("reports", "Reports", "/reports"),
    ("notifications", "Notifications", "/notifications"),
    ("settings", "Settings", "/settings"),
]


def hkd(value: Any, *, symbol: bool = True) -> str:
    """Decimal | str | float -> 'HKD 1,234.56'. None renders as an em dash, so a
    missing figure is visibly missing rather than silently zero."""
    if value is None:
        return "—"
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return str(value)
    return format_hkd(amount, symbol=symbol)


def num(value: Any, places: int = 2) -> str:
    if value is None:
        return "—"
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return str(value)
    return f"{amount:,.{places}f}"


def pct(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.1f}%"
    except (TypeError, ValueError):
        return str(value)


def short_date(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, datetime):
        return value.strftime("%d %b %Y %H:%M")
    if isinstance(value, date):
        return value.strftime("%d %b %Y")
    return str(value)


def enum_value(value: Any) -> str:
    return getattr(value, "value", value) if value is not None else ""


def markdown_to_html(value: Any) -> Markup:
    """Render stored Markdown (reports, skill bodies) to HTML for the reader.

    The source is application-generated, and any user-derived text inside a report
    (a merchant or note) is escaped when the report is built, so passing the result
    through `Markup` here is not an injection point.
    """
    return Markup(_markdown.markdown(str(value or ""), extensions=["tables", "sane_lists"]))


# Inline SVG, so there is no icon font, no sprite sheet and no extra request.
_ICONS: dict[str, str] = {
    "chat": '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 01-2 2H7l-4 4V5a2 2 0 012-2h14a2 2 0 012 2z"/></svg>',
    "dashboard": '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/></svg>',
    "transactions": '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M3 12h18M3 18h11"/></svg>',
    "import": '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12M7 10l5 5 5-5M4 21h16"/></svg>',
    "budgets": '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v18M7 8h7a3 3 0 010 6H7"/></svg>',
    "goals": '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="4.5"/><circle cx="12" cy="12" r="1"/></svg>',
    "forecast": '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M3 17l5-6 4 3 5-8"/></svg>',
    "reports": '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M14 3H7a2 2 0 00-2 2v14a2 2 0 002 2h10a2 2 0 002-2V8z"/></svg>',
    "notifications": '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M18 8A6 6 0 006 8c0 7-3 9-3 9h18s-3-2-3-9M13.7 21a2 2 0 01-3.4 0"/></svg>',
    "settings": '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.6 1.6 0 00.3 1.8 2 2 0 11-2.8 2.8 1.6 1.6 0 00-2.7 1.1V21a2 2 0 11-4 0 1.6 1.6 0 00-2.7-1.1 2 2 0 11-2.8-2.8A1.6 1.6 0 003 15a1.6 1.6 0 00-1.5-1H1a2 2 0 110-4h.1A1.6 1.6 0 003 9a1.6 1.6 0 00-.3-1.8 2 2 0 112.8-2.8A1.6 1.6 0 009 3.1V3a2 2 0 114 0 1.6 1.6 0 002.7 1.1 2 2 0 112.8 2.8A1.6 1.6 0 0021 9h.1a2 2 0 110 4H21a1.6 1.6 0 00-1.4 1z"/></svg>',
}


def nav_icon(key: str) -> str:
    """Marked safe at the call site: these are literals in this module and never
    user input, which is the only reason a safe filter appears in a template."""
    return _ICONS.get(key, "")

def install_globals(templates: Jinja2Templates) -> None:
    env = templates.env
    env.filters["hkd"] = hkd
    env.filters["num"] = num
    env.filters["pct"] = pct
    env.filters["short_date"] = short_date
    env.filters["enum"] = enum_value
    env.filters["markdown"] = markdown_to_html
    env.globals["BASE_CURRENCY"] = BASE_CURRENCY
    env.globals["NAV"] = NAV
    env.globals["app_env"] = settings.app_env
    env.globals["model_configured"] = _model_configured
    env.globals["nav_icon"] = nav_icon
    env.autoescape = True


def _model_configured() -> bool:
    from app.llm import client as llm

    return llm.is_available()


def render(
    request: Request,
    name: str,
    *,
    active: str = "",
    scoped: Any = None,
    **extra: Any,
) -> HTMLResponse:
    """Every page gets the same shell context: who is signed in, the CSRF token,
    the unread count and which nav item is active."""
    from app.auth import sessions

    user = getattr(request.state, "user", None)
    session_row = getattr(request.state, "session_row", None)
    unread = 0
    if scoped is not None:
        try:
            unread = scoped.notifications.unread_count()
        except Exception:  # noqa: BLE001 - a badge must never break a page
            unread = 0
    context = {
        "request": request,
        "active": active,
        "user": user,
        "csrf_token": session_row.csrf_token if session_row is not None else "",
        "unread": unread,
        "model_configured": _model_configured(),
        **extra,
    }
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(request, name, context)


def redirect_back(request: Request, fallback: str = "/dashboard") -> str:
    target = request.headers.get("referer") or fallback
    if not target.startswith(str(settings.base_url)) and target.startswith("http"):
        # An off-site referer would turn every POST into an open redirect.
        return fallback
    return target
