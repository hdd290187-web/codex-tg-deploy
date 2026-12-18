"""FastAPI application factory for Codex TG Deployment Center."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import PREFIX, Settings, official_endpoint
from .db import Database
from .deps import PACKAGE_DIR, TEMPLATES
from .i18n import (
    LOCALE_COOKIE,
    LOCALES,
    browser_messages,
    current_locale,
    language_names,
    locale_scope,
    negotiate_locale,
    release_label,
    t,
)
from .routes import auth, components, deploy, releases, templates
from .security import SecretBox
from .services.component_sync import ComponentSyncFacade
from .services.deploy_service import DeploymentService
from .services.provider_service import ProviderModelsService
from .services.template_service import (
    ConfigTemplateBody,
    TemplateService,
    default_config_template,
)

LOG = logging.getLogger("codex_deploy")
# Register functions once. Locale values belong to the request, never the shared environment.
TEMPLATES.globals.update(
    t=t,
    current_locale=current_locale,
    language_names=language_names,
    browser_messages=browser_messages,
    release_label=release_label,
    official_base_url=official_endpoint,
)

__all__ = [
    "ConfigTemplateBody",
    "create_app",
    "default_config_template",
]


async def cleanup_loop(app: FastAPI) -> None:
    while True:
        try:
            app.state.db.cleanup()
        except Exception:
            LOG.exception("periodic cleanup failed")
        await asyncio.sleep(60)


def create_app(settings: Settings | None = None) -> FastAPI:
    active_settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        active_settings.database_path.parent.mkdir(parents=True, exist_ok=True)
        app.state.settings = active_settings
        app.state.db = Database(active_settings.database_path)
        app.state.box = SecretBox(active_settings.master_key)
        app.state.template_service = TemplateService(app.state.db, active_settings)
        app.state.template_service.initialize_cache()
        app.state.deploy_service = DeploymentService(
            app.state.db,
            app.state.box,
            active_settings,
            app.state.template_service,
        )
        app.state.component_sync = ComponentSyncFacade(app.state.db, active_settings)
        app.state.provider_service = ProviderModelsService()
        app.state.http = httpx.AsyncClient(timeout=httpx.Timeout(15, connect=8), trust_env=False)
        cleanup_task = asyncio.create_task(cleanup_loop(app))
        try:
            yield
        finally:
            cleanup_task.cancel()
            await app.state.provider_service.aclose()
            await app.state.http.aclose()
            with suppress(asyncio.CancelledError):
                await cleanup_task

    app = FastAPI(
        title="Codex TG Deployment Center",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        # CenterRoute handles field-level errors. Do not echo unknown inputs from other routes.
        return JSONResponse(status_code=422, content={"detail": {"code": "error.invalidForm", "params": {}}})

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        is_page = request.method == "GET" and request.url.path in {f"{PREFIX}/", f"{PREFIX}/config"}
        selected = request.query_params.get("lang") if is_page else None
        preference = selected if selected in LOCALES else request.cookies.get(LOCALE_COOKIE)
        locale = negotiate_locale(request.headers.get("accept-language", ""), preference)
        with locale_scope(locale):
            response: Response = await call_next(request)
        if is_page and response.headers.get("content-type", "").startswith("text/html"):
            response.headers["Content-Language"] = locale
            response.headers.add_vary_header("Accept-Language, Cookie")
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'self'",
            )
            if selected in LOCALES:
                response.set_cookie(
                    LOCALE_COOKIE,
                    locale,
                    max_age=365 * 24 * 3600,
                    path=f"{PREFIX}/",
                    secure=active_settings.secure_cookie,
                    httponly=True,
                    samesite="lax",
                )
        if request.url.path.startswith(f"{PREFIX}/releases/"):
            response.headers["Cache-Control"] = "public, max-age=60"
        else:
            response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    app.mount(f"{PREFIX}/static", StaticFiles(directory=PACKAGE_DIR / "static"), name="static")
    app.include_router(auth.router)
    app.include_router(deploy.router)
    app.include_router(templates.router)
    app.include_router(components.router)
    app.include_router(releases.router)

    return app
