"""Fallback static releases route for local dev and non-Nginx testing.

In production, Nginx serves ``/codex-deploy/releases/`` directly via ``alias``
and ``sendfile on``, completely bypassing Uvicorn.
"""
from __future__ import annotations

from pathlib import PurePosixPath

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from ..config import PREFIX

router = APIRouter()


@router.get(f"{PREFIX}/releases/{{asset_path:path}}")
async def serve_release_asset(request: Request, asset_path: str) -> FileResponse:
    if not asset_path or "\\" in asset_path or "\x00" in asset_path:
        raise HTTPException(status_code=404, detail="Not Found")

    rel = PurePosixPath(asset_path)
    if rel.is_absolute() or not rel.parts:
        raise HTTPException(status_code=404, detail="Not Found")
    for part in rel.parts:
        if part in {"", ".", ".."} or part.startswith("."):
            raise HTTPException(status_code=404, detail="Not Found")

    release_root = request.app.state.settings.release_dir.resolve()
    target = (release_root / rel.as_posix()).resolve()
    if release_root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="Not Found")

    return FileResponse(target, headers={"Cache-Control": "public, max-age=60"})
