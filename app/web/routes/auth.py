"""Authentication routes (S1, [D13], FR-37).

Username and password only: open registration, no email address, no invite code,
no verification, no recovery flow, no roles and no user management. Three
demonstration accounts are created by the seed script (FR-40).

Session state lives in PostgreSQL; the cookie holds only a signed opaque id (A6),
HttpOnly and SameSite=Lax, Secure outside dev.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.auth import passwords, sessions
from app.auth.deps import DbDep, DirectoryDep
from app.config import get_settings
from app.guards import limits
from app.web.render import render

log = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(tags=["auth"])

COOKIE_SECURE = settings.effective_cookie_secure


def _set_cookie(response: Response, value: str) -> None:
    response.set_cookie(
        sessions.COOKIE_NAME, value, max_age=int(sessions.SESSION_TTL.total_seconds()),
        httponly=True, secure=COOKIE_SECURE, samesite="lax", path="/",
    )


def _fail(request: Request, template: str, message: str, **extra) -> HTMLResponse:
    return render(request, template, active="", error=message, **extra)


def _safe_next(value: str) -> str:
    """A same-origin path, or nothing. A login form that redirects wherever it is
    told is a phishing primitive, and `//host` is a protocol-relative URL rather
    than a path, so that is rejected too."""
    value = (value or "").strip()
    return value if value.startswith("/") and not value.startswith("//") else ""


@router.get("/login", response_class=HTMLResponse)
def login_form(
    request: Request, db: DbDep, next_path: str = Query("", alias="next"),
) -> Response:
    """A cookie is not a session. Only one that still resolves earns the bounce to
    /dashboard. Reseeding the database leaves every browser holding a cookie whose
    session row no longer exists, and bouncing that visitor onward answered with a
    bare 401 and no route back to this form -- a lockout that could only be cleared
    by deleting cookies by hand.
    """
    if sessions.resolve(db, request.cookies.get(sessions.COOKIE_NAME)) is not None:
        return RedirectResponse("/dashboard", status_code=303)
    destination = _safe_next(next_path)
    return render(request, "auth/login.html", active="",
                  next=destination, expired=bool(destination))


@router.post("/login")
def login_submit(
    request: Request,
    db: DirectoryDep,
    username: str = Form(min_length=1, max_length=64),
    password: str = Form(min_length=1, max_length=200),
    next_path: str = Form("", alias="next"),
) -> Response:
    client_ip = request.client.host if request.client else "unknown"
    limit = limits.check_rate_limit(
        user_id=None, ip=client_ip, bucket="auth", limit=20, window=300
    )
    if not limit.allowed:
        return _fail(request, "auth/login.html",
                     f"Too many attempts. Try again in {limit.retry_after_seconds}s.",
                     next=_safe_next(next_path))

    session_db = db._db
    user = db.by_username(username.strip())
    # The same message for "no such user" and "wrong password": a login form is
    # not a username oracle.
    generic = "That username and password do not match."
    if user is None:
        passwords.verify_password(_DUMMY_HASH, password)   # constant-ish time
        return _fail(request, "auth/login.html", generic, next=_safe_next(next_path))
    if not passwords.verify_password(user.password_hash, password):
        return _fail(request, "auth/login.html", generic, next=_safe_next(next_path))

    cookie_value, _csrf = sessions.issue(session_db, user)
    session_db.commit()
    log.info("login user=%s id=%s", user.username, user.id)
    response = RedirectResponse(_safe_next(next_path) or "/dashboard", status_code=303)
    _set_cookie(response, cookie_value)
    return response


@router.get("/register", response_class=HTMLResponse)
def register_form(request: Request, db: DbDep) -> Response:
    # Same rule as /login: a cookie whose session row is gone must not be treated
    # as a signed-in visitor, or this form is unreachable too.
    if sessions.resolve(db, request.cookies.get(sessions.COOKIE_NAME)) is not None:
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "auth/register.html", active="")


@router.post("/register")
def register_submit(
    request: Request,
    db: DirectoryDep,
    username: str = Form(min_length=3, max_length=64),
    password: str = Form(min_length=8, max_length=200),
    display_name: str | None = Form(default=None, max_length=120),
) -> Response:
    client_ip = request.client.host if request.client else "unknown"
    limit = limits.check_rate_limit(
        user_id=None, ip=client_ip, bucket="register", limit=10, window=600
    )
    if not limit.allowed:
        return _fail(request, "auth/register.html",
                     f"Too many attempts. Try again in {limit.retry_after_seconds}s.")

    cleaned = username.strip()
    if db.username_taken(cleaned):
        return _fail(request, "auth/register.html",
                     "That username is taken.", username=cleaned)
    try:
        passwords.require_policy(password)
    except ValueError as exc:
        return _fail(request, "auth/register.html", str(exc), username=cleaned)

    session_db = db._db
    user = db.create(
        username=cleaned, password_hash=passwords.hash_password(password),
        display_name=(display_name or "").strip() or None,
    )
    session_db.commit()

    # A brand-new account still needs a default account row, the system category
    # taxonomy and the three (disabled) alert rules, or every screen would show
    # an empty state that looks like a bug.
    from app.data.session import session_scope
    from app.seed.bootstrap import bootstrap_user

    with session_scope() as bootstrap_db:
        bootstrap_user(bootstrap_db, user.id)

    cookie_value, _csrf = sessions.issue(session_db, user)
    session_db.commit()
    log.info("registered user=%s id=%s", user.username, user.id)
    response = RedirectResponse("/onboarding", status_code=303)
    _set_cookie(response, cookie_value)
    return response


@router.post("/logout")
def logout(request: Request, db: DirectoryDep) -> Response:
    cookie_value = request.cookies.get(sessions.COOKIE_NAME)
    sessions.revoke(db._db, cookie_value)
    db._db.commit()
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(sessions.COOKIE_NAME, path="/")
    return response


# A stable dummy hash so a missing username still pays the argon2 cost, which
# keeps login timing from revealing whether an account exists.
_DUMMY_HASH = passwords.hash_password("cashcompass-timing-equaliser")
