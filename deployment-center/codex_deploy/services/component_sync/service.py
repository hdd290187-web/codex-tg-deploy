"""Privileged orchestration engine for upstream checks, verification, signing, and rollback."""
from __future__ import annotations

import base64
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...db import Database
from ...security import redact
from .models import (
    ComponentCandidate,
    SandboxVerifier,
    SyncOutcome,
    UpstreamFetcher,
    VerificationCheck,
    resolve_package_attr,
)
from .sandbox import IsolatedSandboxVerifier
from .signing import (
    _exclusive_file_lock,
    _read_and_verify_manifest,
    sign_and_publish_manifest,
    verify_and_restore_archive,
)
from .upstream import HttpUpstreamFetcher


class ComponentSyncEngine:
    """Privileged component sync engine holding ``release-private.pem`` for signing."""

    def __init__(
        self,
        db: Database,
        release_dir: Path,
        private_key_path: Path,
        public_key_path: Path,
        *,
        upstream_fetcher: UpstreamFetcher | None = None,
        sandbox_verifier: SandboxVerifier | None = None,
        lock_path: Path | None = None,
    ) -> None:
        self.db = db
        self.release_dir = release_dir
        self.private_key_path = private_key_path
        self.public_key_path = public_key_path
        self.upstream_fetcher: UpstreamFetcher = upstream_fetcher or HttpUpstreamFetcher()
        self.sandbox_verifier: SandboxVerifier = sandbox_verifier or IsolatedSandboxVerifier()
        self.lock_path = lock_path or (self.db.path.parent / "component-sync.lock")

    @property
    def history_dir(self) -> Path:
        return self.release_dir / "history"

    def verify_release_files(self) -> dict[str, Any]:
        read_fn = resolve_package_attr("_read_and_verify_manifest", _read_and_verify_manifest)
        return read_fn(self.release_dir, self.public_key_path)

    def _build_release_id(self, candidate: ComponentCandidate) -> str:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        base_id = f"{stamp}-codex-{candidate.codex.version}-claude-{candidate.claude.version}"
        if (
            self.db.get_component_release(base_id) is None
            and not (self.history_dir / f"components-{base_id}.json").exists()
        ):
            return base_id
        return f"{base_id}-{uuid.uuid4().hex[:6]}"

    def _is_already_live(self, candidate: ComponentCandidate) -> str | None:
        read_fn = resolve_package_attr("_read_and_verify_manifest", _read_and_verify_manifest)
        live = read_fn(self.release_dir, self.public_key_path)
        if not live["present"] or not live["signature_valid"]:
            return None
        manifest = live["manifest"]
        if not isinstance(manifest, dict):
            return None
        codex_node = manifest.get("codex")
        claude_node = manifest.get("claude")
        if not isinstance(codex_node, dict) or not isinstance(claude_node, dict):
            return None
        if (
            str(codex_node.get("version")) != candidate.codex.version
            or str(codex_node.get("cli_version")) != candidate.codex.cli_version
            or str(claude_node.get("version")) != candidate.claude.version
        ):
            return None

        sdk_node = codex_node.get("sdk")
        if not isinstance(sdk_node, dict) or str(sdk_node.get("sha256", "")).lower() != candidate.codex.sdk_wheel.sha256:
            return None

        cli_bin_node = codex_node.get("cli_bin")
        cli_wheels_node = cli_bin_node.get("wheels") if isinstance(cli_bin_node, dict) else None
        if not isinstance(cli_wheels_node, dict):
            return None
        for arch, wheel in candidate.codex.cli_wheels.items():
            live_wheel = cli_wheels_node.get(arch)
            if not isinstance(live_wheel, dict) or str(live_wheel.get("sha256", "")).lower() != wheel.sha256:
                return None

        claude_platforms_node = claude_node.get("platforms")
        if not isinstance(claude_platforms_node, dict):
            return None
        for plat, asset in candidate.claude.assets.items():
            live_asset = claude_platforms_node.get(plat)
            if not isinstance(live_asset, dict) or str(live_asset.get("sha256", "")).lower() != asset.sha256:
                return None

        active = self.db.active_component_release()
        manifest_rid = str(manifest.get("release_id") or "")
        if active is not None and str(active["id"]) == manifest_rid:
            return manifest_rid
        return None

    def run_check_job(
        self,
        job_id: str | None = None,
        *,
        requested_by: str = "cli",
        force: bool = False,
        codex_version: str | None = None,
        claude_version: str | None = None,
    ) -> SyncOutcome:
        if job_id is None:
            created = self.db.create_component_sync_job("check", requested_by=requested_by, status="RUNNING")
            jid = str(created["id"])
        else:
            jid = job_id
            self.db.mark_component_sync_job_running(jid)

        try:
            candidate = self.upstream_fetcher.fetch_latest(
                codex_version=codex_version,
                claude_version=claude_version,
            )
        except Exception as exc:
            safe_err = redact(f"上游组件巡检失败：{exc}")
            self.db.finish_component_sync_job(
                jid,
                "FAILED",
                error_summary=safe_err,
                log_summary=safe_err,
                checks=[],
            )
            return SyncOutcome(
                job_id=jid,
                action="check",
                status="FAILED",
                release_id=None,
                codex_version=codex_version,
                claude_version=claude_version,
                summary=safe_err,
                error=safe_err,
            )

        if not force:
            existing_id = self._is_already_live(candidate)
            if existing_id is not None:
                summary = (
                    f"已是最新稳定组件版本且全平台 SHA-256 与签名一致，跳过重复沙箱构建"
                    f"（Codex {candidate.codex.version} / Claude {candidate.claude.version}）"
                )
                short_check = VerificationCheck(
                    name="live_manifest_up_to_date",
                    passed=True,
                    detail=summary,
                )
                self.db.finish_component_sync_job(
                    jid,
                    "NO_UPDATE",
                    candidate_codex_version=candidate.codex.version,
                    candidate_claude_version=candidate.claude.version,
                    published_release_id=existing_id,
                    log_summary=summary,
                    checks=[short_check.to_dict()],
                )
                return SyncOutcome(
                    job_id=jid,
                    action="check",
                    status="NO_UPDATE",
                    release_id=existing_id,
                    codex_version=candidate.codex.version,
                    claude_version=candidate.claude.version,
                    summary=summary,
                    checks=(short_check,),
                )

        try:
            report = self.sandbox_verifier.verify(candidate)
        except Exception as exc:
            safe_err = redact(f"沙箱自检执行异常：{exc}")
            self.db.finish_component_sync_job(
                jid,
                "BLOCKED",
                candidate_codex_version=candidate.codex.version,
                candidate_claude_version=candidate.claude.version,
                error_summary=safe_err,
                log_summary=safe_err,
                checks=[],
            )
            return SyncOutcome(
                job_id=jid,
                action="check",
                status="BLOCKED",
                release_id=None,
                codex_version=candidate.codex.version,
                claude_version=candidate.claude.version,
                summary=safe_err,
                error=safe_err,
            )

        check_dicts = report.to_check_dicts()
        if not report.passed:
            safe_summary = redact(report.summary)
            self.db.finish_component_sync_job(
                jid,
                "BLOCKED",
                candidate_codex_version=candidate.codex.version,
                candidate_claude_version=candidate.claude.version,
                error_summary=safe_summary,
                log_summary=safe_summary,
                checks=check_dicts,
            )
            return SyncOutcome(
                job_id=jid,
                action="check",
                status="BLOCKED",
                release_id=None,
                codex_version=candidate.codex.version,
                claude_version=candidate.claude.version,
                summary=safe_summary,
                checks=report.checks,
                error=safe_summary,
            )

        try:
            release_id = self._build_release_id(candidate)
            manifest_bytes, manifest_sha256, signature, archive_rel = sign_and_publish_manifest(
                release_id=release_id,
                candidate=candidate,
                release_dir=self.release_dir,
                history_dir=self.history_dir,
                private_key_path=self.private_key_path,
                public_key_path=self.public_key_path,
            )
            now = int(time.time())
            self.db.upsert_component_release(
                release_id=release_id,
                codex_version=candidate.codex.version,
                codex_cli_version=candidate.codex.cli_version,
                claude_version=candidate.claude.version,
                manifest_json=manifest_bytes.decode("utf-8"),
                manifest_sha256=manifest_sha256,
                signature_b64=base64.b64encode(signature).decode("ascii"),
                archive_path=archive_rel,
                status="ACTIVE",
                source=candidate.source,
                verification_summary=report.summary,
                created_at=now,
                activated_at=now,
            )
            summary = (
                f"已自动签名发布组件快照 {release_id}"
                f"（Codex {candidate.codex.version} / Claude {candidate.claude.version}）"
            )
            self.db.finish_component_sync_job(
                jid,
                "SUCCEEDED",
                candidate_codex_version=candidate.codex.version,
                candidate_claude_version=candidate.claude.version,
                published_release_id=release_id,
                log_summary=summary,
                checks=check_dicts,
            )
            return SyncOutcome(
                job_id=jid,
                action="check",
                status="SUCCEEDED",
                release_id=release_id,
                codex_version=candidate.codex.version,
                claude_version=candidate.claude.version,
                summary=summary,
                checks=report.checks,
            )
        except Exception as exc:
            safe_err = redact(f"签名发布组件清单失败：{exc}")
            self.db.finish_component_sync_job(
                jid,
                "FAILED",
                candidate_codex_version=candidate.codex.version,
                candidate_claude_version=candidate.claude.version,
                error_summary=safe_err,
                log_summary=safe_err,
                checks=check_dicts,
            )
            return SyncOutcome(
                job_id=jid,
                action="check",
                status="FAILED",
                release_id=None,
                codex_version=candidate.codex.version,
                claude_version=candidate.claude.version,
                summary=safe_err,
                checks=report.checks,
                error=safe_err,
            )

    def run_rollback_job(
        self,
        release_id: str,
        *,
        job_id: str | None = None,
        requested_by: str = "cli",
    ) -> SyncOutcome:
        if job_id is None:
            created = self.db.create_component_sync_job(
                "rollback",
                requested_by=requested_by,
                target_release_id=release_id,
                status="RUNNING",
            )
            jid = str(created["id"])
        else:
            jid = job_id
            self.db.mark_component_sync_job_running(jid)

        record = self.db.get_component_release(release_id)
        if record is None:
            err = f"回退失败：未找到组件快照 {release_id}"
            self.db.finish_component_sync_job(jid, "FAILED", error_summary=err, log_summary=err)
            return SyncOutcome(
                job_id=jid,
                action="rollback",
                status="FAILED",
                release_id=None,
                codex_version=None,
                claude_version=None,
                summary=err,
                error=err,
            )

        try:
            verify_and_restore_archive(
                release_id=release_id,
                archive_path=str(record["archive_path"]),
                expected_sha256=str(record["manifest_sha256"]),
                release_dir=self.release_dir,
                public_key_path=self.public_key_path,
            )
            self.db.activate_component_release(release_id)

            checks = [
                VerificationCheck(
                    name="rollback_signature_and_hash",
                    passed=True,
                    detail=f"归档快照 {release_id} Ed25519 验签与 SHA-256 校验通过并已原子切换",
                )
            ]
            summary = (
                f"已回退至组件快照 {release_id}"
                f"（Codex {record['codex_version']} / Claude {record['claude_version']}）"
            )
            self.db.finish_component_sync_job(
                jid,
                "SUCCEEDED",
                candidate_codex_version=str(record["codex_version"]),
                candidate_claude_version=str(record["claude_version"]),
                published_release_id=release_id,
                log_summary=summary,
                checks=[c.to_dict() for c in checks],
            )
            return SyncOutcome(
                job_id=jid,
                action="rollback",
                status="SUCCEEDED",
                release_id=release_id,
                codex_version=str(record["codex_version"]),
                claude_version=str(record["claude_version"]),
                summary=summary,
                checks=tuple(checks),
            )
        except Exception as exc:
            safe_err = redact(f"回退组件快照失败：{exc}")
            checks = [VerificationCheck(name="rollback_signature_and_hash", passed=False, detail=safe_err)]
            self.db.finish_component_sync_job(
                jid,
                "FAILED",
                candidate_codex_version=str(record["codex_version"]),
                candidate_claude_version=str(record["claude_version"]),
                error_summary=safe_err,
                log_summary=safe_err,
                checks=[c.to_dict() for c in checks],
            )
            return SyncOutcome(
                job_id=jid,
                action="rollback",
                status="FAILED",
                release_id=None,
                codex_version=str(record["codex_version"]),
                claude_version=str(record["claude_version"]),
                summary=safe_err,
                checks=tuple(checks),
                error=safe_err,
            )

    def process_pending_jobs(
        self,
        *,
        check_if_empty: bool = False,
        requested_by: str = "timer",
    ) -> list[SyncOutcome]:
        outcomes: list[SyncOutcome] = []
        lock_fn = resolve_package_attr("_exclusive_file_lock", _exclusive_file_lock)
        with lock_fn(self.lock_path):
            while True:
                job = self.db.claim_next_pending_sync_job()
                if job is None:
                    break
                action = str(job["action"])
                jid = str(job["id"])
                req_by = str(job["requested_by"])
                if action == "rollback":
                    target_id = str(job.get("target_release_id") or "")
                    outcomes.append(self.run_rollback_job(target_id, job_id=jid, requested_by=req_by))
                else:
                    outcomes.append(self.run_check_job(job_id=jid, requested_by=req_by))

            if not outcomes and check_if_empty:
                outcomes.append(self.run_check_job(requested_by=requested_by))
        return outcomes
