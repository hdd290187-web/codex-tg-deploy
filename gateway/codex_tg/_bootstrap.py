"""Bootstrap, credential seeding, default engine wiring, and upload attachment helpers."""
from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Config
from .credentials import Credentials, endpoint_ready
from .engine.protocol import AgentEngine
from .i18n import t, workspace_scope
from .storage import UnifiedStorage, make_dm_workspace_key
from .storage.goals import GoalStore
from .storage.tasks import decode_task_attachments
from .telegram import TelegramError, clean_filename

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10 compatibility
    import tomli as tomllib


def default_codex_home() -> Path:
    env_home = os.getenv("CODEX_HOME", "").strip()
    if env_home:
        return Path(env_home)
    return Path.home() / ".codex"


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
            os.getenv("CODEX_TG_BASE_URL", "").strip() or None,
            os.getenv("CODEX_TG_API_KEY", "").strip() or None,
            config.codex_auth,
        ),
        "claude": (
            config.claude_base_url,
            config.claude_api_key,
            "bearer" if os.getenv("ANTHROPIC_AUTH_TOKEN", "").strip() else "api_key",
        ),
    }
    for engine_id, (base_url, api_key, auth) in env_seeds.items():
        if not credentials.current_ref(engine_id) and (api_key or auth == "login"):
            # A new key must never pick up an old endpoint from a template or CLI config.
            credentials.save(engine_id, base_url or "", api_key or "", auth)


def build_default_engines(
    config: Config,
    credentials: Credentials,
    goal_store: GoalStore,
    *,
    default_cwd: str,
) -> tuple[AgentEngine, ...]:
    from .engine.claude import ClaudeEngine, ClaudeEngineConfig
    from .engine.codex import CodexEngine, CodexEngineConfig

    codex_ep = credentials.get("codex")
    claude_ep = credentials.get("claude")
    codex = CodexEngine(
        CodexEngineConfig(
            default_model=config.model,
            default_effort=config.reasoning_effort,
            plan_reasoning_effort=config.plan_reasoning_effort,
            endpoint_base_url=str(codex_ep["base_url"]) if codex_ep.get("base_url") else None,
            endpoint_api_key=str(codex_ep["api_key"]) if codex_ep.get("api_key") else None,
            endpoint_auth=str(codex_ep.get("auth") or "api_key"),
            codex_home=default_codex_home(),
            default_cwd=default_cwd,
        ),
        goal_store=goal_store,
    )
    if not config.enable_claude:
        return (codex,)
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
    cutoff = (time.time() if now is None else now) - config.upload_retention_days * 86400
    if not config.upload_dir.exists():
        return 0
    protected: set[Path] = set()
    with storage.db.connect() as conn:
        # One SQLite snapshot covers both sides of TaskStore.enqueue's atomic handoff.
        for row in conn.execute(
            """
            SELECT attachments_json FROM tasks WHERE status IN ('RECEIVING', 'QUEUED', 'RUNNING', 'STOPPING')
            UNION ALL
            SELECT m.attachments_json FROM upload_batches b JOIN upload_members m ON m.batch_id=b.id
            WHERE b.state IN ('OPEN', 'ERROR', 'SUBMIT', 'SUBMITTING') AND m.attachments_json IS NOT NULL
            """
        ):
            try:
                protected.update(Path(item["path"]).resolve() for item in decode_task_attachments(row[0]))
            except (OSError, RuntimeError, ValueError):
                # An incomplete reference set cannot establish that a file is unused.
                storage.tasks.add_event("CLEANUP", "Upload cleanup deferred due to unreadable attachment references")
                return 0
    removed = 0
    paths = sorted(config.upload_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True)
    for path in paths:
        try:
            if path.is_symlink() or path.is_file():
                if path.resolve() in protected:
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
    if declared < 0 or declared > config.max_upload_bytes:
        raise TelegramError(t("runtime.file_max", size=config.max_upload_bytes // 1024 // 1024))
    chat_obj = message.get("chat")
    chat_id = (
        int(chat_obj["id"])
        if isinstance(chat_obj, Mapping) and chat_obj.get("id") is not None
        else config.allowed_chat_id
    )
    suffix = Path(filename).suffix[:16]
    date = datetime.now(timezone.utc).strftime("%Y%m%d")
    target = config.upload_dir / str(chat_id) / date / f"{uuid.uuid4().hex}{suffix}"
    if not target.resolve().is_relative_to(config.upload_dir.resolve()) or config.upload_dir.is_symlink():
        raise TelegramError(t("runtime.bad_upload"))
    try:
        await telegram.download(str(source["file_id"]), target, config.max_upload_bytes)
        if target.is_symlink() or not target.is_file() or target.stat().st_size > config.max_upload_bytes:
            raise TelegramError(t("runtime.bad_upload"))
    except BaseException:
        target.unlink(missing_ok=True)
        raise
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
        if endpoint_ready(ep):
            cfg_fn = getattr(engine, "configure_endpoint", None)
            if callable(cfg_fn):
                cfg_fn(str(ep["base_url"]), str(ep["api_key"]), str(ep.get("auth") or "api_key"))
        if not gateway.storage.db.get_meta(f"endpoint_state:{engine.engine_id}"):
            gateway.storage.db.set_meta(
                f"endpoint_state:{engine.engine_id}",
                "UNTESTED" if endpoint_ready(ep) else "UNCONFIGURED",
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
    if not gateway.config.release_base_url or not gateway.config_sync.public_key.exists():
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
                try:
                    if not status.get("notified"):
                        with workspace_scope(gateway.storage, make_dm_workspace_key(gateway.config.allowed_chat_id)):
                            await gateway.router_ctx.send(
                                gateway.config.allowed_chat_id,
                                gateway.sanitize(str(status.get("detail") or t("runtime.update_done")))[:1500],
                            )
                except Exception:
                    # Retain the receipt for the next poll when Telegram is unavailable.
                    pass
                else:
                    await gateway.storage.db.aset_meta("announced_update_id", uid)
        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(gateway.stop_event.wait(), timeout=3.0)


