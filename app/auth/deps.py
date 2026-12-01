"""FastAPI dependencies: authentication, ownership scope, CSRF.

`scoped` is the only way a route reaches the database. It requires an
authenticated user, so an unauthenticated route cannot obtain a repository
even by accident (I4, FR-38).
"""
from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Form, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.auth import sessions
from app.data.repositories import Scoped, UserDirectory
from app.data.session import SessionFactory


def get_db(request: Request) -> Iterator[Session]:
    db = SessionFactory()
    try:
        yield db
    finally:
        db.close()


DbDep = Annotated[Session, Depends(get_db)]


def current_user(request: Request, db: DbDep):
    resolved = sessions.resolve(db, request.cookies.get(sessions.COOKIE_NAME))
    if resolved is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="not authenticated",
            headers={"WWW-Authenticate": "Session"},
        )
    user, session_row = resolved
    request.state.user = user
    request.state.session_row = session_row
    return user


CurrentUser = Annotated[object, Depends(current_user)]


def scoped(request: Request, user: CurrentUser, db: DbDep) -> Iterator[Scoped]:
    """Ownership-scoped repositories, bound to the authenticated user."""
    scope = Scoped(db, user.id)
    request.state.scoped = scope
    try:
        yield scope
    finally:
        pass


ScopedDep = Annotated[Scoped, Depends(scoped)]


def directory(db: DbDep) -> UserDirectory:
    """Unscoped access to `app_user` only. Auth layer only."""
    return UserDirectory(db)


DirectoryDep = Annotated[UserDirectory, Depends(directory)]


FORM_CONTENT_TYPES = ("application/x-www-form-urlencoded", "multipart/form-data")


async def require_csrf(
    request: Request,
    user: CurrentUser,
    db: DbDep,
) -> None:
    """CSRF on every mutating route (NFR-09).

    Accepts the token as the X-CSRF-Token header or as a csrf_token form field, so
    HTMX/JSON calls and plain HTML forms both work.

    The form is read off the request rather than declared as a Form() parameter on
    purpose. Declaring one here makes FastAPI treat the whole route as form-encoded,
    so every JSON-bodied mutating route -- /chat/confirm, /chat/feedback,
    /notifications/read -- was rejected with a 422 asking for a field named "body"
    before its handler ever ran. Only a request that actually carries a form is
    parsed, and Starlette caches the result so Form() parameters downstream still
    resolve.
    """
    supplied = request.headers.get(sessions.CSRF_HEADER)
    if not supplied:
        content_type = request.headers.get("content-type", "")
        if any(kind in content_type for kind in FORM_CONTENT_TYPES):
            value = (await request.form()).get(sessions.CSRF_FIELD)
            supplied = str(value) if value is not None else None
    resolved = sessions.resolve(db, request.cookies.get(sessions.COOKIE_NAME))
    if resolved is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="not authenticated")
    _, session_row = resolved
    if not sessions.csrf_ok(session_row, supplied):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF validation failed")


CsrfDep = Annotated[None, Depends(require_csrf)]