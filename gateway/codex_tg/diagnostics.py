"""Polymorphic, secret-sanitized local & network diagnostics for Gateway v3.0."""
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
from .credentials import Credentials
from .engine.registry import EngineRegistry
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
            return "检查超时"
        return output.decode("utf-8", errors="replace").strip() or "无法检查"
    except OSError:
        return "systemctl 不可用"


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
        return "未检测", "无法读取系统内存指标"
    scope = "主机"
    with contextlib.suppress(OSError, ValueError):
        limit = int((cgroup / "memory.max").read_text("ascii"))
        current = int((cgroup / "memory.current").read_text("ascii"))
        if 0 < limit < total and current >= 0:
            total, free = limit, max(0, min(free, limit - current))
            scope = "容器"
    state = "偏低" if free < 128 * 1024**2 or free / total < 0.10 else "正常"
    return state, f"{scope}可用 {free / 1024**2:.0f} / {total / 1024**2:.0f} MiB（{free / total:.0%}）"


def _audit_codex_local(
    _data_dir: Path, _health_meta: Mapping[str, Any]
) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    components: dict[str, Any] | None = None
    try:
        components = codex_components()
        rows.append(
            (
                "Codex SDK/Runtime",
                "正常" if components.get("paired") else "异常",
                f"SDK {components.get('sdk')} / {components.get('runtime_version')} "
                f"({components.get('runtime_path')})",
            )
        )
        cli_ver = str(components.get("cli_version") or "")
        rows.append(
            (
                "全局 Codex CLI",
                "正常" if cli_ver.startswith("codex-cli") else "未安装/异常",
                f"{cli_ver} / {components.get('cli_installation')} ({components.get('cli_path')})",
            )
        )
    except Exception as exc:
        rows.append(("Codex SDK/Runtime", "未验证", type(exc).__name__))
    codex_audit: AuditResult = audit_codex(
        _resolve_codex_home() / "config.toml",
        (components or {}).get("runtime_path"),
    )
    rows.append(("Codex config.toml", codex_audit.state, codex_audit.detail))
    return rows


def _audit_claude_local(
    data_dir: Path, health_meta: Mapping[str, Any]
) -> list[tuple[str, str, str]]:
    command = health_meta.get("command")
    cmd_str = str(command) if isinstance(command, str) and command else None
    claude_audit: AuditResult = audit_claude(data_dir / "claude" / "settings.json", cmd_str)
    return [("Claude settings.json", claude_audit.state, claude_audit.detail)]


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
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(OSError):
            folder.chmod(0o700)
        repaired.append(str(folder))
    return f"已修复 {len(repaired)} 个运行目录权限。"


async def diagnose(target: DiagnosticTarget) -> tuple[str, bool]:
    """Run local and network health diagnostics polymorphically with strict redaction."""
    cfg = target.config
    sanitizer = target.sanitizer
    data_dir = cfg.database_path.parent
    lines: list[str] = ["Gateway 一键诊断（未调用模型）"]
    repairable = False

    def item(name: str, state: str, detail: str) -> None:
        safe_detail = sanitizer.sanitize(str(detail))[:380]
        lines.append(f"{name}：{state} · {safe_detail}")

    uid = getattr(os, "geteuid", lambda: -1)()
    svc_state = await systemd_state("codex-tg.service")
    item(
        "Gateway/systemd",
        "正常" if svc_state == "active" else "异常" if svc_state in {"failed", "inactive"} else "未确认",
        f"v{cfg.version} / {svc_state} / UID {uid}",
    )

    health_map = await target.registry.health_check_all()
    dm_workspace = target.workspace_manager.resolve_workspace(cfg.allowed_chat_id)
    for engine in target.registry.all():
        eid = engine.engine_id
        caps = engine.capabilities
        health = health_map.get(eid)
        if health is not None:
            item(
                f"{caps.display_name} 引擎",
                "正常" if health.healthy else "异常",
                f"{health.version or caps.baseline_version} / {health.detail}",
            )
            auditor = _LOCAL_AUDITORS.get(eid)
            if auditor is not None:
                for audit_name, audit_state, audit_detail in await asyncio.to_thread(
                    auditor, data_dir, health.metadata
                ):
                    item(audit_name, audit_state, audit_detail)
        else:
            item(f"{caps.display_name} 引擎", "未检测", "健康检查无返回")

        endpoint = target.credentials.get(eid)
        url = str(endpoint.get("base_url") or "")
        has_key = bool(endpoint.get("api_key"))
        ep_state = target.storage.db.get_meta(
            f"endpoint_state:{eid}", "READY" if (url and has_key) else "UNCONFIGURED"
        )
        item(
            f"{caps.display_name} 凭据",
            "已配置（未调用模型）" if (url and has_key) else "未配置",
            f"{url or '无 Endpoint'} / 最近状态 {ep_state}",
        )

    workspaces = await target.storage.sessions.alist_workspaces()
    groups = await target.storage.sessions.alist_authorized_groups(active_only=True)
    active_goals = await target.storage.goals.alist_goals(status="active", limit=10)
    cwd_ok = Path(dm_workspace.cwd).is_dir()
    item(
        "工作区与隔离",
        "正常" if cwd_ok else "异常",
        f"DM 目录 {dm_workspace.cwd} / 当前引擎 {dm_workspace.engine} / 会话 {format_short_id(dm_workspace.session_id)} / "
        f"总工作区 {len(workspaces)} / 已授权群 {len(groups)} / 活跃 Goal {len(active_goals)}",
    )

    try:
        await asyncio.wait_for(target.telegram.get_me(), 15)
        network = await target.telegram.network_status()
        item(
            "Telegram Bot API",
            "正常",
            f"{network.get('network', 'DIRECT')} / getMe 成功",
        )
    except Exception as exc:
        item("Telegram Bot API", "异常", sanitizer.sanitize(str(exc)) or type(exc).__name__)

    try:
        db_ok = await target.storage.ahealthy()
        schema_ver = await target.storage.aschema_version()
        sizes = []
        for suffix in ("", "-wal"):
            db_file = Path(str(cfg.database_path) + suffix)
            sizes.append(db_file.stat().st_size if db_file.is_file() else 0)
        check = "通过" if db_ok else "失败"
        item("SQLite", "正常" if db_ok else "异常",
             f"quick_check {check} / schema v{schema_ver} / 数据 {sizes[0]/1024**2:.1f} MiB / WAL {sizes[1]/1024**2:.1f} MiB")
    except Exception as exc:
        item("SQLite", "异常", f"无法完成检查：{type(exc).__name__}")

    for name, folder in (("上传目录", cfg.upload_dir), ("成品目录", target.delivery.artifacts.vault)):
        try:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.TemporaryFile(dir=folder) as handle:
                handle.write(b"diagnostic filesystem check")
                handle.flush()
                os.fsync(handle.fileno())
            item(name, "正常", "可读写")
        except OSError as exc:
            item(name, "异常", type(exc).__name__)
            repairable = True

    files = await target.storage.artifacts.alist_artifacts(cfg.allowed_chat_id, 1)
    if not files:
        item("文件交付", "尚未验证", "尚无发送记录")
    else:
        latest = files[0]
        item(
            "文件交付",
            "正常" if latest["status"] == "DELIVERED" else "待处理/异常",
            f"最近文件 {latest['name']} / {latest['status']} / {latest.get('error') or 'OK'}",
        )

    item("内存", *await asyncio.to_thread(memory_status))
    try:
        disk = shutil.disk_usage(data_dir)
        remaining = disk.free / max(1, disk.total)
        item("磁盘空间", "正常" if disk.free >= 512 * 1024**2 and remaining >= 0.05 else "偏低",
             f"剩余 {disk.free / 1024**3:.2f} / {disk.total / 1024**3:.2f} GiB（{remaining:.0%}）")
    except OSError as exc:
        item("磁盘空间", "异常", type(exc).__name__)

    missing = [dep for dep in ("curl", "openssl", "systemctl") if not shutil.which(dep)]
    item("必要依赖", "异常" if missing else "正常", ", ".join(missing) if missing else "curl / openssl / systemctl")

    updater = Path("/usr/local/bin/codex-tg-updater")
    upd_status = target.update_status() or {}
    item(
        "Updater",
        "正常" if os.access(updater, os.X_OK) else "未安装/受限",
        str(upd_status.get("detail") or ("可执行" if updater.exists() else "未安装")),
    )

    if cfg.release_public_key_path.is_file():
        try:
            async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
                manifest, signature = await asyncio.gather(
                    client.get(cfg.release_base_url + "/latest.json"),
                    client.get(cfg.release_base_url + "/latest.json.sig"),
                )
                manifest.raise_for_status()
                signature.raise_for_status()
            public_key = serialization.load_pem_public_key(cfg.release_public_key_path.read_bytes())
            verify_fn = getattr(public_key, "verify", None)
            if not callable(verify_fn):
                raise ValueError("unsupported public key")
            verify_fn(signature.content, manifest.content)
            rel_ver = json.loads(manifest.content).get("version", "unknown")
            item("Release", "正常", f"最新 {rel_ver} / Ed25519 验签通过")
        except Exception as exc:
            item("Release", "异常", f"下载或验签失败：{type(exc).__name__}")
    else:
        item("Release", "未配置", "未找到发布签名公钥")

    if cfg.config_public_key_path.is_file():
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
            item("配置模板", "正常", f"最新 v{cfg_ver} / Ed25519 验签通过")
        except Exception as exc:
            item("配置模板", "异常", f"下载或验签失败：{type(exc).__name__}")
    else:
        item("配置模板", "未配置", "未找到配置模板签名公钥")

    prompt = target.prompt_state()
    item(
        "前置 Instructions",
        "正常" if prompt.configured else "未配置",
        f"{'ON' if prompt.enabled else 'OFF'} / {prompt.length} 字符",
    )

    backups = target.backups.list()
    try:
        if backups:
            await asyncio.to_thread(target.backups.read, backups[0].name)
        item("加密配置备份", "正常" if backups else "未配置", backups[0].name if backups else "可用 /backup 创建")
    except Exception as exc:
        item("加密配置备份", "异常", f"解密校验失败：{type(exc).__name__}")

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
