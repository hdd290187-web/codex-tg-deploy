"""An ephemeral Deployment Center with an explicit, offline-only route allowlist."""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from codex_tg import __version__
from codex_tg.app import Gateway
from codex_tg.config import Config
from codex_tg.i18n import locale_scope, normalize_locale

from ..app import create_app
from ..config import Settings
from .engine import DemoEngine, LocalTelegram

DIR = Path(__file__).resolve().parent
PUBLIC = {"/", "/demo.css", "/demo.js", "/mark.svg", "/api/status", "/report.txt", "/api/run", "/api/stop"}
RENDER = Environment(loader=FileSystemLoader(DIR), autoescape=True, undefined=StrictUndefined)


def local_settings(root: Path, origin: str) -> Settings:
    # Sign the real template cache with an ephemeral key, never consult a host key directory.
    signing = Ed25519PrivateKey.generate()
    private, public = root / "template-test.pem", root / "template-test.pub"
    private.write_bytes(signing.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
    private.chmod(0o600)
    public.write_bytes(signing.public_key().public_bytes(serialization.Encoding.PEM,
                                                       serialization.PublicFormat.SubjectPublicKeyInfo))
    return Settings(password_hash="disabled", master_key=secrets.token_bytes(32), token_pepper=secrets.token_bytes(32),
                    public_base_url=origin + "/codex-deploy", database_path=root / "center.db",
                    release_dir=root / "releases", installer_template=root / "disabled.sh",
                    signing_public_key_path=root / "disabled.pub", config_signing_private_key_path=private,
                    config_public_key_path=public, secure_cookie=False)


def local_gateway(root: Path) -> tuple[Gateway, DemoEngine, LocalTelegram]:
    repo = root / "sample"
    repo.mkdir(mode=0o700)
    engine = DemoEngine(repo)
    telegram = LocalTelegram(repo)
    cfg = Config(telegram_token=secrets.token_urlsafe(24), allowed_user_id=1, allowed_chat_id=1,
                 model="demo", reasoning_effort="low", plan_reasoning_effort="low",
                 release_base_url="", release_public_key_path=root / "unused.pub",
                 database_path=root / "data" / "gateway.db", upload_dir=root / "uploads", log_dir=root / "logs",
                 health_port=0, version=__version__, max_upload_bytes=1, upload_retention_days=1,
                 environment_file=root / "unused.env", config_public_key_path=root / "unused-config.pub", workspace_root=repo)
    gateway = Gateway(cfg, engines=[engine], telegram=telegram, default_cwd=str(repo), seed_from_environment=False,
                      board_min_edit_interval=0.05, board_heartbeat_interval=0)
    # Mask the parent directory before the progress formatter truncates long paths.
    gateway.sanitizer.add_secret(str(root))
    gateway.credentials.save("codex", "https://demo.invalid/v1", secrets.token_urlsafe(20))

    async def deliver(path: Path, task_id: int) -> None:
        # Exercise the same scanner, immutable file store, delivery state and receipt checks
        # as an agent file. No background loop or external transport runs in this demo.
        file_id = await asyncio.to_thread(gateway.delivery.artifacts.register, path, 1, task_id, workspace_key="dm:1")
        pending = await gateway.storage.artifacts.aclaim_artifact(1)
        if not pending or pending["id"] != file_id:
            raise RuntimeError("Demo artifact was not queued")
        await gateway.delivery.deliver_artifact(pending)
        if hashlib.sha256(telegram.report).hexdigest() != pending["sha256"]:
            raise RuntimeError("Demo receipt mismatch")

    engine.deliver = deliver
    return gateway, engine, telegram


def demo_app(root: Path, port: int, stop: asyncio.Event) -> FastAPI:
    """Create one demo workspace in a *new*, private temporary directory."""
    origin = f"http://127.0.0.1:{port}"
    app = create_app(local_settings(root, origin))
    csrf = secrets.token_urlsafe(32)
    started = False
    submission_locale = ""
    run_lock = asyncio.Lock()
    center_lifespan = app.router.lifespan_context
    catalogs = {locale: json.loads((DIR / f"{locale}.json").read_text(encoding="utf-8")) for locale in ("en", "zh-CN")}

    @asynccontextmanager
    async def lifespan(center: FastAPI) -> AsyncIterator[None]:
        async with center_lifespan(center):
            gateway, engine, telegram = local_gateway(root)
            center.state.gateway = gateway
            center.state.engine = engine
            center.state.telegram = telegram
            try:
                await engine.start()
                yield
            finally:
                await gateway.close()

    app.router.lifespan_context = lifespan

    @app.middleware("http")
    async def demo_boundary(request: Request, call_next: Any) -> Response:
        # A loopback bind alone is not sufficient protection from DNS rebinding or cross-site form posts.
        if request.headers.getlist("host") != [origin[7:]]:
            return Response(status_code=400)
        if request.scope["path"] not in PUBLIC:
            return Response(status_code=404)
        if request.method != "GET":
            if request.method != "POST" or request.url.path not in {"/api/run", "/api/stop"}:
                return Response(status_code=405)
            if (request.headers.get("origin") != origin or
                    not secrets.compare_digest(request.headers.get("x-demo-token", "").encode(), csrf.encode())):
                return Response(status_code=403)
            if request.headers.get("content-length", "0") != "0" or "transfer-encoding" in request.headers:
                return Response(status_code=413)
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
            "frame-ancestors 'none'; form-action 'none'; base-uri 'none'"
        )
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request, lang: str = "") -> str:
        locale = normalize_locale(lang or request.cookies.get("demo_lang") or request.headers.get("accept-language", "").split(",")[0])
        return RENDER.get_template("index.html").render(
            tr=catalogs[locale], locale=locale, csrf=csrf, version=__version__,
            manifest=app.state.template_service.get_cached_snapshot().version,
        )

    @app.get("/demo.css")
    @app.get("/demo.js")
    @app.get("/mark.svg")
    async def asset(request: Request) -> Response:
        filename = request.url.path[1:]
        mime = {"demo.js": "text/javascript", "demo.css": "text/css", "mark.svg": "image/svg+xml"}[filename]
        folder = DIR.parent / "static" if filename == "mark.svg" else DIR
        return Response((folder / filename).read_bytes(), media_type=mime)

    @app.post("/api/run", status_code=202)
    async def submit(lang: str = "en") -> dict[str, bool]:
        nonlocal started, submission_locale
        if lang not in catalogs:
            raise HTTPException(400, "invalid_locale")
        async with run_lock:
            if started:
                raise HTTPException(409, "already_submitted")
            gateway: Gateway = app.state.gateway
            submission_locale = lang
            app.state.engine.messages = catalogs[lang]
            # A fixed source identity also protects against retries after the queue commit.
            with locale_scope(lang):
                await gateway.handle_message({
                    "from": {"id": 1, "language_code": lang}, "chat": {"id": 1, "type": "private"},
                    "text": catalogs[lang]["prompt"], "message_id": 1, "_inbox_update_id": 1,
                })
            if not await gateway.storage.tasks.alast_task():
                raise HTTPException(503, "submission_failed")
            started = True
        return {"accepted": True}

    @app.get("/api/status")
    async def status() -> dict[str, Any]:
        engine: DemoEngine = app.state.engine
        tg: LocalTelegram = app.state.telegram
        row = await app.state.gateway.storage.tasks.alast_task()
        state = row["status"] if row else "IDLE"
        settled = app.state.gateway.scheduler.active_count() == 0
        ready = state == "DONE" and settled and bool(tg.report)
        return {
            "state": state, "number": row["thread_task_number"] if row else None, "stage": engine.stage,
            "submission_locale": submission_locale,
            "prompt": catalogs[submission_locale]["prompt"] if submission_locale else "",
            "card": tg.card, "edits": tg.edits, "messages": tg.sent[-3:], "diff": engine.patch,
            "settled": settled, "reply": tg.sent[-1] if ready and tg.sent else "",
            "before": vars(engine.before) if engine.before else None, "after": vars(engine.after) if engine.after else None,
            "sha256": hashlib.sha256(tg.report).hexdigest() if ready else "",
        }

    @app.get("/report.txt")
    async def report() -> Response:
        if not (await status())["sha256"]:
            raise HTTPException(404, "no_report")
        return Response(app.state.telegram.report, media_type="text/plain",
                        headers={"Content-Disposition": 'attachment; filename="codex-tg-demo.txt"'})

    @app.post("/api/stop")
    async def shutdown() -> dict[str, bool]:
        stop.set()
        return {"stopping": True}

    return app
