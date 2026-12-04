"""Bootstrap, credential seeding, default engine wiring, and upload attachment helpers."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Config
from .credentials import Credentials
from .engine.claude import ClaudeEngine, ClaudeEngineConfig
from .engine.codex import CodexEngine, CodexEngineConfig
from .engine.protocol import AgentEngine
from .storage import UnifiedStorage
from .storage.goals import GoalStore
from .telegram import TelegramError, clean_filename

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10 compatibility
    import tomli as tomllib


def default_codex_home() -> Path:
    env_home = os.getenv("CODEX_HOME", "").strip()
    if env_home:
        return Path(env_home)
    return Path("/root/.codex") if os.name == "posix" else (Path.home() / ".codex")


def recover_codex_base_url() -> str | None:
    env_url = os.getenv("CODEX_TG_BASE_URL", "").strip()
    if env_url:
        return env_url
    try:
        raw = (default_codex_home() / "config.toml").read_text(encoding="utf-8")
        parsed = tomllib.loads(raw)
        providers = parsed.get("model_providers")
        if isinstance(providers, dict):
            relay = providers.get("codex_tg")
            if isinstance(relay, dict) and isinstance(relay.get("base_url"), str):
                return relay["base_url"].strip() or None
    except (OSError, ValueError):
        pass
    return None


def seed_initial_credentials(config: Config, credentials: Credentials) -> None:
    env_seeds: dict[str, tuple[str | None, str | None, str]] = {
        "codex": (
            recover_codex_base_url(),
            os.getenv("CODEX_TG_API_KEY", "").strip() or None,
            "api_key",
        ),
        "claude": (
            config.claude_base_url,
            config.claude_api_key,
            "bearer" if os.getenv("ANTHROPIC_AUTH_TOKEN", "").strip() else "api_key",
        ),
    }
    for engine_id, (base_url, api_key, auth) in env_seeds.items():
        if not credentials.current_ref(engine_id) and api_key:
            credentials.save(engine_id, base_url or "", api_key, auth)


def build_default_engines(
    config: Config,
    credentials: Credentials,
    goal_store: GoalStore,
    *,
    default_cwd: str,
) -> tuple[AgentEngine, ...]:
    codex_ep = credentials.get("codex")
    claude_ep = credentials.get("claude")
    codex = CodexEngine(
        CodexEngineConfig(
            default_model=config.model,
            default_effort=config.reasoning_effort,
            plan_reasoning_effort=config.plan_reasoning_effort,
            endpoint_base_url=str(codex_ep["base_url"]) if codex_ep.get("base_url") else None,
            endpoint_api_key=str(codex_ep["api_key"]) if codex_ep.get("api_key") else None,
            codex_home=default_codex_home(),
            default_cwd=default_cwd,
        ),
        goal_store=goal_store,
    )
    claude = ClaudeEngine(
        ClaudeEngineConfig(
            data_dir=config.database_path.parent / "claude",
            default_model=config.claude_model,
            default_effort=config.claude_effort,
            endpoint_base_url=str(claude_ep["base_url"]) if claude_ep.get("base_url") else None,
            endpoint_api_key=str(claude_ep["api_key"]) if claude_ep.get("api_key") else None,
            endpoint_auth=str(claude_ep.get("auth") or "api_key"),
        ),
        goal_store=goal_store,
    )
    return (codex, claude)


def cleanup_expired_uploads(
    config: Config, storage: UnifiedStorage, now: float | None = None
) -> int:
    cutoff = (now or time.time()) - config.upload_retention_days * 86400
    if not config.upload_dir.exists():
        return 0
    protected: set[str] = set()
    with storage.db.connect() as conn:
        for row in conn.execute(
            "SELECT attachments_json FROM tasks WHERE status IN ('QUEUED', 'RUNNING', 'STOPPING')"
        ):
            for item in json.loads(str(row[0] or "[]")):
                if isinstance(item, dict) and item.get("path"):
                    protected.add(str(Path(str(item["path"])).resolve()))
    removed = 0
    paths = sorted(config.upload_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True)
    for path in paths:
        try:
            if path.is_symlink() or path.is_file():
                if str(path.resolve()) in protected:
                    continue
                if path.stat(follow_symlinks=False).st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            elif path.is_dir():
                path.rmdir()
        except OSError:
            continue
    if removed:
        storage.tasks.add_event("CLEANUP", f"Removed {removed} expired upload(s)")
    return removed


async def download_message_attachment(
    config: Config,
    storage: UnifiedStorage,
    telegram: Any,
    message: Mapping[str, Any],
) -> list[dict[str, str]]:
    source: Mapping[str, Any] | None = None
    kind, filename, mime = "document", "document.bin", ""
    if message.get("photo"):
        source = message["photo"][-1]
        kind, filename, mime = "image", "photo.jpg", "image/jpeg"
    elif isinstance(message.get("document"), Mapping):
        source = message["document"]
        filename = clean_filename(str(source.get("file_name") or filename))
        mime = str(source.get("mime_type") or "")
        if mime.startswith("image/"):
            kind = "image"
    elif isinstance(message.get("video"), Mapping):
        source = message["video"]
        filename = clean_filename(str(source.get("file_name") or "video.mp4"))
        mime = str(source.get("mime_type") or "video/mp4")
    elif isinstance(message.get("audio"), Mapping):
        source = message["audio"]
        filename = clean_filename(str(source.get("file_name") or "audio.mp3"))
        mime = str(source.get("mime_type") or "audio/mpeg")
    if source is None:
        return []
    declared = int(source.get("file_size") or 0)
    if declared and declared > config.max_upload_bytes:
        raise TelegramError(f"文件超过限制（最大 {config.max_upload_bytes // 1024 // 1024} MiB）")
    chat_obj = message.get("chat")
    chat_id = (
        int(chat_obj["id"])
        if isinstance(chat_obj, Mapping) and chat_obj.get("id") is not None
        else config.allowed_chat_id
    )
    suffix = Path(filename).suffix[:16]
    date = datetime.now(timezone.utc).strftime("%Y%m%d")
    target = config.upload_dir / str(chat_id) / date / f"{uuid.uuid4().hex}{suffix}"
    await telegram.download(str(source["file_id"]), target, config.max_upload_bytes)
    await storage.tasks.aadd_event("UPLOAD", f"Saved {kind} upload: {target}")
    entry: dict[str, str] = {"path": str(target), "kind": kind, "name": filename}
    if mime:
        entry["mime_type"] = mime
    return [entry]


async def start_engines_resilient(gateway: Any) -> None:
    """Sync MCP/endpoints/pre-instructions and start all registered engines with fault isolation."""
    pstate = gateway.router_ctx.prompt_state()
    ptext = gateway.prompt_store.read() if pstate.configured else ""
    for engine in gateway.registry.all():
        mcp_fn = getattr(engine, "set_delivery_mcp", None)
        if callable(mcp_fn):
            mcp_fn(gateway.delivery.delivery_config(engine.engine_id))
        ep = gateway.credentials.get(engine.engine_id)
        if ep.get("base_url") and ep.get("api_key"):
            cfg_fn = getattr(engine, "configure_endpoint", None)
            if callable(cfg_fn):
                cfg_fn(str(ep["base_url"]), str(ep["api_key"]), str(ep.get("auth") or "api_key"))
        if not gateway.storage.db.get_meta(f"endpoint_state:{engine.engine_id}"):
            gateway.storage.db.set_meta(
                f"endpoint_state:{engine.engine_id}",
                "READY" if (ep.get("base_url") and ep.get("api_key")) else "UNCONFIGURED",
            )
    gateway.router_ctx.sync_engines_pre_instructions(enabled=pstate.enabled, instructions=ptext)
    try:
        await gateway.registry.start_all()
    except Exception:
        for engine in gateway.registry.all():
            try:
                await engine.start()
            except Exception as eng_exc:
                await gateway.storage.tasks.aadd_event(
                    "ENGINE_START_ERROR",
                    f"{engine.engine_id}: {gateway.sanitize(str(eng_exc))[:240]}",
                )


async def sync_initial_config_templates(gateway: Any) -> None:
    """Perform initial signed config template sync with polymorphic engine reload."""
    if not gateway.config_sync.public_key.exists():
        return
    if any(
        gateway.config_sync.status(eng.engine_id).get("template_version")
        for eng in gateway.registry.all()
    ):
        return

    async def _activate() -> None:
        for engine in gateway.registry.all():
            reload_fn = getattr(engine, "reload_config", None)
            if callable(reload_fn):
                await reload_fn()

    with contextlib.suppress(Exception):
        res = await gateway.config_sync.sync(activate=_activate)
        if not res.get("conflicts"):
            await gateway.storage.tasks.aadd_event(
                "CONFIG_SYNC", f"Initial signed config template synced (v{res.get('version', '')})"
            )


async def run_maintenance_loop(gateway: Any) -> None:
    """Periodically prune expired uploads and historical SQLite rows."""
    while not gateway.stop_event.is_set():
        try:
            await asyncio.wait_for(gateway.stop_event.wait(), timeout=6 * 60 * 60)
        except (asyncio.TimeoutError, TimeoutError):
            cleanup_expired_uploads(gateway.config, gateway.storage)
            pruned = await gateway.storage.aprune_old_records()
            if any(pruned.values()):
                await gateway.storage.tasks.aadd_event("CLEANUP", f"Pruned records: {pruned}")


async def run_update_status_monitor(gateway: Any) -> None:
    """Announce finished out-of-band updater status files once to the admin DM."""
    while not gateway.stop_event.is_set():
        status = gateway.router_ctx.update_status()
        if status and status.get("state") in {"SUCCESS", "FAILED"}:
            uid = str(status.get("id") or "")
            if uid and uid != gateway.storage.db.get_meta("announced_update_id", ""):
                if not status.get("notified"):
                    await gateway.router_ctx.send(
                        gateway.config.allowed_chat_id,
                        str(status.get("detail") or "更新任务已结束")[:1500],
                    )
                await gateway.storage.db.aset_meta("announced_update_id", uid)
        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(gateway.stop_event.wait(), timeout=3.0)


