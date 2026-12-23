"""FastAPI app factory (the web seam).

Binds behind a reverse proxy. Owns the AppContainer lifecycle. Mounts webhook + health
routers. The bot dispatcher and cabinet API mount here later.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.types import Scope

from src.core.config import get_settings
from src.core.logging import configure_logging, get_logger
from src.infrastructure.di import AppContainer
from src.web.body_limit import BodyLimitMiddleware
from src.web.routes import (
    admin,
    agent,
    app_api,
    app_lan,
    app_telemetry,
    cabinet,
    cabinet_auth,
    cabinet_link,
    cabinet_routers,
    downloads,
    health,
    panel,
    payments,
)
from src.web.routes.admin.api_key_auth import AdminKeyResponseFilter
from src.web.routes.admin.auth import bootstrap_admin
from src.web.routes.admin.maintenance import bootstrap_public_urls, bootstrap_report_topics
from src.web.routes.admin.menu import bootstrap_menu
from src.web.routes.admin.notifications import bootstrap_notifications
from src.web.routes.admin.reminders import bootstrap_reminders

# Built admin SPA (admin/dist) — mounted when present (dev runs vite instead).
_ADMIN_DIST = Path(__file__).resolve().parents[2] / "admin" / "dist"
# Written by the Dockerfile; absent when run from a checkout.
_BUILD_DATE = Path(__file__).resolve().parents[2] / "BUILD_DATE"
# End-user mini-app (static, no build step).
_MINIAPP_DIR = Path(__file__).resolve().parents[2] / "miniapp" / "app"
# Standalone browser cabinet (email/OAuth/guest purchase) — served at /web.
_WEB_DIR = Path(__file__).resolve().parents[2] / "web"
# Public marketing site (tariffs + «личный кабинет» CTA), themed per design — served at /.
_SITE_DIR = Path(__file__).resolve().parents[2] / "site"
# Admin-uploaded media (broadcasts, menu screens, covers) — created on demand.
_UPLOADS_DIR = Path("uploads")

log = get_logger(__name__)


class NoCacheHTMLStatic(StaticFiles):
    """StaticFiles that tells the browser never to cache .html (the SPA entry point),
    while hashed JS/CSS assets keep their long cache. Without this a cached index.html
    keeps loading the OLD asset hashes after a deploy, so the admin never sees the new
    build — the exact «фронт не подхватывает свежую версию» complaint."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if path.endswith(".html") or path in ("", "/", "."):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


class NoSniffStatic(StaticFiles):
    """User/admin uploads: X-Content-Type-Options: nosniff, so a browser never second-guesses
    the extension-derived type of an uploaded file (no «image» rendered as HTML/script)."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response


_ASSET_REF = re.compile(r'(src|href)="([\w.-]+\.(?:js|css))"')


class VersionedStatic(NoCacheHTMLStatic):
    """For the un-hashed static apps (mini-app, web cabinet): their ``app.js``/``app.css``
    keep fixed names, so Telegram's WebView kept serving a stale copy after every deploy
    (no new buttons, no chat polling). The HTML entry now references each local asset as
    ``name?v=<content hash>`` — a changed file is a new URL, so even a client holding the old
    copy fetches the new one — and the assets themselves must be revalidated on each load."""

    def _versioned_html(self, html_path: Path) -> str:
        base = html_path.parent

        def stamp(m: re.Match[str]) -> str:
            asset = base / m.group(2)
            if not asset.is_file():
                return m.group(0)
            digest = hashlib.sha256(asset.read_bytes()).hexdigest()[:10]
            return f'{m.group(1)}="{m.group(2)}?v={digest}"'

        return _ASSET_REF.sub(stamp, html_path.read_text(encoding="utf-8"))

    async def get_response(self, path: str, scope: Scope) -> Response:
        if path.endswith(".html") or path in ("", "/", "."):
            full, _ = self.lookup_path("index.html" if path in ("", "/", ".") else path)
            if full:
                return HTMLResponse(
                    self._versioned_html(Path(full)),
                    headers={"Cache-Control": "no-cache, must-revalidate"},
                )
        response = await super().get_response(path, scope)
        if path.endswith((".js", ".css")):
            response.headers["Cache-Control"] = "no-cache"
        return response


async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Last-resort handler: report to telemetry, answer clean JSON with an error id.

    HTTPException and validation errors never reach here — only genuine bugs do.
    The stack trace stays server-side; the client gets a short id to quote to support.
    """
    container: AppContainer | None = getattr(request.app.state, "container", None)
    # The route TEMPLATE (/api/users/{user_id}), never the concrete path — concrete
    # paths embed telegram ids / user ids / HWIDs that must not leave the box.
    route = request.scope.get("route")
    endpoint = getattr(route, "path", None) or "unmatched"
    error_id = ""
    if container is not None:
        error_id = container.telemetry.report(
            exc, source="web", context={"endpoint": endpoint, "method": request.method}
        )
    log.error("unhandled web error", error_id=error_id, path=request.url.path, exc_info=exc)
    # This handler runs above CORSMiddleware, so echo the ACAO header ourselves — else a
    # cross-origin cabinet/mini-app can't read error_id from the 500.
    headers: dict[str, str] = {}
    origin = request.headers.get("origin")
    allowed = get_settings().web.cors_origins
    if origin and ("*" in allowed or origin in allowed):
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Credentials"] = "true"
    return JSONResponse(
        status_code=500,
        content={"ok": False, "detail": "внутренняя ошибка сервера", "error_id": error_id},
        headers=headers,
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(level=settings.log.level, json=settings.log.use_json)
    container = AppContainer(settings)
    app.state.container = container
    await bootstrap_admin(container)
    await bootstrap_menu(container)
    await bootstrap_reminders(container)
    await bootstrap_notifications(container)
    await bootstrap_report_topics(container)
    await bootstrap_public_urls(container)  # auto-wire bot <-> mini-app from WEB__PUBLIC_URL
    try:
        yield
    finally:
        await container.aclose()


def _built_at() -> str | None:
    """When the running image was built (ISO, UTC), None outside the image."""
    try:
        return _BUILD_DATE.read_text(encoding="ascii").strip() or None
    except OSError:
        return None


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="VPN-shop base", lifespan=lifespan)
    app.add_exception_handler(Exception, unhandled_error_handler)
    # Read-only API keys: mask e-mails/phones in their answers + per-key request journal.
    app.add_middleware(AdminKeyResponseFilter)
    # Body caps for the Windows-app API + support-photo uploads (bodies are read before auth).
    app.add_middleware(BodyLimitMiddleware)
    if settings.web.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.web.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    app.include_router(health.router)
    app.include_router(payments.router)
    app.include_router(panel.router)
    app.include_router(admin.router)
    app.include_router(cabinet.router)
    app.include_router(cabinet_auth.router)
    app.include_router(cabinet_link.router)
    app.include_router(cabinet_routers.router)
    app.include_router(app_api.router)  # Windows app: support chat by subscription link
    app.include_router(app_lan.router)  # Windows app: LAN Play rooms over Headscale
    app.include_router(app_telemetry.router)  # Windows app: DevVersion diagnostics reports
    app.include_router(agent.router)
    app.include_router(agent.short_router)
    app.include_router(downloads.router)  # /download/windows -> the current Windows installer

    @app.get("/dl", response_class=HTMLResponse)
    async def _deep_link_redirect(to: str, request: Request, sig: str = "") -> HTMLResponse:
        """Hand a client-app deep link (happ://…) to the OS. Telegram's in-app WebView cannot
        open custom schemes — a direct anchor/navigation fails with ERR_UNKNOWN_URL_SCHEME — and
        WebApp.openLink() accepts http(s) only. So the mini-app opens THIS https page via
        openLink (external browser), which then fires the scheme; the OS routes it to the app.
        The scheme is allow-listed so this can't be abused as an open redirect (javascript:, …),
        and the link must carry OUR signature (``sig``, issued by /api/cabinet/connection) —
        otherwise anyone could send out our-domain/dl?to=clash://…?url=https://evil/… and
        import a stranger's profile in our name."""
        import html as _html

        from src.application.services.connection import APP_LINK_SCHEMES, DL_MAX_LINK, verify_dl
        from src.web.deps import dl_secret

        if len(to) > DL_MAX_LINK or not to.startswith(APP_LINK_SCHEMES):
            raise HTTPException(400, "scheme not allowed")
        if not verify_dl(to, sig, dl_secret(request.app.state.container)):
            # A plain page, not JSON: this is what a person sees in their browser.
            return HTMLResponse(
                "<!doctype html><meta charset=utf-8>"
                "<meta name=viewport content='width=device-width,initial-scale=1'>"
                "<title>Ссылка недействительна</title>"
                "<body style='font-family:system-ui,sans-serif;text-align:center;padding:40px'>"
                "<p>Ссылка недействительна или устарела. Вернитесь в приложение CipherWay "
                "и нажмите «Добавить подписку» ещё раз.</p>",
                status_code=400,
            )
        # Android (Chrome and Telegram's in-app WebView) won't launch an app from a bare
        # `scheme://` link even on tap — it needs an Android intent:// URL. iOS/desktop open the
        # plain scheme fine. Rewrite to intent:// only for Android so the button works everywhere.
        launch = to
        if "android" in request.headers.get("user-agent", "").lower():
            scheme, _, rest = to.partition("://")
            launch = f"intent://{rest}#Intent;scheme={scheme};end"
        href = _html.escape(launch, quote=True)
        # Gesture-first: a browser fires a custom scheme only on a real user tap. Auto-navigating
        # (location.href) is blocked on Android/Windows and REPLACES this page with the browser's
        # ERR_UNKNOWN_URL_SCHEME error, hiding the button — so the primary action is a big tap
        # button. The hidden iframe is a silent best-effort auto-launch that can't replace the page.
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>Открыть приложение</title>"
            "<body style='margin:0;min-height:100vh;box-sizing:border-box;display:flex;"
            "flex-direction:column;align-items:center;justify-content:center;gap:20px;"
            "font-family:system-ui,-apple-system,sans-serif;background:#0f1319;color:#e6e9ef;"
            "text-align:center;padding:32px'>"
            "<p style='font-size:16px;margin:0;max-width:300px'>Нажмите кнопку, чтобы открыть "
            "приложение и импортировать подписку:</p>"
            f'<a href="{href}" style=\'padding:16px 30px;background:#4159c7;color:#fff;'
            "border-radius:12px;text-decoration:none;font-weight:700;font-size:17px'>"
            "⚡ Открыть приложение</a>"
            "<p style='color:#8b96a3;font-size:13px;margin:0;max-width:300px'>Не открылось? "
            "Установите приложение и повторите — либо скопируйте ссылку и добавьте вручную.</p>"
            f"<iframe src=\"{href}\" style='display:none' aria-hidden=true></iframe>"
        )

    @app.get("/api/version")
    async def _version() -> JSONResponse:
        """Public build id — the SPA shows it and polls it to detect a fresh deploy."""
        from src.core.constants import APP_VERSION

        return JSONResponse(
            {
                "version": APP_VERSION,
                "build": get_settings().app.build_sha or "",
                "built_at": _built_at(),
            }
        )

    if _ADMIN_DIST.is_dir():
        app.mount("/admin", NoCacheHTMLStatic(directory=_ADMIN_DIST, html=True), name="admin-spa")
    if _MINIAPP_DIR.is_dir():
        app.mount("/app", VersionedStatic(directory=_MINIAPP_DIR, html=True), name="miniapp")
    if _WEB_DIR.is_dir():
        app.mount("/web", VersionedStatic(directory=_WEB_DIR, html=True), name="web-cabinet")
    _UPLOADS_DIR.mkdir(exist_ok=True)
    app.mount("/uploads", NoSniffStatic(directory=_UPLOADS_DIR), name="uploads")
    # The public site is a catch-all at "/", so it MUST mount last — after every API
    # router and the /admin, /app, /web, /uploads mounts, which still match first.
    if _SITE_DIR.is_dir():
        app.mount("/", StaticFiles(directory=_SITE_DIR, html=True), name="site")
    return app


app = create_app()
