"""Public release files served when an external static server is not in use."""
from __future__ import annotations

import re

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse

from ..config import PREFIX
from ..deps import api_error

router = APIRouter()
_PUBLIC_ASSET = re.compile(
    r"(?:(?:latest|components)\.json(?:\.sig)?|codex-tg-[0-9]+(?:\.[0-9]+){2}\.(?:json(?:\.sig)?|tar\.gz)"
    r"|history/components-[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}\.json(?:\.sig)?)"
)


@router.get(f"{PREFIX}/releases/{{asset_path:path}}")
async def serve_release_asset(request: Request, asset_path: str) -> FileResponse:
    if not _PUBLIC_ASSET.fullmatch(asset_path):
        raise api_error(404, "error.notFound")
    root = request.app.state.settings.release_dir.resolve()
    target = root / asset_path
    if target.is_symlink() or target.parent.is_symlink() or not target.is_file() or target.resolve() != target:
        raise api_error(404, "error.notFound")
    return FileResponse(target, headers={"Cache-Control": "public, max-age=60"})
