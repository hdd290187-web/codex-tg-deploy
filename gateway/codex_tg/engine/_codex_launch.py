"""Exec the pinned app-server with exactly the selected environment.

SDK 0.173 merges ``CodexConfig.env`` into the service environment. Its public
launch override lets this isolated interpreter remove inherited variables
without mutating global os.environ or putting secret values on the command line.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys


def main() -> None:
    keys = json.loads(sys.argv[1])
    command = sys.argv[2:]
    env = {key: os.environ[key] for key in keys}
    if os.name == "nt":
        # The Windows CRT exec family does not preserve quoted JSON/TOML argv.
        raise SystemExit(subprocess.call(command, env=env))
    os.execve(command[0], command, env)


if __name__ == "__main__":
    main()
