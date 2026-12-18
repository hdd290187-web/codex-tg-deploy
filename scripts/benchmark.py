"""Measure the local Center and Gateway with synthetic peers. Emit one JSON document on success."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from _commander_doubles import FakeEngine

    from codex_tg.app import Gateway

SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[1]
HOST = "127.0.0.1"
GROUP = -100101


def check(condition: bool, detail: str) -> None:
    if not condition:
        raise RuntimeError(detail)


class OfflineGuard:
    """Child-only audit hook. Fail even when application code catches a blocked operation."""

    port: int | None = None
    blocked = ""

    def __call__(self, event: str, args: tuple[Any, ...]) -> None:
        if event == "socket.bind":
            if args[1] == (HOST, 0):
                return
        elif event in {"socket.connect", "socket.getaddrinfo"}:
            address = args[1] if event == "socket.connect" else args[:2]
            if self.port and address == (HOST, self.port):
                return
        elif event not in {
            "socket.sendto",
            "socket.sendmsg",
            "socket.gethostbyname",
            "socket.gethostbyaddr",
            "subprocess.Popen",
            "os.system",
            "os.spawn",
            "os.posix_spawn",
            "os.exec",
            "os.fork",
        }:
            return
        self.blocked = event
        raise PermissionError(f"Offline benchmark blocked {event}")


def elapsed_ms(start: int) -> float:
    return round((time.perf_counter_ns() - start) / 1e6, 3)


def rss_mib() -> float:
    """Current resident pages or working set, never a lifetime high-water mark."""
    if sys.platform == "win32":
        import ctypes as c
        from ctypes import wintypes

        class Counters(c.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("faults", wintypes.DWORD),
                ("peak", c.c_size_t),
                ("working_set", c.c_size_t),
                ("quota_and_pagefile", c.c_size_t * 6),
            ]

        counters = Counters()
        current = c.windll.kernel32.GetCurrentProcess
        current.restype = wintypes.HANDLE
        read = c.windll.psapi.GetProcessMemoryInfo
        read.argtypes = [wintypes.HANDLE, c.POINTER(Counters), wintypes.DWORD]
        if not read(current(), c.byref(counters), c.sizeof(counters)):
            raise c.WinError()
        size = int(counters.working_set)
    else:
        pages = int(Path("/proc/self/statm").read_text(encoding="ascii").split()[1])
        size = pages * os.sysconf("SC_PAGE_SIZE")
    return round(size / 2**20, 3)


if sys.platform == "win32":

    def windows_version() -> str:
        return ".".join(map(str, sys.getwindowsversion().platform_version))


def environment() -> dict[str, Any]:
    import sqlite3
    from importlib.metadata import version

    if sys.platform == "win32":
        import ctypes as c
        import sysconfig
        import winreg

        name, release, machine = "Windows", windows_version(), sysconfig.get_platform()

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            model = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()

        class MemoryStatus(c.Structure):
            _fields_ = [("length", c.c_uint32), ("load", c.c_uint32), ("total", c.c_uint64), ("rest", c.c_uint64 * 6)]

        status = MemoryStatus()
        status.length = c.sizeof(status)
        if not c.windll.kernel32.GlobalMemoryStatusEx(c.byref(status)):
            raise c.WinError()
        ram = status.total
    else:
        name, _, release, _, machine = os.uname()
        with Path("/proc/cpuinfo").open(encoding="utf-8", errors="replace") as info:
            model = next((line.split(":", 1)[1].strip() for line in info if line.startswith("model name")), None)
        ram = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    return {
        "os": name,
        "release": release,
        "architecture": machine,
        "cpu_model": model,
        "logical_cpus": os.cpu_count(),
        "ram_mib": round(ram / 2**20),
        "python": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "packages": {name: version(name) for name in ("fastapi", "uvicorn", "httpx", "cryptography", "jinja2")},
    }


async def idle(seconds: float) -> dict[str, float]:
    initial = rss_mib()
    start = time.perf_counter_ns()
    cpu = time.process_time_ns()
    await asyncio.sleep(seconds)
    cpu_ms = (time.process_time_ns() - cpu) / 1e6
    wall_ms = elapsed_ms(start)
    return {
        "elapsed_ms": wall_ms,
        "cpu_ms": round(cpu_ms, 6),
        "cpu_pct_one_core": round(100 * cpu_ms / wall_ms, 4),
        "rss_start_mib": initial,
        "rss_end_mib": rss_mib(),
    }


def probe(guard: OfflineGuard, port: int, path: str) -> bytes:
    from http.client import HTTPConnection

    check(port > 0, "No private listener")
    guard.port = port
    client = HTTPConnection(HOST, port, timeout=10)
    try:
        client.request("GET", path, headers={"Connection": "close"})
        response = client.getresponse()
        check(response.status == 200, "Readiness probe failed")
        return response.read()
    finally:
        client.close()
        guard.port = None


async def center(root: Path, guard: OfflineGuard, start: int, seconds: float) -> dict[str, Any]:
    import uvicorn
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from codex_deploy.app import create_app
    from codex_deploy.config import PREFIX, Settings

    # Generate only the template key. Importing the combined demo would load the Gateway here too.
    key = Ed25519PrivateKey.generate()
    private, public = root / "template.pem", root / "template.pub"
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    private.chmod(0o600)
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
        settings = Settings(
            password_hash="disabled",
            master_key=os.urandom(32),
            token_pepper=os.urandom(32),
            public_base_url=f"http://{HOST}:{port}{PREFIX}",
            secure_cookie=False,
            database_path=root / "center.db",
            release_dir=root / "releases",
            installer_template=root / "unused.sh",
            signing_public_key_path=root / "unused.pub",
            config_signing_private_key_path=private,
            config_public_key_path=public,
        )
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(settings),
                host=HOST,
                port=port,
                access_log=False,
                log_level="error",
                http="h11",
                ws="none",
                proxy_headers=False,
            )
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not (server.started or task.done()):
                await asyncio.sleep(0.001)
            check(server.started and not task.done(), "Center failed to start")
            page = await asyncio.to_thread(probe, guard, port, PREFIX + "/")
            check(b'id="login-form"' in page and settings.database_path.is_file(), "Missing Center login page or DB")
            result = {"startup_ms": elapsed_ms(start), "idle": await idle(seconds)}
            check(not task.done(), "Center stopped during measurement")
            return result
        finally:
            server.should_exit = True
            await task


def updates(topics: int) -> list[dict[str, Any]]:
    from _commander_doubles import make_message

    # One DM, one batch in separate Topics, then two DMs for the restart checkpoint.
    batch = []
    for uid in range(1, topics + 4):
        topic = uid if 2 <= uid <= topics + 1 else None
        msg = make_message(
            f"sample {uid:04d}",
            message_id=uid,
            topic_id=topic,
            language_code="en",
            chat_id=GROUP if topic else 2002,
            chat_type="supergroup" if topic else "private",
        )
        batch.append({"update_id": uid, "message": msg})
    return batch


async def wait_finished(gw: Gateway, engine: FakeEngine, expected: int) -> None:
    while len(engine.run_requests) < expected or gw.scheduler.active_count():
        await asyncio.sleep(0.005)


async def measure_batch(gw: Gateway, engine: FakeEngine, batch: list[dict[str, Any]]) -> dict[str, Any]:
    from codex_tg.storage import make_dm_workspace_key, make_topic_workspace_key

    gate = asyncio.Event()
    expected = {}
    for update in batch:
        msg = update["message"]
        chat = msg["chat"]["id"]
        topic = msg.get("message_thread_id")
        key = make_dm_workspace_key(chat) if topic is None else make_topic_workspace_key(chat, topic)
        expected[msg["text"]] = (key, chat, topic)
        engine.entered_events[key] = asyncio.Event()
        engine.release_gates[key] = gate
    offset = len(engine.run_requests)
    start = time.perf_counter_ns()
    cpu = time.process_time_ns()
    inserted = await gw.inbox.areceive(batch)
    check(inserted == len(batch), "Missing new update")
    await asyncio.gather(*(engine.entered_events[key].wait() for key, _, _ in expected.values()))
    all_started_ms = elapsed_ms(start)
    peak = engine.active_turns_count
    rss = rss_mib()
    gate.set()
    await wait_finished(gw, engine, offset + len(batch))
    wall_ms = elapsed_ms(start)
    cpu_ms = (time.process_time_ns() - cpu) / 1e6

    calls = engine.run_requests[offset:]
    check(peak == len(batch) == len(calls), "Missing overlap or repeated turn")
    directories = {Path(r.session.cwd).resolve(strict=True) for r in calls}
    root = gw.config.workspace_root
    check(
        root is not None and len(directories) == len(batch) and all(d.is_relative_to(root) for d in directories),
        "Expected separate directories within the benchmark workspace",
    )
    check({r.prompt: r.workspace_key for r in calls} == {p: e[0] for p, e in expected.items()}, "Wrong workspace")
    for prompt, (_, chat, topic) in expected.items():
        replies = [(m["chat_id"], m["message_thread_id"]) for m in gw.telegram.sent if prompt in m["text"]]
        check(replies == [(chat, topic)], "Missing, repeated or misrouted final reply")
    with gw.storage.db.connect() as db:
        done = db.execute("SELECT COUNT(*) FROM tasks WHERE status='DONE' AND reply_pending=0").fetchone()[0]
    check(done == offset + len(batch), "Missing durable result or acknowledgement")
    return {
        "elapsed_ms": wall_ms,
        "all_started_ms": all_started_ms,
        "engine_calls": len(calls),
        "cpu_ms": round(cpu_ms, 6),
        "rss_at_barrier_mib": rss,
        "peak_in_flight": peak,
        "done": done - offset,
    }


async def checkpoint(gw: Gateway, engine: FakeEngine, batch: list[dict[str, Any]], target: Path) -> None:
    """Capture a consistent live RUNNING + QUEUED snapshot without killing a process."""
    import sqlite3
    from contextlib import closing

    from codex_tg.storage import make_dm_workspace_key

    key = make_dm_workspace_key(gw.config.allowed_chat_id)
    engine.release_gates[key] = asyncio.Event()
    engine.entered_events[key] = asyncio.Event()
    check(await gw.inbox.areceive(batch[-2:]) == 2, "Recovery updates not admitted")
    await engine.entered_events[key].wait()
    while True:
        with gw.storage.db.connect() as db:
            if db.execute("SELECT COUNT(*) FROM inbound_updates WHERE state='DONE'").fetchone()[0] == len(batch):
                statuses = [row[0] for row in db.execute("SELECT status FROM tasks ORDER BY id")]
                check(statuses == ["DONE"] * (len(batch) - 2) + ["RUNNING", "QUEUED"], "Invalid restart checkpoint")
                check(
                    [r.prompt for r in engine.run_requests if r.workspace_key == key]
                    == [batch[i]["message"]["text"] for i in (0, -2)],
                    "Unexpected pre-restart calls",
                )
                with closing(sqlite3.connect(target)) as backup:
                    db.backup(backup)
                return
        await asyncio.sleep(0.01)


async def verify_recovery(gw: Gateway, engine: FakeEngine, batch: list[dict[str, Any]]) -> dict[str, Any]:
    duplicate_count = await gw.inbox.areceive(batch)
    check(duplicate_count == 0, "Previously persisted updates were admitted again")
    await wait_finished(gw, engine, 1)
    check(await gw.scheduler.start_pending_workers() == 0, "Queue did not drain after restart")
    with gw.storage.db.connect() as db:
        statuses = [row[0] for row in db.execute("SELECT status FROM tasks ORDER BY id")]
        inbound = [row[0] for row in db.execute("SELECT state FROM inbound_updates")]
    check(inbound == ["DONE"] * len(batch), "Duplicate delivery changed inbox state")
    check(statuses == ["DONE"] * (len(batch) - 2) + ["INTERRUPTED", "DONE"], "Unexpected task status after restart")
    calls = [r.prompt for r in engine.run_requests]
    claimed, queued = [u["message"]["text"] for u in batch[-2:]]
    check(calls == [queued], "Restart replayed a turn or skipped queued work")
    return {
        "duplicate_updates": len(batch),
        "duplicates_inserted": duplicate_count,
        "claimed_status": statuses[-2],
        "claimed_replays": calls.count(claimed),
        "queued_status": statuses[-1],
        "queued_calls": calls.count(queued),
        "remaining": gw.storage.tasks.queue_count(),
    }


async def gateway(
    root: Path,
    guard: OfflineGuard,
    start: int,
    seconds: float,
    topics: int,
    restart: bool,
) -> dict[str, Any]:
    from dataclasses import replace

    from _commander_doubles import FakeEngine, FakeModelCatalog, FakeTelegram, make_test_config

    from codex_tg import __version__
    from codex_tg.app import Gateway

    polling = asyncio.Event()

    class Telegram(FakeTelegram):
        async def get_updates(self, offset: int) -> list[dict[str, Any]]:
            # An idle long poll. Synthetic batches enter at Inbox.areceive, just after transport.
            polling.set()
            return await asyncio.Future()

    workspace = root / "workspace"
    workspace.mkdir(exist_ok=restart)
    snapshot = root / "data" / "restart.db"
    config = replace(
        make_test_config(root, release_base_url=""),
        workspace_root=workspace,
        version=__version__,
        model="offline",
        enable_claude=False,
        initial_locale="en",
        initial_timezone="UTC",
    )
    if restart:
        check(snapshot.is_file(), "Missing restart checkpoint")
        config = replace(config, database_path=snapshot)
    engine = FakeEngine("codex", display_name="Offline")
    gw = Gateway(
        config,
        engines=[engine],
        telegram=Telegram(),
        model_catalog=FakeModelCatalog(),
        seed_from_environment=False,
        default_cwd=str(workspace),
    )
    if not restart:
        gw.credentials.save("codex", "https://benchmark.invalid/v1", "synthetic-only")
    task = asyncio.create_task(gw.run())
    try:
        while not (polling.is_set() or task.done()):
            await asyncio.sleep(0.001)
        check(not task.done(), "Gateway failed to start")
        if restart:
            return await verify_recovery(gw, engine, updates(topics))
        health = json.loads(await asyncio.to_thread(probe, guard, gw.health.bound_port, "/health"))
        check(health["gateway"] == "ok" and health["db"] and health["engines"]["codex"]["healthy"], "Unhealthy Gateway")
        result = {"startup_ms": elapsed_ms(start), "idle": await idle(seconds)}
        gw.workspace_manager.bind_group(GROUP, config.allowed_user_id)
        batch = updates(topics)
        result["single"] = await measure_batch(gw, engine, batch[:1])
        result["topics"] = await measure_batch(gw, engine, batch[1:-2])
        await checkpoint(gw, engine, batch, snapshot)
        return result
    finally:
        gw.stop_event.set()
        await task


async def worker(role: str, seconds: float, topics: int, start: int) -> None:
    guard = OfflineGuard()
    sys.addaudithook(guard)
    if sys.platform == "win32":
        # platform.machine() can shell out to `ver` on Python 3.10, including during imports.
        import platform

        def local_version(
            release: str = "", version: str = "", csd: str = "", ptype: str = ""
        ) -> tuple[str, str, str, str]:
            build = windows_version()
            return build, build, csd, ptype

        platform.win32_ver = local_version
    sys.path[:0] = [str(ROOT / name) for name in ("gateway", "deployment-center", "tests/gateway")]
    root = Path.cwd().resolve()
    if role == "deployment_center":
        action = center(root, guard, start, seconds)
    else:
        action = gateway(root, guard, start, seconds, topics, role == "recovery")
    result = await asyncio.wait_for(action, timeout=seconds + 45)
    check(not guard.blocked, f"Blocked operation in {role} worker ({guard.blocked})")
    print(json.dumps(result, allow_nan=False))


def run_worker(root: Path, role: str, seconds: float, topics: int) -> dict[str, Any]:
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE") if key in os.environ}
    env.update(dict.fromkeys(("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "APPDATA", "LOCALAPPDATA"), str(root)))
    env.update(
        CODEX_HOME=str(root / "codex-home"),
        CLAUDE_CONFIG_DIR=str(root / "claude-home"),
        CODEX_TG_WORKSPACE_ROOT=str(root / "workspace"),
        CODEX_TG_EXECUTION_MODE="workspace",
    )
    # Use the same isolated interpreter for each role. The public CLI cannot target an existing state directory.
    bootstrap = (
        "import asyncio,runpy,sys; script,role,seconds,topics,start=sys.argv[1:]; "
        "asyncio.run(runpy.run_path(script)['worker'](role,float(seconds),int(topics),int(start)))"
    )
    cmd = [sys.executable, "-IB", "-c", bootstrap, str(SCRIPT), role, str(seconds), str(topics)]
    proc = subprocess.run(
        [*cmd, str(time.perf_counter_ns())],
        cwd=root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        timeout=seconds + 60,
        check=True,
    )
    result = json.loads(proc.stdout)
    if not isinstance(result, dict):
        raise RuntimeError(f"Invalid {role} worker output")
    return result


def summarize(samples: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Aggregate time, memory and utilization only. Keep correctness evidence per run."""
    from statistics import median

    result = {}

    def visit(rows: list[dict[str, Any]], prefix: str = "") -> None:
        for key, first in rows[0].items():
            values = [row[key] for row in rows]
            if isinstance(first, dict):
                visit(values, prefix + key + ".")
            elif key.endswith(("_ms", "_mib", "_pct_one_core")):
                result[prefix + key] = {"min": min(values), "median": median(values), "max": max(values)}

    visit(samples)
    return result


def main() -> None:
    from datetime import datetime, timezone
    from hashlib import sha256

    parser = argparse.ArgumentParser(description="Offline benchmark, JSON to stdout / 离线基准，输出 JSON")
    parser.add_argument("--runs", type=int, default=3, help="Fresh runs / 独立轮次 (1-20, default 3)")
    parser.add_argument(
        "--idle-seconds", type=float, default=5.0, help="Idle per service / 每个服务空闲秒数 (0.1-300, default 5)"
    )
    parser.add_argument("--topics", type=int, default=3, help="Concurrent Topics / 并发话题 (2-16, default 3)")
    args = parser.parse_args()
    if not 1 <= args.runs <= 20:
        parser.error("--runs must be 1-20")
    if not 0.1 <= args.idle_seconds <= 300:
        parser.error("--idle-seconds must be 0.1-300")
    if not 2 <= args.topics <= 16:
        parser.error("--topics must be 2-16")
    if sys.platform not in {"linux", "win32"}:
        parser.error("RSS measurement requires Linux or Windows")
    report: dict[str, Any] = {
        "schema_version": 1,
        "script_sha256": sha256(SCRIPT.read_bytes()).hexdigest(),
        "started_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "project_version": (ROOT / "VERSION").read_text(encoding="utf-8").strip(),
        "scope": "Offline. Real Center + Gateway + SQLite. Simulated Telegram, model catalog and engine. No inference.",
        "environment": environment(),
        "parameters": vars(args),
        "samples": [],
    }
    for _ in range(args.runs):
        with tempfile.TemporaryDirectory(prefix="codex-tg-benchmark-") as tmp:
            root = Path(tmp).resolve()
            center_dir, gateway_dir = root / "center", root / "gateway"
            center_dir.mkdir()
            gateway_dir.mkdir()
            report["samples"].append(
                {
                    "deployment_center": run_worker(center_dir, "deployment_center", args.idle_seconds, args.topics),
                    "gateway": run_worker(gateway_dir, "gateway", args.idle_seconds, args.topics),
                    "recovery": run_worker(gateway_dir, "recovery", args.idle_seconds, args.topics),
                }
            )
    report["summary"] = summarize(report["samples"])
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    from io import TextIOWrapper

    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, TextIOWrapper):
            stream.reconfigure(encoding="utf-8")
    main()
