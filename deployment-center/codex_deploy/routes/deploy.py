"""Telegram binding, deployment orchestration, and installer callback routes."""
from __future__ import annotations

import hmac
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..config import PREFIX
from ..deps import (
    AuthSession,
    CenterRoute,
    api_error,
    get_deploy_service,
    get_provider_service,
    require_csrf,
    require_install_session,
    require_session,
)
from ..security import random_token, redact, token_hash
from ..services.deploy_service import (
    ClaimMetadata,
    DeploymentRequest,
    DeployServiceError,
    FinishUpdate,
    ProgressUpdate,
)
from ..services.provider_service import ProviderModelsRequest, ProviderServiceError
from ..telegram import BOT_TOKEN_RE, TelegramAPI, TelegramError

router = APIRouter(route_class=CenterRoute)


class TelegramBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot_token: str = Field(min_length=20, max_length=256, repr=False)

    @field_validator("bot_token")
    @classmethod
    def valid_token(cls, value: str) -> str:
        cleaned = value.strip()
        if not BOT_TOKEN_RE.fullmatch(cleaned):
            raise ValueError("telegram.invalid_bot")
        return cleaned


class WebhookConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot_id: int = Field(gt=0, lt=2**53, strict=True)
    confirmation_token: str = Field(min_length=1, max_length=128, repr=False)


def _confirmation_hash(session: AuthSession, bot_id: int, value: str, pepper: bytes) -> str:
    return token_hash(f"webhook:v1:{session.id_hash}:{bot_id}:{value}", pepper)


def _start_fields(username: str, challenge: str) -> dict[str, str]:
    return {"start_command": f"/start {challenge}", "start_url": f"https://t.me/{username}?start={challenge}"}


def _bot(row: Any) -> dict[str, Any]:
    return {"id": row["bot_id"], "username": row["username"], "name": row["display_name"]}


def _telegram_failure(exc: TelegramError) -> HTTPException:
    if str(exc) == "telegram.invalid_bot":
        return api_error(400, "telegram.invalid_bot")
    return api_error(502, "telegram.unavailable")


@router.post(f"{PREFIX}/api/telegram/verify")
async def verify_telegram(
    request: Request,
    body: TelegramBody,
    session: AuthSession = Depends(require_csrf),
) -> dict[str, Any]:
    state = request.app.state
    api = TelegramAPI(body.bot_token, state.http)
    try:
        bot, offset, active = await api.prepare_binding()
    except TelegramError as exc:
        raise _telegram_failure(exc) from None
    bot_id, username = int(bot["id"]), str(bot["username"])
    now = int(time.time())
    expires = now + min(120, state.settings.deployment_seconds) if active else now + state.settings.deployment_seconds
    secret = {"bot_token": body.bot_token}
    result: dict[str, Any] = {
        "ok": True, "webhook_active": active, "webhook_removed": False, "confirmation_required": active,
        "bot": {"id": bot_id, "username": username, "name": str(bot.get("first_name", username))},
    }
    digest = None
    if active:
        approval = random_token()
        digest = _confirmation_hash(session, bot_id, approval, state.settings.token_pepper)
        secret["webhook_digest"] = api.webhook_digest
        result.update(confirmation_token=approval, confirmation_expires_at=expires)
    else:
        secret["challenge"] = random_token(24)
        result.update(_start_fields(username, secret["challenge"]))
    if not state.db.put_binding({
        "session_hash": session.id_hash,
        "token_encrypted": state.box.seal(secret, purpose=f"telegram:{session.id_hash}"),
        "bot_id": bot_id, "username": username, "display_name": result["bot"]["name"],
        "update_offset": offset, "expires_at": expires,
        "confirmation_hash": digest, "confirmation_expires_at": expires if active else None,
    }):
        raise api_error(401, "auth.expired")
    return result


@router.post(f"{PREFIX}/api/telegram/confirm-webhook")
async def confirm_webhook(
    request: Request,
    body: WebhookConfirmation,
    session: AuthSession = Depends(require_csrf),
) -> dict[str, Any]:
    state = request.app.state
    row = state.db.binding(session.id_hash)
    digest = _confirmation_hash(session, body.bot_id, body.confirmation_token, state.settings.token_pepper)
    if (not row or row["bot_id"] != body.bot_id or not row["confirmation_hash"]
            or not hmac.compare_digest(row["confirmation_hash"], digest)
            or row["confirmation_expires_at"] <= int(time.time())):
        raise api_error(409, "telegram.confirmation_invalid")
    purpose = f"telegram:{session.id_hash}"
    encrypted = row["token_encrypted"]
    secret = state.box.open(encrypted, purpose=purpose)
    if not state.db.consume_webhook_confirmation(session.id_hash, body.bot_id, digest, encrypted):
        raise api_error(409, "telegram.confirmation_invalid")
    api = TelegramAPI(secret["bot_token"], state.http)
    try:
        # Spend before I/O even if inspection fails, then recheck after the await.
        # Telegram offers no conditional delete. Never retry an ambiguous call.
        bot, _, active = await api.prepare_binding()
        current = state.db.binding(session.id_hash)
        if (not current or current["token_encrypted"] != encrypted or not state.db.session(session.id_hash)
                or row["confirmation_expires_at"] <= int(time.time())):
            raise api_error(409, "telegram.confirmation_invalid")
        if (not active or bot["id"] != body.bot_id or bot["username"] != row["username"]
                or not api.webhook_digest or not hmac.compare_digest(api.webhook_digest, secret["webhook_digest"])):
            raise api_error(409, "telegram.webhook_changed")
        await api.remove_webhook()
    except TelegramError as exc:
        raise _telegram_failure(exc) from None
    challenge = random_token(24)
    activated = state.box.seal({"bot_token": secret["bot_token"], "challenge": challenge}, purpose=purpose)
    if not state.db.activate_binding(
        session.id_hash, encrypted, activated, int(time.time()) + state.settings.deployment_seconds,
    ):
        raise api_error(409, "telegram.binding_required")
    return {
        "ok": True, "bot": _bot(row), "webhook_active": False, "webhook_removed": True,
        "confirmation_required": False, **_start_fields(row["username"], challenge),
    }


def _binding_status(request: Request, session: AuthSession) -> dict[str, Any]:
    row = request.app.state.db.binding(session.id_hash)
    if not row:
        return {"verified": False, "bound": False}
    pending = row["confirmation_expires_at"] is not None
    result: dict[str, Any] = {
        "verified": True, "bound": row["user_id"] is not None, "bot": _bot(row),
        "user_id": row["user_id"], "chat_id": row["chat_id"], "confirmation_required": pending,
    }
    if not pending and not result["bound"]:
        secret = request.app.state.box.open(row["token_encrypted"], purpose=f"telegram:{session.id_hash}")
        if secret.get("challenge"):
            result.update(_start_fields(row["username"], secret["challenge"]))
    return result


@router.get(f"{PREFIX}/api/telegram/bind")
async def binding_status(request: Request, session: AuthSession = Depends(require_session)) -> dict[str, Any]:
    return _binding_status(request, session)


@router.post(f"{PREFIX}/api/telegram/bind")
async def bind_telegram(request: Request, session: AuthSession = Depends(require_csrf)) -> dict[str, Any]:
    state = request.app.state
    row = state.db.binding(session.id_hash)
    if not row or row["user_id"] is not None:
        return _binding_status(request, session)
    if row["confirmation_expires_at"] is not None:
        raise api_error(409, "telegram.confirmation_invalid")
    purpose = f"telegram:{session.id_hash}"
    encrypted = row["token_encrypted"]
    secret = state.box.open(encrypted, purpose=purpose)
    if not secret.get("challenge"):
        raise api_error(409, "telegram.binding_required")
    api = TelegramAPI(secret["bot_token"], state.http)
    api.username = row["username"]
    try:
        offset, user_id, chat_id = await api.poll_start(row["update_offset"], secret["challenge"])
    except TelegramError as exc:
        raise _telegram_failure(exc) from None
    replacement = encrypted
    if user_id is not None:
        if user_id <= 0 or user_id != chat_id:
            raise api_error(409, "telegram.binding_required")
        replacement = state.box.seal({"bot_token": secret["bot_token"]}, purpose=purpose)
    if not state.db.update_binding_poll(session.id_hash, encrypted, offset, user_id, chat_id, replacement):
        raise api_error(409, "telegram.binding_required")
    return _binding_status(request, session)


@router.post(f"{PREFIX}/api/provider/models")
async def fetch_provider_models(
    request: Request,
    body: ProviderModelsRequest,
    _session: AuthSession = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return await get_provider_service(request).fetch_models(body)
    except ProviderServiceError as exc:
        raise api_error(exc.status_code, exc.detail) from None


@router.post(f"{PREFIX}/api/deployments")
async def create_deployment(
    request: Request,
    body: DeploymentRequest,
    session: AuthSession = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return get_deploy_service(request).create_deployment(session.id_hash, body)
    except DeployServiceError as exc:
        raise api_error(exc.status_code, exc.detail) from None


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
        raise api_error(exc.status_code, exc.detail) from None


@router.get(f"{PREFIX}/i/{{raw_token}}", response_class=PlainTextResponse)
async def installer(request: Request, raw_token: str) -> PlainTextResponse:
    try:
        script = get_deploy_service(request).render_installer(raw_token)
    except DeployServiceError as exc:
        raise api_error(exc.status_code, exc.detail) from None
    return PlainTextResponse(script, media_type="text/x-shellscript")


@router.get(f"{PREFIX}/migrate-v3.sh", response_class=PlainTextResponse)
async def migrate_v3_script(request: Request) -> PlainTextResponse:
    try:
        script = get_deploy_service(request).render_migrate_script()
    except DeployServiceError as exc:
        raise api_error(exc.status_code, exc.detail) from None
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
        raise api_error(exc.status_code, exc.detail) from None


@router.post(f"{PREFIX}/api/install/{{deployment_id}}/progress")
async def install_progress(
    request: Request,
    deployment_id: str,
    body: ProgressUpdate,
) -> dict[str, bool]:
    auth = require_install_session(request, deployment_id)
    try:
        get_deploy_service(request).record_progress(
            deployment_id, auth["install_session_hash"], body.stage, redact(body.detail, request.headers["authorization"][7:]),
        )
    except DeployServiceError as exc:
        raise api_error(exc.status_code, exc.detail) from None
    return {"ok": True}


@router.post(f"{PREFIX}/api/install/{{deployment_id}}/finish")
async def install_finish(
    request: Request,
    deployment_id: str,
    body: FinishUpdate,
) -> dict[str, bool]:
    auth = require_install_session(request, deployment_id)
    try:
        get_deploy_service(request).finish_deployment(
            deployment_id, auth["install_session_hash"], body.success, redact(body.error or "", request.headers["authorization"][7:]),
        )
    except DeployServiceError as exc:
        raise api_error(exc.status_code, exc.detail) from None
    return {"ok": True}
