"""Configuration template management and cached signed snapshot delivery routes."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from ..config import PREFIX
from ..deps import (
    COOKIE_NAME,
    AuthSession,
    CenterRoute,
    api_error,
    get_db,
    get_settings,
    get_template_service,
    render,
    require_csrf,
    require_session,
    session_csrf_token,
)
from ..i18n import t
from ..security import token_hash
from ..services.template_service import (
    CONFIG_TEMPLATE_MAX_BYTES,
    ConfigTemplateBody,
    SignedTemplateSnapshot,
    template_issues,
)

router = APIRouter(route_class=CenterRoute)


class ValidateTemplateBody(BaseModel):
    engine: str
    content: str = Field(max_length=CONFIG_TEMPLATE_MAX_BYTES)


@router.get(f"{PREFIX}/config", response_class=HTMLResponse)
async def config_page(request: Request) -> Response:
    settings = get_settings(request)
    raw = request.cookies.get(COOKIE_NAME, "")
    row = get_db(request).session(token_hash(raw, settings.token_pepper)) if raw else None
    if not row:
        return render("login.html", request=request, insecure=not settings.secure_cookie)
    csrf = session_csrf_token(request, dict(row))
    latest_version = request.app.state.deploy_service.display_gateway_version()
    components_status = request.app.state.component_sync.get_status()
    return render(
        "config.html",
        request=request,
        csrf=csrf,
        insecure=not settings.secure_cookie,
        latest_version=latest_version,
        components_status=components_status,
    )


def _public_snapshot(request: Request) -> SignedTemplateSnapshot:
    service = get_template_service(request)
    if service.review_required:
        raise api_error(409, "config.invalidGeneric")
    return service.get_cached_snapshot()


@router.get(f"{PREFIX}/config-templates/latest.json")
async def config_template_manifest(request: Request) -> Response:
    snapshot = _public_snapshot(request)
    return Response(
        snapshot.manifest_bytes,
        media_type="application/json",
        headers={
            "Cache-Control": "no-store",
            "ETag": f'"{snapshot.manifest_sha256}"',
            "X-Template-Version": snapshot.version,
        },
    )


@router.get(f"{PREFIX}/config-templates/latest.json.sig")
async def config_template_signature(request: Request) -> Response:
    snapshot = _public_snapshot(request)
    return Response(
        snapshot.signature_bytes,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "ETag": f'"{snapshot.manifest_sha256}"',
            "X-Template-Version": snapshot.version,
        },
    )


@router.get(f"{PREFIX}/config-templates/latest.envelope.json")
async def config_template_envelope(request: Request) -> Response:
    snapshot = _public_snapshot(request)
    return Response(
        snapshot.envelope_bytes,
        media_type="application/json",
        headers={
            "Cache-Control": "no-store",
            "ETag": f'"{snapshot.manifest_sha256}"',
            "X-Template-Version": snapshot.version,
        },
    )


@router.get(f"{PREFIX}/api/config/defaults")
async def config_defaults_view(
    request: Request,
    _session: AuthSession = Depends(require_session),
) -> dict[str, Any]:
    return get_template_service(request).get_effective_defaults()


@router.get(f"{PREFIX}/api/config/templates")
async def config_templates(
    request: Request,
    _session: AuthSession = Depends(require_session),
) -> dict[str, Any]:
    svc = get_template_service(request)
    templates = svc.list_templates()
    effective = svc.get_effective_defaults()
    return {
        "codex": templates["codex"],
        "claude": templates["claude"],
        "legacy_archive": svc.list_legacy_archive(),
        "review_required": effective["review_required"],
        "manifest_version": effective["manifest_version"],
        "managed_fields": effective["managed_fields"],
        "baseline": {
            "codex": effective["codex"]["baseline_version"],
            "claude": effective["claude"]["baseline_version"],
        },
    }


@router.get(f"{PREFIX}/api/config/templates/default/{{engine}}")
async def config_template_official_default(
    engine: str,
    request: Request,
    _session: AuthSession = Depends(require_session),
) -> dict[str, Any]:
    try:
        return get_template_service(request).get_official_default(engine)
    except KeyError:
        raise api_error(404, "error.notFound") from None


@router.get(f"{PREFIX}/api/config/templates/legacy/{{engine}}/{{archive_id}}")
async def config_template_legacy_detail(
    engine: str,
    archive_id: int,
    request: Request,
    _session: AuthSession = Depends(require_session),
) -> dict[str, Any]:
    if engine not in {"codex", "claude"}:
        raise api_error(404, "error.notFound")
    item = get_template_service(request).get_legacy_template(engine, archive_id)
    if not item:
        raise api_error(404, "error.notFound")
    return item


@router.get(f"{PREFIX}/api/config/templates/{{engine}}/{{version}}")
async def config_template_detail(
    engine: str,
    version: int,
    request: Request,
    _session: AuthSession = Depends(require_session),
) -> dict[str, Any]:
    if engine not in {"codex", "claude"}:
        raise api_error(404, "error.notFound")
    item = get_template_service(request).get_template(engine, version)
    if not item:
        raise api_error(404, "error.notFound")
    return item


@router.post(f"{PREFIX}/api/config/templates/validate")
async def validate_config_template(
    body: ValidateTemplateBody,
    _session: AuthSession = Depends(require_csrf),
) -> dict[str, Any]:
    issues = template_issues(body.engine, body.content)
    if not issues:
        return {"valid": True, "errors": []}
    return {"valid": False, "errors": [t(e["code"], **e["params"]) for e in issues], "issues": issues}


@router.post(f"{PREFIX}/api/config/templates")
async def save_config_template(
    request: Request,
    body: ConfigTemplateBody,
    _session: AuthSession = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return get_template_service(request).save_template(
            body.engine,
            body.content,
            note=body.note,
        )
    except ValueError:
        issues = template_issues(body.engine, body.content)
        if issues:
            raise api_error(422, issues[0]["code"], **issues[0]["params"]) from None
        raise api_error(422, "config.invalidGeneric") from None
    except (OSError, RuntimeError):
        raise api_error(503, "config.saveFailed") from None


@router.post(f"{PREFIX}/api/config/templates/{{engine}}/{{version}}/rollback")
async def rollback_config_template(
    request: Request,
    engine: str,
    version: int,
    _session: AuthSession = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return get_template_service(request).rollback_template(engine, version)
    except KeyError:
        raise api_error(404, "error.notFound") from None
    except ValueError:
        raise api_error(422, "config.invalidGeneric", version=version) from None
    except (OSError, RuntimeError):
        raise api_error(503, "config.saveFailed") from None
