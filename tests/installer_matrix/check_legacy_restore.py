"""Independent checks of the v3.2.0 data in matrix scenario F."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate credential field")
    return fields


def verify_restored_credentials(original: bytes, restored: bytes) -> None:
    """Allow exactly one fresh disabled Claude binding on the managed restore."""
    old = json.loads(original, object_pairs_hook=_unique_fields)
    new = json.loads(restored, object_pairs_hook=_unique_fields)
    assert set(old["active"]) == {"codex"} and old["active"]["codex"] in old["versions"]
    assert new.keys() == old.keys() == {"active", "versions"}, "Unexpected vault fields"
    ref = new["active"].get("claude")
    assert isinstance(ref, str) and re.fullmatch(r"[0-9a-f]{32}", ref) and ref not in old["versions"], "Invalid Claude revision"
    assert new["active"] == {**old["active"], "claude": ref}, "Changed active credentials"
    assert new["versions"].keys() == old["versions"].keys() | {ref}, "Changed credential history"
    for revision, entry in old["versions"].items():
        assert new["versions"][revision] == entry, "Changed historical credential fields"
    assert new["versions"][ref] == {"engine": "claude", "auth": "unconfigured"}, "Claude must remain disabled"


def verify_history(db: sqlite3.Connection, project: Path) -> None:
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert db.execute("SELECT value FROM meta WHERE key='matrix-v320'").fetchone() == ("retained",)
    assert db.execute("SELECT final_response FROM tasks WHERE text='legacy task'").fetchall() == [("preserved output",)]
    assert db.execute("SELECT bound_by_user_id,active FROM authorized_groups WHERE chat_id=-10007").fetchone() == (10001, 1)
    for key, expected in (
        ("dm:10001", (10001, None, "dm", "codex", str(project), "thread-v320")),
        ("topic:-10007:12", (-10007, 12, "topic", "claude", str(project / "topic"), "topic-v320")),
    ):
        assert db.execute(
            "SELECT chat_id,topic_id,mode,engine,cwd,session_id FROM workspaces WHERE workspace_key=?", (key,)
        ).fetchone() == expected, key
        for prefix, value in (("locale:", "zh-CN"), ("timezone:", "Asia/Shanghai")):
            assert db.execute("SELECT value FROM meta WHERE key=?", (prefix + key,)).fetchone() == (value,), prefix + key
    for cwd, session in ((project, "thread-v320"), (project / "previous", "previous-v320")):
        assert db.execute(
            "SELECT session_id FROM dm_cwd_sessions WHERE chat_id=10001 AND engine='codex' AND cwd=?", (str(cwd),)
        ).fetchone() == (session,), "Lost a v3.2.0 directory mapping"
