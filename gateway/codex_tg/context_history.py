"""Bounded workspace-local compaction history; never store prompts or model output."""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from typing import Any

from .engine.protocol import CompactEvent, CompactOutcome, CompactResult
from .i18n import current_timezone, local_datetime, t
from .storage import UnifiedStorage


def _key(workspace_key: str, engine_id: str) -> str:
    return f"compact_history:{engine_id}:{workspace_key}"


def _entries(raw: str) -> list[dict[str, Any]]:
    try:
        entries = json.loads(raw)
    except ValueError:
        return []
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


async def record_compaction(
    storage: UnifiedStorage, workspace_key: str, engine_id: str, event: CompactEvent | CompactResult
) -> None:
    if event.outcome != CompactOutcome.COMPACTED:
        return
    key = _key(workspace_key, engine_id)
    usage = event.usage
    row = {
        "at": event.timestamp if isinstance(event, CompactEvent) else time.time(),
        "source": "engine" if isinstance(event, CompactEvent) else "manual",
        "tokens": usage.effective_total_tokens if usage else None,
    }

    def save() -> None:
        with storage.db.transaction() as conn:
            old = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            entries = _entries(old[0]) if old else []
            entries.insert(0, row)
            conn.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(entries[:10])),
            )

    try:
        await storage.db.run(save)
    except sqlite3.Error:
        logging.getLogger(__name__).warning("Unable to record compaction", exc_info=True)


async def recent_compactions(storage: UnifiedStorage, workspace_key: str, engine_id: str) -> list[str]:
    entries = _entries(await storage.db.aget_meta(_key(workspace_key, engine_id), "[]"))
    lines = []
    for row in entries[:5]:
        try:
            stamp = local_datetime(row["at"])
            # Old snapshots stored a rendered Chinese label instead of a source code.
            if row["source"] in ("manual", "手动请求"):
                source = t("runtime.compact_manual")
            elif row["source"] in ("engine", "引擎通知"):
                source = t("runtime.compact_engine")
            else:
                continue
            suffix = f" · {row['tokens']:,} tokens" if isinstance(row.get("tokens"), int) else ""
            lines.append(f"{stamp:%m-%d %H:%M} {current_timezone()} · {source}{suffix}")
        except (ValueError, KeyError, TypeError, OverflowError, OSError):
            continue
    return lines
