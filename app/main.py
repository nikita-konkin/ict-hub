"""
main.py — FastAPI application factory and startup.

This is the entry point Uvicorn runs. It wires together all the middleware,
routers, static files, and templates, then performs first-boot initialisation
(creating database tables and a default admin user if none exist).
"""

from __future__ import annotations

import logging
import os
import urllib.parse
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse
from fastapi.responses import RedirectResponse as _RR
from fastapi.responses import Response as _Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import Receive, Scope, Send

from app import (
    analysis,
    api,
    auth,
    feedback,
    indexed_data,
    indexer_progress,
    ionmaps,
    jobs,
    stations_map,
    tec_map,
    tec_map_dtec,
)
from app import config as cfg
from app.auth import hash_password, verify_password
from app.config import ADMIN_PASSWORD, SECRET_KEY
from app.database import SessionLocal, engine
from app.job_runtime import mark_legacy_stopped_jobs, start_job_runtime, stop_job_runtime
from app.models import Base, User

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Lifespan (replaces deprecated @app.on_event("startup"))
# ─────────────────────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Code inside the 'with' block runs at startup; code after 'yield' at shutdown.
    We use this to create the database tables and seed the admin user exactly once.
    """
    logger.info("Creating database tables if they don't exist…")
    Base.metadata.create_all(bind=engine)

    # Lightweight schema migration: add users.permissions_json if missing.
    # This project intentionally avoids Alembic; we keep migrations minimal.
    from sqlalchemy import text

    with engine.begin() as conn:
        try:
            cols = [row[1] for row in conn.execute(text("PRAGMA table_info(users)")).all()]
        except Exception:
            cols = []
        if "permissions_json" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN permissions_json TEXT NOT NULL DEFAULT ''"))
        if "must_change_password" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN must_change_password BOOLEAN NOT NULL DEFAULT 0"))

        # Ensure feedback_reports exists for upgraded deployments (no Alembic).
        # Base.metadata.create_all should create it, but we keep this guard so
        # a long-running dev server can accept feedback immediately after code
        # hot-reload without requiring a manual restart.
        try:
            tables = [row[0] for row in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).all()]
        except Exception:
            tables = []
        if "feedback_reports" not in tables:
            Base.metadata.create_all(bind=engine)

        # Performance/size guardrails for large job-event tables.
        # This helps pruning queries avoid full-table scans.
        conn.execute(
            text("CREATE INDEX IF NOT EXISTS idx_job_events_job_type_id ON job_events(job_id, event_type, id)")
        )

        mark_legacy_stopped_jobs(conn)

    # If no users exist at all, create a default admin so the system is usable
    # immediately after first boot. The admin can then create other accounts.
    db = SessionLocal()
    try:
        user_count = db.query(User).count()
        if user_count == 0:
            weak = cfg.is_weak_admin_password(ADMIN_PASSWORD)
            admin = User(
                username="admin",
                hashed_pw=hash_password(ADMIN_PASSWORD),
                role="admin",
                # Force a change on first login when seeded with a weak/default password.
                must_change_password=weak,
            )
            db.add(admin)
            db.commit()
            if weak:
                logger.warning(
                    "First boot: created default admin with a WEAK/default password "
                    "(ADMIN_PASSWORD). The admin will be forced to set a new password "
                    "on first login. Set a strong ADMIN_PASSWORD before first boot to avoid this."
                )
            else:
                logger.info("First boot: created default admin user from ADMIN_PASSWORD.")

        # Upgrade path: if the configured ADMIN_PASSWORD is still weak/default and
        # an existing admin account still uses it, force a rotation on next login.
        if cfg.is_weak_admin_password(ADMIN_PASSWORD):
            flagged = False
            for admin_u in db.query(User).filter(User.role == "admin").all():
                if not admin_u.must_change_password and verify_password(ADMIN_PASSWORD, admin_u.hashed_pw):
                    admin_u.must_change_password = True
                    flagged = True
                    logger.warning(
                        "Admin %r still uses the default/weak password; flagged for a "
                        "forced password change on next login.",
                        admin_u.username,
                    )
            if flagged:
                db.commit()
    finally:
        db.close()

    await start_job_runtime()
    yield  # Application runs

    await stop_job_runtime()
    logger.info("Shutting down.")


# ─────────────────────────────────────────────────────────────────────────────
# Application
# ─────────────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="ConverterHub",
    description="Local-network web interface for Docker-based data converters.",
    lifespan=lifespan,
)

# SessionMiddleware signs the session cookie with SECRET_KEY.
# https_only is env-driven (SESSION_COOKIE_SECURE): OFF by default so plain-HTTP
# local deployments keep working, ON when served over HTTPS behind a TLS proxy.
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    session_cookie="ch_session",
    max_age=cfg.SESSION_MAX_AGE_SEC,
    https_only=cfg.SESSION_COOKIE_SECURE,
    same_site="lax",
)


class _GZipExceptEventStreams(GZipMiddleware):
    """
    GZipMiddleware that leaves Server-Sent Events uncompressed. The compressor
    holds output back until its buffer fills, so gzipped job-log events reached
    the browser in bursts, or only when the job ended. Newer Starlette releases
    skip text/event-stream themselves; the pinned one does not. The request is
    enough to tell: EventSource always sends `Accept: text/event-stream`.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and "text/event-stream" in Headers(scope=scope).get("accept", ""):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


# Compress responses over 1KB (pages, and the CSS/JS under /static).
app.add_middleware(_GZipExceptEventStreams, minimum_size=1000)


# ── Security headers + CSRF (Origin) guard ────────────────────────────────────
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}


def _request_is_same_origin(request: Request) -> bool:
    """
    Compare the browser-set Origin (or Referer) host to the Host header. Browsers
    always send Origin on cross-site POSTs, so a mismatch is a CSRF attempt.
    Requests with neither header (non-browser clients, server-to-server) are
    allowed — CSRF is a browser-only threat.
    """
    host = request.headers.get("host")
    for header in ("origin", "referer"):
        value = request.headers.get(header)
        if value:
            try:
                netloc = urllib.parse.urlsplit(value).netloc
            except Exception:
                return False
            return bool(netloc) and netloc == host
    return True


def _apply_security_headers(request: Request, response) -> None:
    h = response.headers
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "same-origin")
    # The UI ships inline CSS/JS (no SPA bundle), so 'unsafe-inline'/'unsafe-eval'
    # are required for it to function; the real wins here are frame-ancestors
    # (clickjacking) and base-uri/object-src lockdown. Tighten once assets are
    # externalised with hashes/nonces.
    h.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "img-src 'self' data: blob: http: https:; "
        # IonMaps plays a rendered MP4/WebM from a blob: URL.
        "media-src 'self' blob:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
        # The stations map's OpenStreetMap background: MapLibre runs in a
        # blob: worker and fetches the tiles.
        "worker-src 'self' blob:; "
        "connect-src 'self' https://tile.openstreetmap.org; font-src 'self' data:; "
        "frame-ancestors 'none'; base-uri 'self'; object-src 'none'",
    )
    if request.url.scheme == "https":
        # Browsers ignore COOP on plain HTTP and log an error on every page.
        h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    if cfg.CSRF_ORIGIN_CHECK_ENABLED and request.method not in _SAFE_METHODS and not _request_is_same_origin(request):
        return PlainTextResponse("Cross-origin request blocked", status_code=403)
    response = await call_next(request)
    if cfg.SECURITY_HEADERS_ENABLED:
        _apply_security_headers(request, response)
    return response


class _RevalidatedStaticFiles(StaticFiles):
    """
    StaticFiles that makes browsers and proxies check back before reusing a
    file. Without Cache-Control they guess how long a file stays fresh from
    its Last-Modified date, so after a deploy they kept running the previous
    release's page scripts (the stations map still fetched its map outlines
    from cdn.plot.ly). An unchanged file revalidates as a 304 via its ETag.
    """

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> _Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = "no-cache"
        return response


# Ensure the static directory exists — Starlette will raise RuntimeError if it doesn't
os.makedirs("app/static", exist_ok=True)

# Serve CSS / any future static assets
app.mount("/static", _RevalidatedStaticFiles(directory="app/static"), name="static")

# Register routers
app.include_router(auth.router)
app.include_router(jobs.router)
app.include_router(analysis.router)
app.include_router(api.router)
app.include_router(ionmaps.router)
app.include_router(indexed_data.router)
app.include_router(indexer_progress.router)
app.include_router(stations_map.router)
app.include_router(feedback.router)
app.include_router(tec_map.router)
app.include_router(tec_map_dtec.router)

# ─────────────────────────────────────────────────────────────────────────────
# API proxy routes for external services
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# Global exception handler for 303 redirects issued by get_current_user()
# ─────────────────────────────────────────────────────────────────────────────
# FastAPI by default turns HTTPExceptions into JSON responses. We need 303
# redirects (from the auth dependency) to actually redirect, not return JSON.


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    if exc.status_code == 303:
        location = (exc.headers or {}).get("Location", "/login")
        if request.headers.get("HX-Request") == "true":
            # The XHR would follow a 303 itself and HTMX would swap the login
            # (or password-change) page into the fragment target; ask HTMX to
            # navigate the whole page instead.
            return _Response(status_code=204, headers={"HX-Redirect": location})
        return _RR(url=location, status_code=303)
    # For all other HTTP errors, re-raise so FastAPI's default handler runs
    from fastapi.exception_handlers import http_exception_handler as _default

    return await _default(request, exc)
