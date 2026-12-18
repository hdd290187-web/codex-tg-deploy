"""No Telegram or model network. The only subprocess runs a fixed, bundled test suite."""
from __future__ import annotations

import asyncio
import difflib
import os
import re
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from codex_tg.engine.protocol import (
    EngineCapabilities,
    EngineHealth,
    EngineId,
    EventCallback,
    SessionHandle,
    ToolActivityEvent,
    ToolActivityKind,
    ToolActivityStatus,
    TurnRequest,
    TurnResult,
    TurnStatus,
    dispatch_event,
)

SAMPLE = Path(__file__).resolve().parents[3] / "examples" / "maintenance"
EXPECTED_TESTS = {"test_blank_fields", "test_deduplicates", "test_trim"}
CHECK_ARGS = ("-I", "-B", "-S", "-X", "utf8", "checks.py")
REPAIR = ('value.split(",")}', 'value.split(",") if part.strip()}')


@dataclass(frozen=True)
class TestRun:
    exit_code: int
    count: int
    failures: int
    log: str

    def is_complete(self) -> bool:
        names = re.findall(r"^(test_\w+) \(", self.log, re.MULTILINE)
        return self.count == len(EXPECTED_TESTS) == len(names) and set(names) == EXPECTED_TESTS


async def run_checks(repo: Path) -> TestRun:
    # Do not inherit API keys, PYTHONPATH, plugin hooks or executable search paths.
    env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR"}}
    env.update({"HOME": str(repo), "TMPDIR": str(repo), "TEMP": str(repo), "TMP": str(repo)})
    child = await asyncio.create_subprocess_exec(
        sys.executable, *CHECK_ARGS, cwd=repo, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        output, _ = await asyncio.wait_for(child.communicate(), 15)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    log = output.decode("utf-8", "replace").replace(str(repo), "sample").replace("\r\n", "\n")
    count = re.search(r"^Ran (\d+) tests? in ", log, re.MULTILINE)
    failed = re.search(r"^FAILED \(failures=(\d+)\)$", log, re.MULTILINE)
    if not count or not (failed or log.rstrip().endswith("\nOK")):
        raise RuntimeError("Unexpected sample test output")
    return TestRun(int(child.returncode or 0), int(count[1]), int(failed[1]) if failed else 0, log)


class LocalTelegram:
    """Retain exactly what the gateway sent, including edits to the same card."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.card = ""
        self.report = b""
        self.edits = 0
        self.sent: list[str] = []

    def _clean(self, text: str) -> str:
        text = text.replace("[REDACTED]" + os.sep + "sample", "sample")
        return text.replace(str(self.directory), "sample").replace(str(self.directory.parent), "[demo]")

    async def send(self, chat_id: int, text: str, **kwargs: Any) -> list[int]:
        self.sent.append(self._clean(text))
        return [len(self.sent)]

    async def send_keyboard(self, chat_id: int, text: str, keyboard: Any, **kwargs: Any) -> int:
        self.card = self._clean(text)
        return 100

    async def edit_keyboard(self, chat_id: int, message_id: int, text: str, keyboard: Any, **kwargs: Any) -> None:
        self.edits += 1
        self.card = self._clean(text)

    async def send_document(self, chat_id: int, path: Path, caption: str, **kwargs: Any) -> dict[str, Any]:
        # Only the single verified vault copy delivered to this local Telegram peer is downloadable.
        vault = self.directory.parent / "data" / "delivered-files"
        if (chat_id != 1 or path.name != "report.txt" or not path.resolve(strict=True).is_relative_to(vault)
                or path.stat().st_size > 64 * 1024):
            raise ValueError("Invalid demo delivery")
        self.report = path.read_bytes()
        return {"message_id": 101, "document": {"file_id": "demo-report"}}

    async def close(self) -> None:
        pass


class DemoEngine:
    """The one allowed maintenance exercise has no prompt-to-command conversion."""

    engine_id: EngineId = "codex"
    capabilities = EngineCapabilities(
        engine_id="codex", display_name="Demo", baseline_version="sample",
        supports_native_goal=False, supports_live_steer=False, supports_native_compact=False,
        supports_auto_compact=False, supports_subagent_tracking=False, supports_plan_steps=False,
        supports_websockets=False, supports_mcp=False, supported_efforts=(),
    )

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.stage = "ready"
        self.before: TestRun | None = None
        self.after: TestRun | None = None
        self.patch = ""
        self.deliver: Callable[[Path, int], Awaitable[None]] | None = None
        self.messages: dict[str, str] = {}

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def health_check(self) -> EngineHealth:
        return EngineHealth(healthy=True, detail="Demo")

    async def create_session(self, *, cwd: str, workspace_key: str, **kwargs: Any) -> SessionHandle:
        if Path(cwd).resolve() != self.repo.resolve():
            raise ValueError("Demo workspace changed")
        return SessionHandle(engine_id="codex", session_id="demo", cwd=cwd, workspace_key=workspace_key)

    async def resume_session(self, session_id: str, **kwargs: Any) -> SessionHandle:
        return await self.create_session(**kwargs)

    async def _unsupported(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise ValueError("Unavailable in Demo")

    run_goal = steer = pause_goal = clear_goal = compact = _unsupported

    async def interrupt(self, *args: Any, **kwargs: Any) -> bool:
        return False

    async def run_turn(self, request: TurnRequest, *, on_event: EventCallback | None = None) -> TurnResult:
        if Path(request.session.cwd).resolve() != self.repo or request.attachments:
            raise ValueError("Invalid demo input")

        async def step(name: str, *, finished: bool = False, code: int | None = None) -> None:
            self.stage = name
            editing = name == "patch"
            status = ToolActivityStatus.IN_PROGRESS
            if finished:
                status = ToolActivityStatus.FAILED if code else ToolActivityStatus.COMPLETED
            await dispatch_event(on_event, ToolActivityEvent(
                session_id="demo", activity_id=name, name="Demo", status=status,
                kind=ToolActivityKind.FILE_EDIT if editing else ToolActivityKind.COMMAND,
                file_paths=("labels.py",) if editing else (),
                command=None if editing else "python " + " ".join(CHECK_ARGS), exit_code=code,
            ))
            if not finished:
                # Give the reader time to see the running card as it changes.
                await asyncio.sleep(0.65)

        await step("before")
        for name in ("checks.py", "labels.py"):
            source = SAMPLE / name
            if source.is_symlink() or not source.is_file() or source.stat().st_size > 8192:
                raise ValueError("Invalid bundled sample")
            target = self.repo / name
            if target.is_symlink():
                raise ValueError("Unexpected sample path")
            with target.open("xb") as output:
                output.write(source.read_bytes())
        self.before = await run_checks(self.repo)
        if (not self.before.is_complete() or self.before.exit_code != 1 or self.before.failures != 1
                or "FAIL: test_blank_fields" not in self.before.log):
            raise RuntimeError("Expected sample regression was not reproduced")
        await step("before", finished=True, code=self.before.exit_code)
        await step("patch")
        path = self.repo / "labels.py"
        old = path.read_text(encoding="utf-8")
        if old.count(REPAIR[0]) != 1:
            raise ValueError("Sample has changed")
        new = old.replace(*REPAIR)
        self.patch = "".join(difflib.unified_diff(
            old.splitlines(keepends=True), new.splitlines(keepends=True), "a/labels.py", "b/labels.py", n=1,
        ))
        path.write_text(new, encoding="utf-8", newline="\n")
        await step("patch", finished=True)
        await step("after")
        self.after = await run_checks(self.repo)
        if (not self.after.is_complete() or self.after.exit_code or self.after.count != self.before.count
                or self.after.failures):
            raise RuntimeError("Sample verification failed")
        await step("after", finished=True, code=self.after.exit_code)
        report = self.messages["reportBody"].format(
            before=self.before.log, beforeCode=self.before.exit_code, patch=self.patch,
            after=self.after.log, afterCode=self.after.exit_code,
        )
        destination = self.repo / "report.txt"
        with destination.open("xb") as output:
            output.write(report.encode("utf-8"))
        if self.deliver is None:
            raise RuntimeError("Demo delivery unavailable")
        await self.deliver(destination, int(request.metadata["task_id"]))
        self.stage = "done"
        summary = self.messages["response"].format(count=self.after.count)
        return TurnResult(engine_id="codex", session_id="demo", turn_id="demo-turn", status=TurnStatus.COMPLETED,
                          final_text=summary)
