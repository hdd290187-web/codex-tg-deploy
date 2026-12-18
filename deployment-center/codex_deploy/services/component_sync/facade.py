"""Unprivileged web-side facade for component status, check enqueue, and rollback enqueue."""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from ...config import Settings
from ...db import Database
from ...security import atomic_write_bytes, redact
from .models import (
    CLAUDE_BASELINE_VERSION,
    CODEX_BASELINE_VERSION,
    resolve_package_attr,
)
from .signing import _read_and_verify_manifest, history_directory, matches_record, read_verified_archive


class ComponentSyncFacade:
    """Unprivileged web-side facade for component status, check enqueue, and rollback enqueue.

    Strictly isolated from ``release-private.pem`` and never writes into ``releases/``.
    """

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    def verify_live_components_manifest(self) -> dict[str, Any]:
        read_fn = resolve_package_attr("_read_and_verify_manifest", _read_and_verify_manifest)
        return read_fn(self.settings.release_dir, self.settings.signing_public_key_path)

    def _touch_trigger(self, job_id: str, action: str) -> None:
        payload = json.dumps(
            {"job_id": job_id, "action": action, "at": int(time.time())},
            separators=(",", ":"),
        ).encode("utf-8")
        write_fn = resolve_package_attr("atomic_write_bytes", atomic_write_bytes)
        write_fn(self.settings.trigger_path, payload, mode=0o660)

    def _available(self, record: dict[str, Any]) -> bool:
        try:
            read_verified_archive(self.settings.release_dir, self.settings.signing_public_key_path, record)
        except (OSError, RuntimeError):
            return False
        return True

    def list_history(self, limit: int = 30) -> list[dict[str, Any]]:
        # Retention removes files, never audit rows. Apply the display limit after verification.
        try:
            history = history_directory(self.settings.release_dir)
            remaining = {path.stem.removeprefix("components-") for path in history.glob("components-*.json")}
        except (OSError, RuntimeError):
            return []
        rows: list[dict[str, Any]] = []
        offset = 0
        while remaining and len(rows) < limit:
            page = self.db.list_component_releases(limit=32, offset=offset)
            for item in page:
                if item["id"] not in remaining:
                    continue
                remaining.remove(item["id"])
                if self._available(item):
                    rows.append(item)
                    if len(rows) == limit:
                        break
            if len(page) < 32:
                break
            offset += len(page)
        return [
            {
                "id": str(item["id"]),
                "codex_version": str(item["codex_version"]),
                "codex_cli_version": str(item["codex_cli_version"]),
                "claude_version": str(item["claude_version"]),
                "manifest_sha256": str(item["manifest_sha256"]),
                "status": str(item["status"]),
                "source": str(item["source"]),
                "verification_summary": redact(str(item.get("verification_summary") or "")),
                "created_at": int(item["created_at"]),
                "activated_at": int(item["activated_at"]) if item["activated_at"] is not None else None,
                "is_active": str(item["status"]) == "ACTIVE",
            }
            for item in rows
        ]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        return self.db.get_component_sync_job(job_id)

    def get_status(self) -> dict[str, Any]:
        live = self.verify_live_components_manifest()
        active = self.db.active_component_release()
        history = self.list_history(limit=20)
        jobs = self.db.list_component_sync_jobs(limit=15)
        latest_job = jobs[0] if jobs else None

        consistent = matches_record(live, active)
        expected = active is not None or live["present"] or (self.settings.release_dir / "components.json.sig").exists()
        current = active if consistent else None
        manifest = live["manifest"] if consistent else None
        alert: dict[str, Any] | None = None
        if expected and not consistent:
            invalid_signature = live["present"] and not live["signature_valid"]
            alert = {
                "level": "error",
                "status": "SIGNATURE_INVALID" if invalid_signature else "STATE_MISMATCH",
                "job_id": None,
                "action": "verify",
                "summary": (
                    "线上 releases/components.json Ed25519 签名校验失败，请检查文件完整性或回退至历史稳定快照。"
                    if invalid_signature else "线上组件清单与数据库激活记录不一致，请运行组件同步服务核对。"
                ),
                "candidate_codex_version": None,
                "candidate_claude_version": None,
                "checks": [],
                "created_at": int(time.time()),
                "completed_at": None,
            }
        elif latest_job is not None and str(latest_job.get("status")) in {"BLOCKED", "FAILED"}:
            status_val = str(latest_job["status"])
            alert = {
                "level": "warning" if status_val == "BLOCKED" else "error",
                "status": status_val,
                "job_id": str(latest_job["id"]),
                "action": str(latest_job["action"]),
                "summary": redact(
                    str(latest_job.get("error_summary") or "组件更新检查未通过，线上稳定基线保持不变")
                ),
                "candidate_codex_version": latest_job.get("candidate_codex_version"),
                "candidate_claude_version": latest_job.get("candidate_claude_version"),
                "checks": latest_job.get("checks", []),
                "created_at": int(latest_job["created_at"]),
                "completed_at": (
                    int(latest_job["completed_at"]) if latest_job.get("completed_at") is not None else None
                ),
            }

        return {
            "current": {
                "release_id": current["id"] if current else None,
                "codex_version": current["codex_version"] if current else None,
                "codex_cli_version": current["codex_cli_version"] if current else None,
                "claude_version": current["claude_version"] if current else None,
                "published_at": manifest.get("published_at") if manifest else None,
                "manifest_sha256": live["sha256"],
                "manifest_present": bool(live["present"]),
                "signature_valid": consistent,
                "source": current["source"] if current else None,
                "activated_at": current["activated_at"] if current else None,
            },
            "baseline": {
                "codex_version": CODEX_BASELINE_VERSION,
                "claude_version": CLAUDE_BASELINE_VERSION,
            },
            "latest_job": latest_job,
            "alert": alert,
            "history": history,
            "recent_jobs": jobs,
            "pending_jobs": sum(1 for item in jobs if str(item.get("status")) in {"PENDING", "RUNNING"}),
        }

    def _enqueue(self, action: str, requested_by: str, target: str | None = None) -> dict[str, Any]:
        # The signer claims jobs with BEGIN IMMEDIATE. Even if systemd wakes it
        # during the write it cannot claim this job until the trigger succeeds.
        job: dict[str, Any] | None = None
        try:
            with self.db.component_transaction() as conn:
                job = self.db.create_component_sync_job(
                    action, requested_by=requested_by, target_release_id=target, status="PENDING", connection=conn,
                )
                self._touch_trigger(str(job["id"]), action)
        except (OSError, sqlite3.Error):
            # COMMIT can succeed before a connection error reaches the caller.
            # Never report a rejected rollback if the durable job is observable.
            if job is not None:
                observed = self.db.get_component_sync_job(str(job["id"]))
                if observed is not None:
                    return observed
            raise
        return job

    def request_check(self, requested_by: str = "web") -> dict[str, Any]:
        return self._enqueue("check", requested_by)

    def request_rollback(self, release_id: str, requested_by: str = "web") -> dict[str, Any]:
        target_id = release_id.strip()
        if not target_id:
            raise ValueError("release_id 不能为空")
        record = self.db.get_component_release(target_id)
        if record is None:
            raise KeyError("目标组件版本不存在")
        if not self._available(record):
            raise ValueError("目标组件版本缺少可回退的归档快照")
        return self._enqueue("rollback", requested_by, target_id)
