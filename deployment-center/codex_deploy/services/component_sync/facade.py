"""Unprivileged web-side facade for component status, check enqueue, and rollback enqueue."""
from __future__ import annotations

import json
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
from .signing import _read_and_verify_manifest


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

    def list_history(self, limit: int = 30) -> list[dict[str, Any]]:
        rows = self.db.list_component_releases(limit=limit)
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

        manifest = live["manifest"]
        codex_node = manifest.get("codex") if isinstance(manifest, dict) else None
        claude_node = manifest.get("claude") if isinstance(manifest, dict) else None

        current_release_id = (
            str(manifest.get("release_id"))
            if isinstance(manifest, dict) and manifest.get("release_id")
            else (str(active["id"]) if active else None)
        )
        current_codex = (
            str(codex_node.get("version"))
            if isinstance(codex_node, dict) and codex_node.get("version")
            else (str(active["codex_version"]) if active else None)
        )
        current_codex_cli = (
            str(codex_node.get("cli_version"))
            if isinstance(codex_node, dict) and codex_node.get("cli_version")
            else (str(active["codex_cli_version"]) if active else current_codex)
        )
        current_claude = (
            str(claude_node.get("version"))
            if isinstance(claude_node, dict) and claude_node.get("version")
            else (str(active["claude_version"]) if active else None)
        )
        published_at = (
            str(manifest.get("published_at"))
            if isinstance(manifest, dict) and manifest.get("published_at")
            else None
        )

        alert: dict[str, Any] | None = None
        if live["present"] and not live["signature_valid"]:
            alert = {
                "level": "error",
                "status": "SIGNATURE_INVALID",
                "job_id": None,
                "action": "verify",
                "summary": "线上 releases/components.json Ed25519 签名校验失败，请检查文件完整性或回退至历史稳定快照。",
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
                "release_id": current_release_id,
                "codex_version": current_codex,
                "codex_cli_version": current_codex_cli,
                "claude_version": current_claude,
                "published_at": published_at,
                "manifest_sha256": live["sha256"] or (str(active["manifest_sha256"]) if active else None),
                "manifest_present": bool(live["present"]),
                "signature_valid": bool(live["signature_valid"]),
                "source": str(active["source"]) if active else None,
                "activated_at": int(active["activated_at"]) if active and active["activated_at"] is not None else None,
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

    def request_check(self, requested_by: str = "web") -> dict[str, Any]:
        job = self.db.create_component_sync_job("check", requested_by=requested_by, status="PENDING")
        self._touch_trigger(str(job["id"]), "check")
        return job

    def request_rollback(self, release_id: str, requested_by: str = "web") -> dict[str, Any]:
        target_id = release_id.strip()
        if not target_id:
            raise ValueError("release_id 不能为空")
        record = self.db.get_component_release(target_id)
        if record is None:
            raise KeyError("目标组件版本不存在")
        if not str(record.get("archive_path") or "").strip():
            raise ValueError("目标组件版本缺少可回退的归档快照")
        job = self.db.create_component_sync_job(
            "rollback",
            requested_by=requested_by,
            target_release_id=target_id,
            status="PENDING",
        )
        self._touch_trigger(str(job["id"]), "rollback")
        return job
