"""Platform component auto-tracking status, manual check trigger, and rollback routes."""
from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ..config import PREFIX
from ..deps import AuthSession, CenterRoute, api_error, get_component_sync, require_csrf, require_session

router = APIRouter(route_class=CenterRoute)


class RollbackRequestBody(BaseModel):
    release_id: str = Field(min_length=1, max_length=128)


@router.get(f"{PREFIX}/api/components/status")
async def component_status(
    request: Request,
    _session: AuthSession = Depends(require_session),
) -> dict[str, Any]:
    return get_component_sync(request).get_status()


@router.get(f"{PREFIX}/api/components/history")
async def component_history(
    request: Request,
    _session: AuthSession = Depends(require_session),
) -> dict[str, Any]:
    return {"history": get_component_sync(request).list_history(limit=30)}


@router.post(f"{PREFIX}/api/components/check")
async def trigger_component_check(
    request: Request,
    _session: AuthSession = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        job = get_component_sync(request).request_check(requested_by="web")
    except OSError:
        raise api_error(503, "component.triggerFailed") from None
    except sqlite3.Error:
        raise api_error(503, "component.requestUnknown") from None
    return {"ok": True, "job": job}


@router.post(f"{PREFIX}/api/components/rollback")
async def trigger_component_rollback(
    request: Request,
    body: RollbackRequestBody,
    _session: AuthSession = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        job = get_component_sync(request).request_rollback(body.release_id, requested_by="web")
    except OSError:
        raise api_error(503, "component.triggerFailed") from None
    except sqlite3.Error:
        raise api_error(503, "component.requestUnknown") from None
    except KeyError:
        raise api_error(404, "error.notFound") from None
    except ValueError:
        raise api_error(400, "error.conflict") from None
    return {"ok": True, "job": job}


@router.get(f"{PREFIX}/api/components/jobs/{{job_id}}")
async def component_job_detail(
    request: Request,
    job_id: str,
    _session: AuthSession = Depends(require_session),
) -> dict[str, Any]:
    job = get_component_sync(request).get_job(job_id)
    if job is None:
        raise api_error(404, "error.notFound")
    return job
