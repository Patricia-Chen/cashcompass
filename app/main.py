"""FastAPI application factory, middleware order and lifespan.

Middleware runs outside-in, so the order below is deliberate:
  1. request id and access log -- every later layer can cite the id;
  2. security headers -- applied even to error responses;
  3. the router tree, where authentication, CSRF and rate limits are dependencies.

There is no CORS middleware: the UI is server-rendered from the same origin, so
there is nothing to allow (NFR-09).
"""
from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, Response
from app.web.json import JsonResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pathlib import Path

from app.config import get_settings
from app.observability.logging import configure_logging

settings = get_settings()
log = logging.getLogger("cashcompass")

WEB_DIR = Path(__file__).resolve().parent / "web"
TEMPLATE_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"


def _wants_html(request: Request) -> bool:
    """True when the caller is a browser navigating to a page, rather than a script
    or a fetch asking for data. `/api` and `/static` are always treated as data."""
    if request.url.path.startswith(("/static", "/api")):
        return False
    if request.headers.get("HX-Request"):
        return True
    return "text/html" in request.headers.get("accept", "")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging(settings.log_level)
    log.info("starting CashCompass env=%s base_currency=HKD", settings.app_env)

    scheduler = None
    if settings.enable_scheduler:
        from app.scheduler.runner import start as start_scheduler, stop as stop_scheduler

        scheduler = start_scheduler()
        app.state.stop_scheduler = stop_scheduler

    yield

    if scheduler is not None:
        try:
            app.state.stop_scheduler()
        except Exception:  # noqa: BLE001
            log.exception("scheduler did not stop cleanly")
    log.info("shutdown complete")


def create_app() -> FastAPI:
    app = FastAPI(
        title="CashCompass",
        version="0.1.0",
        docs_url=None if settings.is_prod else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_prod else "/openapi.json",
        lifespan=lifespan,
    )

    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
    from app.web.render import install_globals

    install_globals(templates)
    app.state.templates = templates

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def request_id_and_log(request: Request, call_next):
        request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex[:16]
        request.state.request_id = request_id
        started = time.monotonic()
        try:
            response = await call_next(request)
        except Exception:
            log.exception("unhandled error on %s %s", request.method, request.url.path)
            response = JsonResponse(
                {"error": "internal_error", "request_id": request_id}, status_code=500
            )
        elapsed = int((time.monotonic() - started) * 1000)
        response.headers["X-Request-Id"] = request_id
        log.info("%s %s -> %d in %dms", request.method, request.url.path,
                 response.status_code, elapsed)
        return response

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Permissions-Policy", "geolocation=(), camera=(), microphone=(), interest-cohort=()"
        )
        if settings.is_prod:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response

    from app.web.routes import (auth, budgets, chat, dashboard, forecast, goals,
                                imports, notifications, pages,
                                settings as settings_routes, transactions)

    for router in (auth.router, pages.router, dashboard.router, chat.router,
                   transactions.router, imports.router, budgets.router, goals.router,
                   forecast.router, notifications.router, settings_routes.router):
        app.include_router(router)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> Response:
        return JsonResponse({"status": "ok"})

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> Response:
        from app.observability.health import readiness

        report = readiness()
        return JsonResponse(report, status_code=200 if report["ready"] else 503)

    @app.exception_handler(404)
    async def not_found(request: Request, exc: Exception) -> Response:
        if request.url.path.startswith(("/static", "/api")):
            return JsonResponse({"error": "not_found"}, status_code=404)
        return RedirectResponse("/dashboard", status_code=303)

    @app.exception_handler(401)
    async def unauthenticated(request: Request, exc: Exception) -> Response:
        """A lapsed session sends a browser to the login form, not to a JSON body.

        The 401 is raised by a dependency (app/auth/deps.py) which cannot tell a
        page navigation from an API call, so the choice is made here and the
        dependency stays a pure guard. Without it, a cookie that outlives its
        session row -- exactly what reseeding the database leaves behind -- rendered
        `{"detail": "not authenticated"}` over a screen, and /login then bounced the
        same visitor back to that screen because it only checked that a cookie
        existed. That is a lockout with no route back to the form.
        """
        detail = getattr(exc, "detail", "not authenticated")
        if not _wants_html(request):
            return JsonResponse({"detail": detail}, status_code=401)
        target = "/login"
        if request.url.path not in ("/login", "/register"):
            target = f"/login?next={quote(request.url.path)}"
        if request.headers.get("HX-Request"):
            # htmx acts on HX-Redirect whatever the status code, which a partial
            # swap into the page cannot express.
            return Response(status_code=401, headers={"HX-Redirect": target})
        return RedirectResponse(target, status_code=303)

    return app


app = create_app()
