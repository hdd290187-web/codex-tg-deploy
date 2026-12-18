"""Private-network HTTP fixtures for the disposable systemd guest. Runs without sudo privileges."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING or __package__:
    from . import api, tool
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from offline_flow import api, tool

CONTROL = Path("/run/codex-tg-test")


class GatedEvidence(api.Evidence):
    # The source installer and the Gateway each inspect an empty webhook queue.
    required_empty_hooks = 2

    def updates_released(self) -> bool:
        # Polls before the installation and process checks do not count as the
        # empty post-installation poll. The next poll can receive the new update.
        return (CONTROL / "release").is_file()


def sandbox_reason(output: str) -> str:
    text = output.lower()
    for clue, reason in (("rtm_newaddr", "SANDBOX_LOOPBACK_DENIED"), ("uid map", "SANDBOX_UID_MAPPING"),
                         ("uid_map", "SANDBOX_UID_MAPPING"), ("user namespace", "SANDBOX_USER_NAMESPACE"),
                         ("creating new namespace", "SANDBOX_NAMESPACE_CREATION"),
                         ("read-only file system", "SANDBOX_READ_ONLY"), ("mount", "SANDBOX_MOUNT_DENIED"),
                         ("apparmor", "SANDBOX_APPARMOR"), ("seccomp", "SANDBOX_SECCOMP"),
                         ("bwrap", "SANDBOX_BWRAP_DENIED")):
        if clue in text:
            return reason
    return "SANDBOX_DENIED"


class ToolEvidence(GatedEvidence):
    prompt = api.CHECK_PROMPT
    final = api.CHECK_FINAL
    expected_requests = 2

    def __init__(self, digest: str) -> None:
        super().__init__()
        self.digest = digest
        self.name = ""

    def response(self, body: dict[str, Any]) -> tuple[bytes, bytes]:
        if not self.requests:
            if not api.fixed_request(body, prompt=self.prompt):
                raise ValueError
            try:
                self.name = tool.select_tool(body)
            except ValueError:
                self.error = "NO_SUPPORTED_TOOL"
                raise
            self.requests = 1
            return tool.function_stream(self.name), b""
        if not self.digest:
            self.digest = (CONTROL / "expected").read_text("ascii")
        if self.requests != 1 or not tool.verified(body, self.name, self.digest):
            items = body.get("input")
            output = items[-1].get("output") if isinstance(items, list) and items and isinstance(items[-1], dict) else None
            self.error = "INVALID_TOOL_RECEIPT"
            if isinstance(output, str) and any(word in output.lower() for word in (
                    "bwrap", "failed to create namespace", "operation not permitted", "sandbox error")):
                self.error = sandbox_reason(output)
            raise ValueError
        self.requests = 2
        return api.stream(self.final)


def wait_for_claim(number: int) -> bool:
    print("REQUEST", flush=True)
    end = time.monotonic() + 20
    while time.monotonic() < end:
        if (CONTROL / f"observed-{number}").is_file():
            return True
        time.sleep(0.05)
    return False


def serve() -> int:
    if sys.platform != "linux":
        return 3
    if sys.argv[1:] not in (["systemd"], ["systemd-tool"]) or not api.offline() or not os.geteuid() or not CONTROL.is_dir():
        return 3
    server = api.Fixtures(18765)
    state = (ToolEvidence("") if sys.argv[1] == "systemd-tool"
             else GatedEvidence())
    server.installed = True
    server.state = state
    server.task_running = lambda: wait_for_claim(state.requests)
    try:
        server.start()
        print("READY", flush=True)
        completed = False
        deadline = time.monotonic() + 920
        while time.monotonic() < deadline:
            if state.error:
                print(state.error, flush=True)
                return 7
            if state.terminal == "ERROR":
                print("TASK_FAILED", flush=True)
                return 6
            if not completed and state.complete():
                completed = True
                print("RECEIVED", flush=True)
            if (CONTROL / "stop").is_file():
                break
            time.sleep(0.05)
    finally:
        server.close()
    print("DENIED", state.memory_denied, flush=True)
    return 0 if state.complete() else 14


if __name__ == "__main__":
    try:
        raise SystemExit(serve())
    except Exception:
        raise SystemExit(7) from None
