"""Candidate selftest isolation, v3.0 HealthServer polling, and local probe helpers."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from . import host
from .io_ops import sanitize_detail
from .models import UpdaterPaths


def isolated_selftest_env(
    base_env: Mapping[str, str],
    paths: UpdaterPaths,
    work_dir: Path,
    *,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Create an isolated copy of Gateway state & config files for non-destructive selftest."""
    if paths.root == host.ROOT and sys.platform == "linux" and os.geteuid() == 0:
        # The mutable Gateway database/configuration must only be opened by its own UID.
        # Keep pip, the signed metadata and candidate code root-controlled.
        work_dir.chmod(0o711)
        work_dir = work_dir / "service-probe"
        work_dir.mkdir(mode=0o700)
        identity = host.service_identity()
        os.chown(work_dir, identity["user"], identity["group"])
        subprocess.run([
            sys.executable, "-I", "-B", "-c",
            "import sys;sys.path.insert(0,sys.argv[1]);from pathlib import Path;"
            "from codex_tg.updater.probe import _copy_probe_data,UpdaterPaths;"
            "_copy_probe_data(UpdaterPaths(),Path(sys.argv[2]))",
            str(paths.current), str(work_dir),
        ], check=True, timeout=60, cwd="/", env={"PATH": host.SYSTEM_PATH, "LANG": "C.UTF-8"}, **identity)
    else:
        _copy_probe_data(paths, work_dir)
    target = work_dir / "selftest-data"
    home = work_dir / "selftest-codex-home"
    # This process drops from root to the service UID. Do not forward administrator
    # credentials, installer configuration or executable/loader overrides to the child.
    allowed = (
        "TELEGRAM_BOT_TOKEN", "ALLOWED_USER_ID", "ALLOWED_CHAT_ID", "CODEX_TG_LANGUAGE", "CODEX_TG_BOT_LANGUAGE",
        "CODEX_TG_TELEGRAM_API_BASE", "CODEX_TG_ALLOW_INSECURE_TEST_URLS", "CODEX_TG_FORCE_SELFTEST_FAIL",
        "CODEX_TG_CLAUDE_BIN", "CODEX_TG_AUTH", "CODEX_TG_ENABLE_CLAUDE", "CODEX_TG_TIMEZONE", "CODEX_TG_MODEL",
        "CODEX_TG_REASONING_EFFORT", "CODEX_TG_PLAN_REASONING_EFFORT", "CODEX_TG_CODEX_PROMPT_ENABLED",
        "CODEX_TG_VERSION", "CODEX_TG_CONFIG_PUBLIC_KEY", "CODEX_TG_HEALTH_PORT", "CLAUDE_CODE_MODEL", "CLAUDE_CODE_EFFORT",
    )
    result = {key: base_env[key] for key in allowed if key in base_env}
    if os.name == "nt":
        result.update({key: base_env[key] for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if key in base_env})
    result.update(
        {
            "PATH": host.SYSTEM_PATH if os.name != "nt" else base_env.get("PATH", ""),
            "LANG": "C.UTF-8",
            "HOME": str(work_dir),
            "CODEX_HOME": str(home),
            "CODEX_TG_WORKSPACE_ROOT": str(work_dir / "workspaces"),
            "CODEX_TG_EXECUTION_MODE": "workspace",
            "CODEX_TG_DATABASE": str(target / "gateway.db"),
            "CODEX_TG_UPLOAD_DIR": str(target / "uploads"),
            "CODEX_TG_LOG_DIR": str(target / "logs"),
            "CODEX_TG_ENV_FILE": str(work_dir / "unused.env"),
        }
    )
    if extra:
        result.update(extra)
    return result


def _copy_probe_data(paths: UpdaterPaths, work_dir: Path) -> None:
    (work_dir / "workspaces").mkdir(mode=0o700, exist_ok=True)
    target = work_dir / "selftest-data"
    target.mkdir(parents=True, exist_ok=True)
    source = paths.data_dir

    source_db = paths.database_path
    if source_db.is_file():
        with (
            contextlib.closing(sqlite3.connect(source_db)) as old_conn,
            contextlib.closing(sqlite3.connect(target / "gateway.db")) as new_conn,
        ):
            old_conn.backup(new_conn)

    for name in ("credentials.json", "codex-pre-instructions.txt"):
        src = source / name
        if src.is_file():
            shutil.copy2(src, target / name)

    versions_dir = source / "codex-pre-instructions.versions"
    if versions_dir.is_dir():
        shutil.copytree(versions_dir, target / "codex-pre-instructions.versions", dirs_exist_ok=True)

    claude_settings = paths.claude_settings_path
    if claude_settings.is_file():
        (target / "claude").mkdir(parents=True, exist_ok=True)
        shutil.copy2(claude_settings, target / "claude" / "settings.json")

    home = work_dir / "selftest-codex-home"
    home.mkdir(parents=True, exist_ok=True)
    codex_cfg = paths.codex_home / "config.toml"
    if codex_cfg.exists() and codex_cfg.is_file():
        shutil.copy2(codex_cfg, home / "config.toml")


def run_candidate_selftest(
    python: Path,
    script: Path,
    environment: Mapping[str, str],
    *,
    engine: str | None = None,
    model_call: bool = False,
    skip_telegram: bool = True,
    credentials_path: Path | None = None,
    timeout: float = 240.0,
) -> None:
    """Execute ``codex-tg-selftest`` against a candidate runtime with sanitized failure details."""
    if environment.get("CODEX_TG_FORCE_SELFTEST_FAIL", "").strip() == "1":
        raise RuntimeError("candidate selftest failed: forced failure via CODEX_TG_FORCE_SELFTEST_FAIL")

    arguments: list[str] = []
    if engine is not None:
        arguments.extend(["--skip-telegram", "--only-engine", engine])
    else:
        if skip_telegram:
            arguments.append("--skip-telegram")
        if model_call:
            arguments.append("--model-call")

    identity: dict[str, Any] = {}
    cwd = "/" if os.name != "nt" else str(script.parent)
    if sys.platform == "linux" and os.geteuid() == 0 and script.is_relative_to(host.ROOT):
        identity = host.service_identity()
        cwd = environment["CODEX_TG_WORKSPACE_ROOT"]
    result = subprocess.run(
        [str(python), "-I", "-B", str(script), *arguments],
        text=True,
        capture_output=True,
        cwd=cwd,
        env=dict(environment),
        timeout=timeout,
        **identity,
    )
    if result.returncode == 0:
        return
    detail = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
    detail = sanitize_detail(detail, credentials_path=credentials_path, env=environment)
    lines = [line.strip() for line in detail.splitlines() if line.strip()]
    summary = " | ".join(lines[-6:])[-1200:] if lines else "selftest exited without output"
    raise RuntimeError(f"candidate selftest failed: {summary}")


def is_health_payload_ready(data: object, expected_version: str) -> bool:
    """Validate v3.0 ``HealthServer`` payload (with legacy ``codex_runtime`` fallback)."""
    if not isinstance(data, dict):
        return False
    if data.get("gateway") != "ok" or data.get("db") is not True:
        return False
    if str(data.get("version", "")) != expected_version:
        return False
    if "engines" in data:
        engines = data["engines"]
        if not isinstance(engines, dict) or "codex" not in engines:
            return False
        return all(
            isinstance(entry, dict) and entry.get("healthy") is True for entry in engines.values()
        )
    return data.get("codex_runtime") is True


def _default_service_active() -> bool:
    proc = subprocess.run(
        ["systemctl", "is-active", "--quiet", "codex-tg.service"],
        capture_output=True, timeout=5,
    )
    return proc.returncode == 0


def _default_fetch_health(url: str, timeout: float) -> str:
    with httpx.Client(trust_env=False, timeout=timeout) as client:
        response = client.get(url)
        response.raise_for_status()
        return response.text


def wait_healthy(
    expected_version: str,
    health_port: int | None = None,
    *,
    timeout_attempts: int = 45,
    poll_interval: float = 2.0,
    timeout_seconds: float = 90,
    expected_engines: set[str] | None = None,
    check_service_active: Callable[[], bool] | None = None,
    fetch_health: Callable[[str], str] | None = None,
    sleeper: Callable[[float], None] | None = None,
    legacy_recovery: bool = False,
) -> dict[str, Any]:
    """Poll systemd and local ``/health`` endpoint until v3.0 readiness is confirmed."""
    port = (
        int(health_port)
        if health_port is not None
        else int(os.environ.get("CODEX_TG_HEALTH_PORT", "17654"))
    )
    url = f"http://127.0.0.1:{port}/health"
    is_active = check_service_active or _default_service_active
    sleep_fn = sleeper or time.sleep
    deadline = time.monotonic() + timeout_seconds
    last_payload = "no response"
    for attempt in range(max(1, int(timeout_attempts))):
        if time.monotonic() >= deadline:
            break
        if is_active():
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                raw = fetch_health(url) if fetch_health else _default_fetch_health(url, min(remaining, 15.0))
                parsed: object = json.loads(raw)
                if isinstance(parsed, dict):
                    version = str(parsed.get("version", ""))
                    summary = {
                        "version": version if len(version) <= 32 and host.VERSION_RE.fullmatch(version) else "invalid",
                        "gateway": "ok" if parsed.get("gateway") == "ok" else "not ready",
                        "db": parsed.get("db") is True,
                    }
                    last_payload = json.dumps(summary, separators=(",", ":"))
                if (legacy_recovery and expected_version.startswith("2.") and isinstance(parsed, dict)
                        and parsed.get("version") == expected_version and parsed.get("gateway") == "ok"
                        and parsed.get("db") is True and "engines" not in parsed and "codex_runtime" not in parsed):
                    return parsed
                if is_health_payload_ready(parsed, expected_version):
                    assert isinstance(parsed, dict)
                    if expected_engines is None or set(parsed.get("engines", {})) == expected_engines:
                        return parsed
                    last_payload += " (engine set mismatch)"
            except Exception as exc:
                last_payload = f"{last_payload[:200]}; exception={type(exc).__name__}"
        else:
            last_payload = "service inactive"
        if attempt + 1 < max(1, int(timeout_attempts)):
            sleep_fn(max(0.0, min(poll_interval, deadline - time.monotonic())))
    raise RuntimeError(
        f"Gateway health check failed for {expected_version}; last_response={last_payload}"
    )


def current_version(paths: UpdaterPaths) -> str:
    """Read active Gateway version from ``paths.current / VERSION``."""
    try:
        return (paths.current / "VERSION").read_text(encoding="utf-8").strip() or "none"
    except OSError:
        return "none"


def read_command_output(command: Sequence[str | Path], *, timeout: float = 15.0) -> str:
    """Run a quick read-only probe command and return stdout."""
    proc = subprocess.run(
        [str(item) for item in command],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )
    return proc.stdout.strip()


__all__ = [
    "current_version",
    "is_health_payload_ready",
    "isolated_selftest_env",
    "read_command_output",
    "run_candidate_selftest",
    "wait_healthy",
]
