from __future__ import annotations

import importlib.metadata as metadata
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def codex_components() -> dict[str, Any]:
    from codex_cli_bin import bundled_codex_path
    runtime = Path(bundled_codex_path()).resolve()
    global_cli = shutil.which('codex')

    # Never execute a second, unrelated command discovered via PATH. The SDK
    # actually uses the pinned executable. Probe only that executable in a new
    # profile with no Telegram, provider, proxy or user configuration variables.
    with tempfile.TemporaryDirectory(prefix="codex-tg-runtime-") as private_home:
        env = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR") if name in os.environ}
        env.update(HOME=private_home, USERPROFILE=private_home, CODEX_HOME=private_home, PATH="", LANG="C.UTF-8")
        try:
            result = subprocess.run([str(runtime), "--version"], capture_output=True, text=True, timeout=10,
                                    cwd=private_home, env=env)
            version = result.stdout.strip() if result.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            version = ""
    sdk = metadata.version("openai-codex")
    package = metadata.version("openai-codex-cli-bin")
    same_binary = bool(global_cli and Path(global_cli).resolve() == runtime)
    return {
        "python": sys.executable, "sdk": sdk, "runtime_package": package,
        "runtime_path": str(runtime), "runtime_version": version,
        "cli_path": global_cli or "", "cli_version": version if same_binary else "",
        "cli_installation": "bundled" if same_binary else "external" if global_cli else "absent",
        "paired": sdk == package and version in {package, f"codex-cli {package}"},
    }


if __name__ == '__main__':
    if sys.argv[1:2] == ['--exec-codex']:
        from codex_cli_bin import bundled_codex_path
        binary = str(bundled_codex_path())
        os.execv(binary, [binary, *sys.argv[2:]])
    else:
        print(json.dumps(codex_components(), ensure_ascii=False))
