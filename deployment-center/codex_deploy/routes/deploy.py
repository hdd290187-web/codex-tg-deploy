"""Telegram binding, deployment orchestration, and installer callback routes."""
from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, field_validator

from ..config import PREFIX
from ..deps import (
    AuthSession,
    get_deploy_service,
    get_provider_service,
    require_csrf,
    require_install_session,
    require_session,
)
from ..security import random_token, redact
from ..services.deploy_service import (
    BOT_TOKEN_RE,
    ClaimMetadata,
    DeploymentRequest,
    DeployServiceError,
    FinishUpdate,
    ProgressUpdate,
)
from ..services.provider_service import ProviderModelsRequest, ProviderServiceError
from ..telegram import TelegramAPI, TelegramError

router = APIRouter()


class TelegramBody(BaseModel):
    bot_token: str = Field(min_length=20, max_length=256)

    @field_validator("bot_token")
    @classmethod
    def valid_token(cls, value: str) -> str:
        cleaned = value.strip()
        if not BOT_TOKEN_RE.fullmatch(cleaned):
            raise ValueError("Telegram Bot Token 格式无效")
        return cleaned


@router.post(f"{PREFIX}/api/telegram/verify")
async def verify_telegram(
    request: Request,
    body: TelegramBody,
    session: AuthSession = Depends(require_csrf),
) -> dict[str, Any]:
    settings = request.app.state.settings
    challenge = random_token(24)
    api = TelegramAPI(body.bot_token, request.app.state.http)
    try:
        bot, offset, removed = await api.prepare_binding()
    except TelegramError as exc:
        raise HTTPException(status_code=400, detail=redact(str(exc), body.bot_token)) from exc
    username = str(bot.get("username", ""))
    if not username:
        raise HTTPException(status_code=400, detail="该 Bot 没有 username")
    request.app.state.db.put_binding(
        {
            "session_hash": session.id_hash,
            "token_encrypted": request.app.state.box.seal(
                {"bot_token": body.bot_token, "challenge": challenge},
                purpose=f"telegram:{session.id_hash}",
            ),
            "bot_id": int(bot["id"]),
            "username": username,
            "display_name": str(bot.get("first_name", username)),
            "update_offset": offset,
            "expires_at": int(time.time()) + settings.deployment_seconds,
        }
    )
    return {
        "ok": True,
        "bot": {"id": int(bot["id"]), "username": username, "name": bot.get("first_name", username)},
        "webhook_removed": removed,
        "start_command": "/start " + challenge,
        "start_url": f"https://t.me/{username}?start={challenge}",
    }


@router.get(f"{PREFIX}/api/telegram/bind")
async def bind_telegram(
    request: Request,
    session: AuthSession = Depends(require_session),
) -> dict[str, Any]:
    row = request.app.state.db.binding(session.id_hash)
    if not row:
        return {"verified": False, "bound": False}
    if row["user_id"] is not None:
        return {
            "verified": True,
            "bound": True,
            "bot": {"id": row["bot_id"], "username": row["username"], "name": row["display_name"]},
            "user_id": row["user_id"],
            "chat_id": row["chat_id"],
        }
    secret = request.app.state.box.open(row["token_encrypted"], purpose=f"telegram:{session.id_hash}")
    api = TelegramAPI(str(secret["bot_token"]), request.app.state.http)
    try:
        offset, user_id, chat_id = await api.poll_start(int(row["update_offset"]), str(secret.get("challenge", "")))
    except TelegramError as exc:
        raise HTTPException(status_code=409, detail=redact(str(exc), str(secret["bot_token"]))) from exc
    request.app.state.db.update_binding_poll(session.id_hash, offset, user_id, chat_id)
    challenge = str(secret.get("challenge", ""))
    return {
        "verified": True,
        "bound": user_id is not None,
        "start_command": "/start " + (challenge or "请重新验证"),
        "start_url": f"https://t.me/{row['username']}?start={challenge}" if challenge else "",
        "bot": {"id": row["bot_id"], "username": row["username"], "name": row["display_name"]},
        "user_id": user_id,
        "chat_id": chat_id,
    }


@router.post(f"{PREFIX}/api/provider/models")
async def fetch_provider_models(
    request: Request,
    body: ProviderModelsRequest,
    _session: AuthSession = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return await get_provider_service(request).fetch_models(body)
    except ProviderServiceError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=redact(exc.detail, body.api_key),
        ) from None


@router.post(f"{PREFIX}/api/deployments")
async def create_deployment(
    request: Request,
    body: DeploymentRequest,
    session: AuthSession = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return get_deploy_service(request).create_deployment(session.id_hash, body)
    except DeployServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None


@router.get(f"{PREFIX}/api/deployments")
async def list_deployments(
    request: Request,
    _session: AuthSession = Depends(require_session),
) -> dict[str, Any]:
    return {"deployments": get_deploy_service(request).list_recent_deployments(limit=20)}


@router.get(f"{PREFIX}/api/deployments/{{deployment_id}}")
async def deployment_status(
    request: Request,
    deployment_id: str,
    _session: AuthSession = Depends(require_session),
) -> dict[str, Any]:
    try:
        return get_deploy_service(request).get_deployment_status(deployment_id)
    except DeployServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None


@router.get(f"{PREFIX}/i/{{raw_token}}", response_class=PlainTextResponse)
async def installer(request: Request, raw_token: str) -> PlainTextResponse:
    try:
        script = get_deploy_service(request).render_installer(raw_token)
    except DeployServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    return PlainTextResponse(script, media_type="text/x-shellscript")


@router.get(f"{PREFIX}/migrate-v3.sh", response_class=PlainTextResponse)
async def migrate_v3_script(request: Request) -> PlainTextResponse:
    try:
        script = get_deploy_service(request).render_migrate_script()
    except DeployServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    return PlainTextResponse(
        script,
        media_type="text/x-shellscript",
        headers={"Cache-Control": "no-store"},
    )


@router.post(f"{PREFIX}/api/install/claim/{{raw_token}}")
async def claim(request: Request, raw_token: str, body: ClaimMetadata) -> dict[str, Any]:
    try:
        return get_deploy_service(request).claim_deployment(raw_token, body)
    except DeployServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None


@router.post(f"{PREFIX}/api/install/{{deployment_id}}/progress")
async def install_progress(
    request: Request,
    deployment_id: str,
    body: ProgressUpdate,
) -> dict[str, bool]:
    require_install_session(request, deployment_id)
    get_deploy_service(request).record_progress(deployment_id, body.stage, body.detail)
    return {"ok": True}


@router.post(f"{PREFIX}/api/install/{{deployment_id}}/finish")
async def install_finish(
    request: Request,
    deployment_id: str,
    body: FinishUpdate,
) -> dict[str, bool]:
    require_install_session(request, deployment_id)
    get_deploy_service(request).finish_deployment(deployment_id, body.success, body.error)
    return {"ok": True}
