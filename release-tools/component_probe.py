"""One public candidate per systemd socket connection. Only the parent can sign."""

from __future__ import annotations

import hashlib
import json
import socket
import sys
from dataclasses import asdict
from pathlib import Path
from typing import BinaryIO

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "deployment-center"), str(ROOT / "gateway")]

from codex_deploy.services.component_sync import (  # noqa: E402
    ClaudeBinaryAsset,
    ClaudeReleaseCandidate,
    CodexReleaseCandidate,
    ComponentCandidate,
    IsolatedSandboxVerifier,
    SandboxVerifier,
    VerificationCheck,
    VerificationReport,
    WheelAsset,
)

SOCKET = "/run/codex-deploy-component-probe.sock"
MAX_MESSAGE = 64 * 1024
REQUIRED = {
    "codex_manifest_pairing",
    "codex_sdk_protocol_symbols",
    "codex_cli_and_config_smoke",
    "claude_manifest_integrity",
    "claude_cli_smoke",
    "claude_v3_settings_validation",
}


def _read(stream: BinaryIO) -> bytes:
    raw = stream.readline(MAX_MESSAGE + 1)
    if len(raw) > MAX_MESSAGE or not raw.endswith(b"\n"):
        raise ValueError("PROBE_INVALID_MESSAGE")
    return raw


def _request(candidate: ComponentCandidate) -> bytes:
    return json.dumps(asdict(candidate), sort_keys=True, separators=(",", ":")).encode() + b"\n"


def serve_once(reader: BinaryIO, writer: BinaryIO, verifier: SandboxVerifier) -> None:
    """Invoked by systemd under a dynamic UID. Never deserialize executable objects."""
    raw = _read(reader)
    obj = json.loads(raw)
    codex = obj["codex"]
    claude = obj["claude"]
    candidate = ComponentCandidate(
        codex=CodexReleaseCandidate(
            version=codex["version"],
            cli_version=codex["cli_version"],
            sdk_wheel=WheelAsset(**codex["sdk_wheel"]),
            cli_wheels={arch: WheelAsset(**asset) for arch, asset in codex["cli_wheels"].items()},
        ),
        claude=ClaudeReleaseCandidate(
            version=claude["version"],
            base_url=claude["base_url"],
            assets={platform: ClaudeBinaryAsset(**asset) for platform, asset in claude["assets"].items()},
        ),
        source=obj["source"],
    )
    if _request(candidate) != raw:
        raise ValueError("PROBE_INVALID_CANDIDATE")
    report = verifier.verify(candidate)
    result = {"candidate": hashlib.sha256(raw).hexdigest(), "report": asdict(report)}
    writer.write(json.dumps(result, ensure_ascii=False).encode("utf-8") + b"\n")
    writer.flush()


def _report(request: bytes, raw: bytes) -> VerificationReport:
    obj = json.loads(raw)
    report = obj["report"]
    checks = tuple(VerificationCheck(**row) for row in report["checks"])
    if (
        obj["candidate"] != hashlib.sha256(request).hexdigest()
        or not isinstance(report["summary"], str)
        or len(checks) != len(REQUIRED)
        or {c.name for c in checks} != REQUIRED
        or any(
            type(c.passed) is not bool or type(c.duration_ms) is not int or not isinstance(c.detail, str)
            for c in checks
        )
        or report["passed"] is not all(c.passed for c in checks)
    ):
        raise ValueError("PROBE_INVALID_REPORT")
    return VerificationReport(report["passed"], checks, report["summary"])


class ProbeClient:
    """A missing or failed isolated worker must block signing. Never probe in this process."""

    def verify(self, candidate: ComponentCandidate) -> VerificationReport:
        request = _request(candidate)
        if len(request) > MAX_MESSAGE:
            raise RuntimeError("PROBE_INVALID_CANDIDATE")
        family = getattr(socket, "AF_UNIX", None)
        if family is None:
            raise RuntimeError("ISOLATED_COMPONENT_PROBE_UNAVAILABLE")
        try:
            with socket.socket(family, socket.SOCK_STREAM) as client:
                client.settimeout(1000)
                client.connect(SOCKET)
                client.sendall(request)
                client.shutdown(socket.SHUT_WR)
                with client.makefile("rb") as stream:
                    return _report(request, _read(stream))
        except (OSError, TypeError, KeyError, ValueError):
            raise RuntimeError("ISOLATED_COMPONENT_PROBE_FAILED") from None


if __name__ == "__main__":
    try:
        serve_once(sys.stdin.buffer, sys.stdout.buffer, IsolatedSandboxVerifier(allow_local_codex_shortcut=False))
    except Exception:
        # A service protocol failure must not echo any candidate or process output.
        raise SystemExit("ISOLATED_COMPONENT_PROBE_FAILED") from None
