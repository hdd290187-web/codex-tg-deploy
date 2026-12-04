"""Authentication, home page, and health check routes."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from ..config import CLAUDE_EFFORTS, MODEL_EFFORTS, PLAN_EFFORTS, PREFIX
from ..deps import COOKIE_NAME, AuthSession, client_ip, render, require_csrf, session_csrf_token
from ..security import derive_csrf_token, random_token, token_hash, verify_password

router = APIRouter()


class LoginBody(BaseModel):
    password: str = Field(min_length=1, max_length=256)


@router.get(f"{PREFIX}/", response_class=HTMLResponse)
async def home(request: Request) -> Response:
    settings = request.app.state.settings
    raw = request.cookies.get(COOKIE_NAME, "")
    row = request.app.state.db.session(token_hash(raw, settings.token_pepper)) if raw else None
    if not row:
        return render("login.html", insecure=not settings.secure_cookie)
    csrf = session_csrf_token(request, dict(row))
    latest_version = request.app.state.deploy_service.display_gateway_version()
    recent = request.app.state.deploy_service.list_recent_deployments()
    components_status = request.app.state.component_sync.get_status()
    template_defaults = request.app.state.template_service.get_effective_defaults()
    return render(
        "index.html",
        csrf=csrf,
        insecure=not settings.secure_cookie,
        public_base_url=settings.public_base_url,
        latest_version=latest_version,
        efforts=MODEL_EFFORTS,
        plan_efforts=PLAN_EFFORTS,
        claude_efforts=CLAUDE_EFFORTS,
        recent=recent,
        components_status=components_status,
        template_defaults=template_defaults,
    )


@router.get(f"{PREFIX}")
async def home_redirect() -> RedirectResponse:
    return RedirectResponse(f"{PREFIX}/", status_code=308)


@router.post(f"{PREFIX}/api/login")
async def login(request: Request, body: LoginBody) -> Response:
    settings = request.app.state.settings
    origin = request.headers.get("Origin")
    parsed_base = urlsplit(settings.public_base_url)
    expected_origin = f"{parsed_base.scheme}://{parsed_base.netloc}"
    if origin and origin != expected_origin:
        raise HTTPException(status_code=403, detail="来源校验失败")
    ip = client_ip(request)
    failures = request.app.state.db.failed_login_count(ip, int(time.time()) - 900)
    if failures >= 8:
        raise HTTPException(status_code=429, detail="登录失败次数过多，请稍后再试")
    if not verify_password(settings.password_hash, body.password):
        request.app.state.db.record_failed_login(ip)
        await asyncio.sleep(min(0.25 * (failures + 1), 2.0))
        raise HTTPException(status_code=401, detail="密码错误")

    request.app.state.db.clear_failed_logins(ip)
    sid = random_token()
    sid_hash = token_hash(sid, settings.token_pepper)
    csrf = derive_csrf_token(sid_hash, settings.token_pepper)
    request.app.state.db.create_session(
        sid_hash,
        token_hash(csrf, settings.token_pepper),
        ip,
        int(time.time()) + settings.session_seconds,
    )
    response = Response(content=json.dumps({"ok": True}), media_type="application/json")
    response.set_cookie(
        COOKIE_NAME,
        sid,
        max_age=settings.session_seconds,
        httponly=True,
        secure=settings.secure_cookie,
        samesite="strict",
        path=f"{PREFIX}/",
    )
    return response


@router.post(f"{PREFIX}/api/logout")
async def logout(
    request: Request,
    session: AuthSession = Depends(require_csrf),
) -> Response:
    request.app.state.db.delete_session(session.id_hash)
    response = Response(content=json.dumps({"ok": True}), media_type="application/json")
    response.delete_cookie(COOKIE_NAME, path=f"{PREFIX}/")
    return response


@router.get(f"{PREFIX}/health")
async def health(request: Request) -> dict[str, Any]:
    comp = request.app.state.component_sync.get_status()["current"]
    return {
        "status": "ok",
        "database": request.app.state.db.path.exists(),
        "schema_version": request.app.state.db.schema_version(),
        "release": request.app.state.deploy_service.latest_gateway_version(),
        "components_release": comp["release_id"],
        "components_signature_valid": comp["signature_valid"],
    }
