"""Shared FastAPI dependencies, template rendering, and multi-tab stable CSRF helpers."""
from __future__ import annotations

import hmac
import sqlite3
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, cast
from urllib.parse import urlsplit

from fastapi import Depends, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse
from fastapi.routing import APIRoute
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .config import PREFIX, Settings
from .db import Database
from .security import derive_csrf_token, install_log_redaction, token_hash
from .services.component_sync import ComponentSyncFacade
from .services.deploy_service import DeploymentService
from .services.provider_service import ProviderModelsService
from .services.template_service import TemplateService

install_log_redaction()

PACKAGE_DIR: Final[Path] = Path(__file__).resolve().parent
TEMPLATES = Environment(
    loader=FileSystemLoader(PACKAGE_DIR / "templates"),
    autoescape=select_autoescape(("html", "xml")),
)
COOKIE_NAME: Final[str] = "codex_deploy_session"


@dataclass(slots=True)
class AuthSession:
    """Authenticated administrator session bound to a cookie token hash."""

    id_hash: str
    csrf_hash: str


def api_error(status: int, code: str, **params: str | int) -> HTTPException:
    """The browser localizes these codes. Never interpolate upstream responses or submitted values."""
    return HTTPException(status_code=status, detail={"code": code, "params": params})


class CenterRoute(APIRoute):
    """Keep validation errors free of submitted field names, raw values and exception text."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                first = exc.errors()[0]
                code = str(first.get("msg", "")).removeprefix("Value error, ")
                if code in {
                    "provider.invalid_url", "provider.invalid_key", "provider.codex_credentials",
                    "provider.claude_credentials", "deploy.invalid_prompt", "deploy.prompt_too_large",
                    "deploy.invalid_model", "deploy.invalid_effort", "telegram.invalid_bot",
                    "config.invalidGeneric", "config.invalidSecret",
                }:
                    raise api_error(422, code) from None
                if first.get("loc") == ("body", "bot_token"):
                    raise api_error(422, "telegram.invalid_bot") from None
                if first.get("loc") == ("body", "codex_pre_instructions"):
                    raise api_error(422, "deploy.prompt_too_large") from None
                raise api_error(422, "error.invalidForm") from None
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc) or "busy" in str(exc):
                    raise api_error(503, "error.conflict") from None
                raise

        return handle


def check_origin(request: Request, *, required: bool = False) -> None:
    base = urlsplit(get_settings(request).public_base_url)
    origins = request.headers.getlist("origin")
    expected = f"{base.scheme}://{base.netloc}"
    if ((required or origins) and origins != [expected]) or request.headers.get("sec-fetch-site") == "cross-site":
        raise api_error(403, "auth.origin")


def get_settings(request: Request) -> Settings:
    return cast(Settings, request.app.state.settings)


def get_db(request: Request) -> Database:
    return cast(Database, request.app.state.db)


def get_template_service(request: Request) -> TemplateService:
    return cast(TemplateService, request.app.state.template_service)


def get_deploy_service(request: Request) -> DeploymentService:
    return cast(DeploymentService, request.app.state.deploy_service)


def get_component_sync(request: Request) -> ComponentSyncFacade:
    return cast(ComponentSyncFacade, request.app.state.component_sync)


def get_provider_service(request: Request) -> ProviderModelsService:
    return cast(ProviderModelsService, request.app.state.provider_service)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def render(name: str, **context: Any) -> HTMLResponse:
    return HTMLResponse(TEMPLATES.get_template(name).render(prefix=PREFIX, **context))


def session_csrf_token(request: Request, session_row: Mapping[str, Any]) -> str:
    """Return the stable CSRF token for ``session_row`` without writing on GET.

    If a legacy pre-v3.0 session row still holds a random CSRF hash, it is
    upgraded once in-place so all open tabs immediately converge on the stable
    derived token.
    """
    settings = request.app.state.settings
    sid_hash = str(session_row["id_hash"])
    csrf = derive_csrf_token(sid_hash, settings.token_pepper)
    expected_hash = token_hash(csrf, settings.token_pepper)
    stored_hash = str(session_row["csrf_hash"])
    if not hmac.compare_digest(stored_hash, expected_hash):
        request.app.state.db.ensure_session_csrf_hash(sid_hash, expected_hash)
    return csrf


def require_session(request: Request) -> AuthSession:
    raw = request.cookies.get(COOKIE_NAME, "")
    if not raw:
        raise api_error(401, "auth.required")
    settings = request.app.state.settings
    hashed = token_hash(raw, settings.token_pepper)
    row = request.app.state.db.session(hashed)
    if not row:
        raise api_error(401, "auth.expired")
    return AuthSession(id_hash=hashed, csrf_hash=str(row["csrf_hash"]))


def require_csrf(
    request: Request,
    session: AuthSession = Depends(require_session),
    x_csrf_token: str | None = Header(default=None),
) -> AuthSession:
    check_origin(request)
    if not x_csrf_token or len(request.headers.getlist("x-csrf-token")) != 1:
        raise api_error(403, "auth.csrf")
    settings = request.app.state.settings
    supplied = token_hash(x_csrf_token, settings.token_pepper)
    if not hmac.compare_digest(supplied, session.csrf_hash):
        raise api_error(403, "auth.csrf")
    return session


def require_install_session(request: Request, deployment_id: str) -> dict[str, Any]:
    authorization = request.headers.get("Authorization", "")
    if len(request.headers.getlist("authorization")) != 1 or not authorization.startswith("Bearer "):
        raise api_error(401, "install.required")
    raw = authorization[7:]
    settings = request.app.state.settings
    hashed = token_hash(raw, settings.token_pepper)
    row = request.app.state.db.install_session(deployment_id, hashed)
    if not row:
        raise api_error(401, "install.expired")
    return dict(row)
