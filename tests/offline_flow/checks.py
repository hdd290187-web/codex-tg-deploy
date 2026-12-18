"""The only program the simulated assistant can request. Reads one synthetic input in the VM workspace."""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path


def main() -> int:
    if (sys.platform != "linux" or not sys.flags.isolated or not sys.dont_write_bytecode or len(sys.argv) != 1
            or not os.geteuid() or Path.cwd() != Path("/var/lib/codex-tg/workspaces")):
        return 2
    path = Path("numbers.json")
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 256:
        return 3
    data = path.read_bytes()
    values = json.loads(data)
    if (values["uid"] != os.geteuid() or values["gid"] != os.getegid() or values["numbers"] != [2, 3, 5]
            or sum(values["numbers"]) != 10 or len(values["challenge"]) != 32):
        return 4
    if any(k in os.environ for k in ("CODEX_TG_API_KEY", "CODEX_TG_DELIVERY_TOKEN", "TELEGRAM_BOT_TOKEN", "OPENAI_API_KEY")):
        return 5
    print("OFFLINE_CHECK_OK_" + hashlib.sha256(data).hexdigest())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
