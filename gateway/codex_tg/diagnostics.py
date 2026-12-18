"""Polymorphic, secret-sanitized local and network diagnostics for the Gateway."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .backups import Backups
from .components import codex_components
from .config import Config
from .config_audit import AuditResult, audit_claude, audit_codex
from .config_sync import ConfigSync, _resolve_local_endpoint
from .credentials import Credentials, endpoint_ready, execution_mode
from .engine.registry import EngineRegistry
from .i18n import localize_config_report, localize_internal, t
from .operations import DeliveryService
from .pre_instructions import PromptState, PromptStore
from .storage import UnifiedStorage
from .ui.formatters import Sanitizer, format_short_id
from .workspace.manager import WorkspaceManager


class DiagnosticTarget(Protocol):
    """Minimal compositional interface required by :func:`diagnose`."""

    config: Config
    storage: UnifiedStorage
    registry: EngineRegistry
    workspace_manager: WorkspaceManager
    delivery: DeliveryService
    credentials: Credentials
    backups: Backups
    prompt_store: PromptStore
    telegram: Any
    sanitizer: Sanitizer

    def prompt_state(self) -> PromptState: ...

    def update_status(self) -> dict[str, Any] | None: ...


def has_template_source(cfg: Config) -> bool:
    # Without a base or explicit override ConfigSync.endpoint() is only a relative path.
    return bool(cfg.release_base_url.strip().rstrip("/") or os.getenv("CODEX_TG_CONFIG_TEMPLATE_URL", "").strip())


async def systemd_state(unit: str) -> str:
    """Query systemd unit active state with a bounded timeout."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemctl",
            "is-active",
            unit,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(proc.communicate(), 5)
        except (asyncio.TimeoutError, TimeoutError):
            proc.kill()
            await proc.wait()
            return t("diagnose.timeout")
        return output.decode("utf-8", errors="replace").strip() or t("diagnose.unavailable")
    except OSError:
        return t("diagnose.no_systemd")


def _resolve_codex_home() -> Path:
    env_home = os.getenv("CODEX_HOME", "").strip()
    if env_home:
        return Path(env_home)
    return Path("/root/.codex") if os.name == "posix" else (Path.home() / ".codex")


def memory_status(proc: Path = Path("/proc/meminfo"), cgroup: Path = Path("/sys/fs/cgroup")) -> tuple[str, str]:
    """Report available host RAM, constrained by the cgroup v2 limit if lower."""
    try:
        fields = {key: int(values.split()[0]) * 1024 for line in proc.read_text("ascii").splitlines()
                  for key, _, values in [line.partition(":")] if key in {"MemTotal", "MemAvailable"}}
        total, free = fields["MemTotal"], fields["MemAvailable"]
        if total <= 0 or not 0 <= free <= total:
            raise ValueError
    except (OSError, ValueError, IndexError, KeyError):
        return t("diagnose.not_checked"), t("diagnose.memory_unknown")
    scope = t("diagnose.host")
    with contextlib.suppress(OSError, ValueError):
        limit = int((cgroup / "memory.max").read_text("ascii"))
        current = int((cgroup / "memory.current").read_text("ascii"))
        if 0 < limit < total and current >= 0:
            total, free = limit, max(0, min(free, limit - current))
            scope = t("diagnose.container")
    state = t("diagnose.low") if free < 128 * 1024**2 or free / total < 0.10 else t("common.ok")
    return state, t(
        "diagnose.memory_detail", scope=scope, free=free / 1024**2, total=total / 1024**2, ratio=free / total
    )


def _audit_row(name: str, audit: AuditResult) -> tuple[str, str, str]:
    return name, localize_internal(audit.state), localize_config_report(audit.detail)


def _audit_codex_local(
    _data_dir: Path, _health_meta: Mapping[str, Any]
) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    components: dict[str, Any] | None = None
    try:
        components = codex_components()
        runtime_version = components.get("runtime_version") or t("diagnose.cli_missing")
        rows.append(
            (
                "Codex SDK/Runtime",
                t("common.ok") if components.get("paired") else t("diagnose.error"),
                f"SDK {components.get('sdk') or t('common.unknown')} / {runtime_version}"
                f" ({components.get('runtime_path') or t('common.unknown')})",
            )
        )
        cli_path = components.get("cli_path")
        if components.get("cli_installation") == "bundled":
            rows.append((t("diagnose.global_cli"), t("common.ok") if components.get("paired") else t("diagnose.error"),
                         f"{runtime_version} ({cli_path})"))
        else:
            detail = t("diagnose.cli_external", path=cli_path) if cli_path else t("diagnose.cli_bundled")
            rows.append((t("diagnose.global_cli"), t("diagnose.cli_optional"), detail))
    except Exception as exc:
        rows.append(("Codex SDK/Runtime", t("common.unverified"), type(exc).__name__))
    codex_audit: AuditResult = audit_codex(
        _resolve_codex_home() / "config.toml",
        (components or {}).get("runtime_path"),
    )
    rows.append(_audit_row("Codex config.toml", codex_audit))
    return rows


def _audit_claude_local(
    data_dir: Path, health_meta: Mapping[str, Any]
) -> list[tuple[str, str, str]]:
    command = health_meta.get("command")
    cmd_str = str(command) if isinstance(command, str) and command else None
    claude_audit: AuditResult = audit_claude(data_dir / "claude" / "settings.json", cmd_str)
    return [_audit_row("Claude settings.json", claude_audit)]


_LOCAL_AUDITORS: Mapping[
    str, Callable[[Path, Mapping[str, Any]], list[tuple[str, str, str]]]
] = {
    "codex": _audit_codex_local,
    "claude": _audit_claude_local,
}


def repair_directories(config: Config, delivery: DeliveryService) -> str:
    """Ensure Gateway upload, log, outbox, and vault directories exist with 0700 mode."""
    targets = [
        config.database_path.parent,
        config.upload_dir,
        config.log_dir,
        delivery.artifacts.outboxes,
        delivery.artifacts.vault,
    ]
    repaired: list[str] = []
    for folder in targets:
        if folder.is_symlink():
            raise OSError(t("diagnose.symlink"))
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        folder.chmod(0o700)
        repaired.append(str(folder))
    return t("diagnose.repaired", count=len(repaired))


async def diagnose(target: DiagnosticTarget) -> tuple[str, bool]:
    """Run local and network health diagnostics polymorphically with strict redaction."""
    cfg = target.config
    sanitizer = target.sanitizer
    data_dir = cfg.database_path.parent
    lines: list[str] = [t("diagnose.title"), t("permissions.mode", mode=execution_mode())]
    repairable = False

    def item(name: str, state: str, detail: str) -> None:
        safe_detail = sanitizer.sanitize(str(detail))[:380]
        lines.append(t("diagnose.row", name=name, state=state, detail=safe_detail))

    uid = getattr(os, "geteuid", lambda: -1)()
    svc_state = await systemd_state("codex-tg.service")
    item(
        "Gateway/systemd",
        t("common.ok")
        if svc_state == "active"
        else t("diagnose.error")
        if svc_state in {"failed", "inactive"}
        else t("diagnose.unknown"),
        f"v{cfg.version} / {svc_state} / UID {uid}",
    )

    health_map = await target.registry.health_check_all()
    dm_workspace = target.workspace_manager.resolve_workspace(cfg.allowed_chat_id)
    for engine in target.registry.all():
        eid = engine.engine_id
        caps = engine.capabilities
        health = health_map.get(eid)
        needs_login = bool(health and health.metadata.get("login_required"))
        if health is not None:
            engine_state = t("common.ok") if health.healthy else t("diagnose.error")
            item(
                t("diagnose.engine", engine=caps.display_name),
                t("diagnose.sign_in") if needs_login else engine_state,
                f"{health.version or t('common.unknown')} / {localize_internal(health.detail)}",
            )
            auditor = _LOCAL_AUDITORS.get(eid)
            if auditor is not None:
                for audit_name, audit_state, audit_detail in await asyncio.to_thread(
                    auditor, data_dir, health.metadata
                ):
                    item(audit_name, audit_state, audit_detail)
        else:
            item(t("diagnose.engine", engine=caps.display_name), t("diagnose.not_checked"), t("diagnose.no_health"))

        endpoint = target.credentials.get(eid)
        url = str(endpoint.get("base_url") or "")
        configured = endpoint_ready(endpoint)
        if endpoint.get("auth") == "login":
            url = t("endpoint.login")
        ep_state = target.storage.db.get_meta(f"endpoint_state:{eid}", "READY" if configured else "UNCONFIGURED")
        credential_state = t("diagnose.configured") if configured else t("common.unconfigured")
        if needs_login:
            credential_state = ep_state = t("diagnose.sign_in")
        item(
            t("diagnose.credentials", engine=caps.display_name),
            credential_state,
            t("diagnose.endpoint_state", url=url or t("diagnose.no_endpoint"), state=ep_state),
        )

    workspaces = await target.storage.sessions.alist_workspaces()
    groups = await target.storage.sessions.alist_authorized_groups(active_only=True)
    active_goals = await target.storage.goals.alist_goals(status="active", limit=10)
    cwd_ok = Path(dm_workspace.cwd).is_dir()
    item(
        t("diagnose.workspace"),
        t("common.ok") if cwd_ok else t("diagnose.error"),
        t(
            "diagnose.workspace_detail",
            cwd=dm_workspace.cwd,
            engine=dm_workspace.engine,
            session=format_short_id(dm_workspace.session_id),
            workspaces=len(workspaces),
            groups=len(groups),
            goals=len(active_goals),
        ),
    )

    try:
        await asyncio.wait_for(target.telegram.get_me(), 15)
        network = await target.telegram.network_status()
        item(
            "Telegram Bot API",
            t("common.ok"),
            t("diagnose.telegram", network=network.get("network", "DIRECT")),
        )
    except Exception as exc:
        item("Telegram Bot API", t("diagnose.error"), sanitizer.sanitize(str(exc)) or type(exc).__name__)

    try:
        db_ok = await target.storage.ahealthy()
        schema_ver = await target.storage.aschema_version()
        sizes = []
        for suffix in ("", "-wal"):
            db_file = Path(str(cfg.database_path) + suffix)
            sizes.append(db_file.stat().st_size if db_file.is_file() else 0)
        check = t("diagnose.passed") if db_ok else t("diagnose.failed_check")
        item(
            "SQLite",
            t("common.ok") if db_ok else t("diagnose.error"),
            t("diagnose.sqlite", check=check, version=schema_ver, size=sizes[0] / 1024**2, wal=sizes[1] / 1024**2),
        )
    except Exception as exc:
        item("SQLite", t("diagnose.error"), t("diagnose.incomplete", error=type(exc).__name__))

    for name, folder in (
        (t("diagnose.uploads"), cfg.upload_dir),
        (t("diagnose.files"), target.delivery.artifacts.vault),
    ):
        try:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.TemporaryFile(dir=folder) as handle:
                handle.write(b"diagnostic filesystem check")
                handle.flush()
                os.fsync(handle.fileno())
            item(name, t("common.ok"), t("diagnose.writable"))
        except OSError as exc:
            item(name, t("diagnose.error"), type(exc).__name__)
            repairable = True

    files = await target.storage.artifacts.alist_artifacts(cfg.allowed_chat_id, 1)
    if not files:
        item(t("diagnose.delivery"), t("diagnose.unverified"), t("diagnose.no_delivery"))
    else:
        latest = files[0]
        item(
            t("diagnose.delivery"),
            t("common.ok") if latest["status"] == "DELIVERED" else t("diagnose.pending"),
            t(
                "diagnose.latest_file",
                name=latest["name"],
                state=latest["status"],
                detail=localize_internal(str(latest.get("error") or "OK")),
            ),
        )

    item(t("diagnose.memory"), *await asyncio.to_thread(memory_status))
    try:
        disk = shutil.disk_usage(data_dir)
        remaining = disk.free / max(1, disk.total)
        item(
            t("diagnose.disk"),
            t("common.ok") if disk.free >= 512 * 1024**2 and remaining >= 0.05 else t("diagnose.low"),
            t("diagnose.disk_detail", free=disk.free / 1024**3, total=disk.total / 1024**3, ratio=remaining),
        )
    except OSError as exc:
        item(t("diagnose.disk"), t("diagnose.error"), type(exc).__name__)

    from .updater.host import restricted_user_namespaces

    if restricted_user_namespaces():
        item("AppArmor", t("diagnose.sandbox_check"), t("diagnose.sandbox_notice"))
    tools = ("git", "openssl", "systemctl")
    missing = [dep for dep in tools if not shutil.which(dep)]
    item(
        t("diagnose.dependencies"),
        t("diagnose.error") if missing else t("common.ok"),
        ", ".join(missing) if missing else " / ".join(tools),
    )

    updater = Path("/usr/local/bin/codex-tg-updater")
    upd_status = target.update_status() or {}
    item(
        "Updater",
        t("common.ok") if os.access(updater, os.X_OK) else t("diagnose.restricted"),
        str(upd_status.get("detail") or (t("diagnose.executable") if updater.exists() else t("diagnose.missing"))),
    )

    release_base = cfg.release_base_url.strip().rstrip("/")
    if not release_base:
        item("Release", t("common.unconfigured"), t("diagnose.manual_update"))
    elif cfg.release_public_key_path.is_file():
        try:
            async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
                manifest, signature = await asyncio.gather(
                    client.get(release_base + "/latest.json"),
                    client.get(release_base + "/latest.json.sig"),
                )
                manifest.raise_for_status()
                signature.raise_for_status()
            public_key = serialization.load_pem_public_key(cfg.release_public_key_path.read_bytes())
            if not isinstance(public_key, Ed25519PublicKey):
                raise ValueError("unsupported public key")
            public_key.verify(signature.content, manifest.content)
            rel_ver = json.loads(manifest.content).get("version", "unknown")
            item("Release", t("common.ok"), t("diagnose.release_ok", version=rel_ver))
        except Exception as exc:
            item("Release", t("diagnose.error"), t("diagnose.signature_failed", error=type(exc).__name__))
    else:
        item("Release", t("common.unconfigured"), t("diagnose.no_release_key"))

    if not has_template_source(cfg):
        item(t("diagnose.templates"), t("common.unconfigured"), t("diagnose.manual_sync"))
    elif cfg.config_public_key_path.is_file():
        try:
            config_endpoint = ConfigSync(
                data_dir, cfg.release_base_url, cfg.config_public_key_path
            ).endpoint()
            local_manifest = _resolve_local_endpoint(config_endpoint)
            if local_manifest is not None:
                cfg_manifest_bytes, cfg_sig_bytes = ConfigSync._read_local_manifest_pair(local_manifest)
            else:
                async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
                    cfg_manifest, cfg_signature = await asyncio.gather(
                        client.get(config_endpoint),
                        client.get(config_endpoint + ".sig"),
                    )
                    cfg_manifest.raise_for_status()
                    cfg_signature.raise_for_status()
                cfg_manifest_bytes, cfg_sig_bytes = cfg_manifest.content, cfg_signature.content
            cfg_public_key = serialization.load_pem_public_key(cfg.config_public_key_path.read_bytes())
            if not isinstance(cfg_public_key, Ed25519PublicKey):
                raise ValueError("unsupported public key")
            cfg_public_key.verify(cfg_sig_bytes, cfg_manifest_bytes)
            cfg_ver = json.loads(cfg_manifest_bytes).get("version", "unknown")
            item(t("diagnose.templates"), t("common.ok"), t("diagnose.config_ok", version=cfg_ver))
        except Exception as exc:
            item(t("diagnose.templates"), t("diagnose.error"), t("diagnose.signature_failed", error=type(exc).__name__))
    else:
        item(t("diagnose.templates"), t("common.unconfigured"), t("diagnose.no_config_key"))

    prompt = target.prompt_state()
    item(
        t("diagnose.instructions"),
        t("common.ok") if prompt.configured else t("common.unconfigured"),
        t("diagnose.instruction_count", enabled="ON" if prompt.enabled else "OFF", length=prompt.length),
    )

    backups = target.backups.list()
    try:
        if backups:
            await asyncio.to_thread(target.backups.read, backups[0].name)
        item(
            t("diagnose.backups"),
            t("common.ok") if backups else t("common.unconfigured"),
            backups[0].name if backups else t("diagnose.create_backup"),
        )
    except Exception as exc:
        item(t("diagnose.backups"), t("diagnose.error"), t("diagnose.decrypt_failed", error=type(exc).__name__))

    report = sanitizer.sanitize("\n".join(lines))
    with contextlib.suppress(Exception):
        await target.storage.db.aset_meta(
            "last_diagnosis_sha256", hashlib.sha256(report.encode("utf-8")).hexdigest()
        )
    return report, repairable


__all__ = [
    "DiagnosticTarget",
    "diagnose",
    "repair_directories",
    "systemd_state",
]
