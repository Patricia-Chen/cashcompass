"""Server-side sessions and CSRF (NFR-09, US-7.1 AC3).

The cookie holds only an opaque 256-bit random id (A6). Everything else --
user id, CSRF token, expiry -- lives in `app_session` in PostgreSQL. Signing the
cookie value with SECRET_KEY means a stolen database cannot be used to mint a
session for an arbitrary user id without also knowing the secret.
"""
from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

from itsdangerous import BadSignature, SignatureExpired, TimestampSigner
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.data.models import AppSession, User

COOKIE_NAME = "cc_session"
CSRF_HEADER = "X-CSRF-Token"
CSRF_FIELD = "csrf_token"
SESSION_TTL = timedelta(days=14)
COOKIE_SECURE = get_settings().effective_cookie_secure

_signer = TimestampSigner(get_settings().secret_key)


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def issue(db: Session, user: User) -> tuple[str, str]:
    """Create a session row and return (cookie_value, csrf_token)."""
    session_id = _new_token()
    now = datetime.now(UTC)
    row = AppSession(
        id=session_id,
        user_id=user.id,
        csrf_token=_new_token(),
        created_at=now,
        expires_at=now + SESSION_TTL,
    )
    db.add(row)
    db.flush()
    cookie_value = _signer.sign(session_id).decode("utf-8")
    return cookie_value, row.csrf_token


def resolve(db: Session, cookie_value: str | None) -> tuple[User, AppSession] | None:
    """Return (user, session) for a valid cookie, else None. Never raises."""
    if not cookie_value:
        return None
    try:
        session_id = _signer.unsign(cookie_value, max_age=int(SESSION_TTL.total_seconds()))
        session_id = session_id.decode("utf-8")
    except (BadSignature, SignatureExpired):
        return None
    row = db.scalars(
        select(AppSession).where(AppSession.id == session_id, AppSession.revoked_at.is_(None))
    ).first()
    if row is None or row.expires_at < datetime.now(UTC):
        return None
    user = db.get(User, row.user_id)
    if user is None:
        return None
    return user, row


def revoke(db: Session, cookie_value: str | None) -> None:
    resolved = resolve(db, cookie_value)
    if resolved is None:
        return
    _, row = resolved
    row.revoked_at = datetime.now(UTC)
    db.flush()


def csrf_ok(session_row: AppSession, supplied: str | None) -> bool:
    """Constant-time comparison of the submitted token against the session's."""
    if not supplied:
        return False
    return secrets.compare_digest(session_row.csrf_token, supplied)
