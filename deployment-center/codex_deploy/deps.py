"""Shared FastAPI dependencies, template rendering, and multi-tab stable CSRF helpers."""
from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, cast

from fastapi import Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .config import PREFIX, Settings
from .db import Database
from .security import derive_csrf_token, token_hash
from .services.component_sync import ComponentSyncFacade
from .services.deploy_service import DeploymentService
from .services.provider_service import ProviderModelsService
from .services.template_service import TemplateService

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
        raise HTTPException(status_code=401, detail="未登录")
    settings = request.app.state.settings
    hashed = token_hash(raw, settings.token_pepper)
    row = request.app.state.db.session(hashed)
    if not row:
        raise HTTPException(status_code=401, detail="会话已过期")
    return AuthSession(id_hash=hashed, csrf_hash=str(row["csrf_hash"]))


def require_csrf(
    request: Request,
    session: AuthSession = Depends(require_session),
    x_csrf_token: str | None = Header(default=None),
) -> AuthSession:
    if not x_csrf_token:
        raise HTTPException(status_code=403, detail="CSRF 校验失败")
    settings = request.app.state.settings
    supplied = token_hash(x_csrf_token, settings.token_pepper)
    if not hmac.compare_digest(supplied, session.csrf_hash):
        raise HTTPException(status_code=403, detail="CSRF 校验失败")
    return session


def require_install_session(request: Request, deployment_id: str) -> dict[str, Any]:
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="installation session required")
    raw = authorization[7:]
    settings = request.app.state.settings
    hashed = token_hash(raw, settings.token_pepper)
    row = request.app.state.db.install_session(deployment_id, hashed)
    if not row:
        raise HTTPException(status_code=401, detail="installation session expired")
    return dict(row)
