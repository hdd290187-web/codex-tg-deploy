"""Privileged orchestration engine for upstream checks, verification, signing, and rollback."""
from __future__ import annotations

import base64
import json
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...db import Database
from ...security import atomic_write_bytes, redact
from .models import (
    LOG,
    ComponentCandidate,
    SandboxVerifier,
    SyncOutcome,
    UpstreamFetcher,
    VerificationCheck,
    resolve_package_attr,
)
from .sandbox import IsolatedSandboxVerifier
from .signing import (
    LIVE_FILES,
    PENDING_SWITCH,
    _ensure_public_dir,
    _exclusive_file_lock,
    _read_and_verify_manifest,
    _read_file,
    archive_paths,
    matches_record,
    read_verified_archive,
    restore_saved_pair,
    save_live_pair,
    saved_pair,
    sign_and_archive_manifest,
    sync_directory,
    write_live_pair,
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
            and not any(path.exists() for path in archive_paths(self.release_dir, base_id))
        ):
            return base_id
        return f"{base_id}-{uuid.uuid4().hex[:6]}"

    @property
    def _intent(self) -> Path:
        return self.release_dir / PENDING_SWITCH

    def _record_intent(self, job_id: str | None, previous: str | None, target: str, publish: bool) -> None:
        # Only the signer can write here. Retention takes .gateway-release.lock
        # first and then checks this intent, so it cannot prune either side.
        if self._intent.exists():
            raise RuntimeError("上次组件切换尚未恢复")
        payload = {"job": job_id, "previous": previous, "target": target, "publish": publish}
        atomic_write_bytes(self._intent, json.dumps(payload).encode("utf-8"), mode=0o600)
        sync_directory(self.release_dir)
        if (self.release_dir / ".gateway-release.lock").exists():
            self._intent.unlink()
            raise RuntimeError("发布目录正在维护，请稍后重试")

    def _clear_intent(self) -> None:
        for path in saved_pair(self.release_dir):
            path.unlink(missing_ok=True)
        self._intent.unlink()
        sync_directory(self.release_dir)

    def _reconcile(self) -> bool:
        """Run under the signer lock, before fetching anything, even for an idle queue.

        SQLite commits ACTIVE and SUCCEEDED together. A signed but uncommitted
        pointer must never be promoted on the strength of its signature alone.
        Return whether a pending switch was already committed.
        """
        active = self.db.active_component_release()
        active_id = str(active["id"]) if active else None
        live = self.verify_release_files()
        consistent = matches_record(live, active)
        if not self._intent.exists():
            if active is None:
                if live["present"] or (self.release_dir / "components.json.sig").exists():
                    raise RuntimeError("组件清单缺少数据库激活记录，已停止自动切换")
                return False
            if consistent:
                return False
            # A torn pair from an earlier release of the signer has no intent.
            self._record_intent(None, active_id, str(active["id"]), False)

        intent = json.loads(_read_file(self._intent, 4096))
        target = str(intent["target"])
        job_id = intent["job"]
        job = self.db.get_component_sync_job(job_id) if job_id else None
        if job_id and job is None:
            raise RuntimeError("组件切换缺少对应任务，已停止自动切换")
        committed = job is not None and job["status"] == "SUCCEEDED"
        if active_id != (target if committed else intent["previous"]) or (
            committed and job is not None and job["published_release_id"] != target
        ):
            raise RuntimeError("组件切换记录与数据库不一致，已停止自动切换")
        if active and not consistent:
            if job and not committed and any(path.exists() for path in saved_pair(self.release_dir)):
                restore_saved_pair(self.release_dir, self.public_key_path, active)
            else:
                pair = read_verified_archive(self.release_dir, self.public_key_path, active)
                write_live_pair(self.release_dir, *pair)
            if not matches_record(self.verify_release_files(), active):
                raise RuntimeError("恢复组件快照后核对失败")
        if not committed:
            self._discard_uncommitted(target, publish=intent["publish"], empty=active is None)
        if job and job["status"] == "RUNNING":
            self.db.finish_component_sync_job(job_id, "FAILED", error_summary="组件切换中断，已恢复至上次提交状态")
        self._clear_intent()
        return committed

    def _discard_uncommitted(self, target: str, *, publish: bool, empty: bool) -> None:
        if not publish and not empty:
            return
        archive = archive_paths(self.release_dir, target)
        if empty:
            # Interrupted first activation. Only remove files owned by this switch.
            for name, source in zip(LIVE_FILES, archive, strict=True):
                path = self.release_dir / name
                if path.exists():
                    if _read_file(path) != _read_file(source):
                        raise RuntimeError("首次发布中断，组件文件与待撤销归档不一致")
                    path.unlink()
            sync_directory(self.release_dir)
        if publish:
            # Never remove a rollback target or an archive already owned by SQLite.
            if self.db.get_component_release(target) is not None:
                raise RuntimeError("待撤销的组件归档已有数据库记录")
            for path in archive:
                path.unlink(missing_ok=True)
            if self.history_dir.exists():
                sync_directory(self.history_dir)

    @contextmanager
    def _switch(self, jid: str, target: str, *, publish: bool) -> Iterator[sqlite3.Connection]:
        _ensure_public_dir(self.release_dir)
        previous = self.db.active_component_release()
        if publish and (
            self.db.get_component_release(target) or any(path.exists() for path in archive_paths(self.release_dir, target))
        ):
            raise RuntimeError("组件归档快照已存在")
        self._record_intent(jid, str(previous["id"]) if previous else None, target, publish)
        try:
            with self.db.component_transaction() as conn:
                # Stage the release and job in SQLite before exposing any new live bytes.
                yield conn
                active = self.db.active_component_release(connection=conn)
                if not active or active["id"] != target:
                    raise RuntimeError("组件激活记录与目标不一致")
                pair = read_verified_archive(self.release_dir, self.public_key_path, active)
                if previous:
                    save_live_pair(self.release_dir, self.public_key_path, previous)
                write_live_pair(self.release_dir, *pair)
                if not matches_record(self.verify_release_files(), active):
                    raise RuntimeError("组件切换后清单、签名与数据库不一致")
        except Exception:
            if self._reconcile():
                return  # SQLite committed but closing the transaction reported an error.
            raise
        # The commit is final. A failed unlink is retried on the next signer run
        # and must never turn an already committed job into a FAILED job.
        try:
            self._clear_intent()
        except OSError:
            LOG.warning("组件已提交，待下次同步清理切换记录")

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
        if matches_record(live, active):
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
            self._reconcile()
            self.db.fail_interrupted_component_jobs(except_id=jid)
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
            with self._switch(jid, release_id, publish=True) as conn:
                manifest_bytes, manifest_sha256, signature, archive_rel = sign_and_archive_manifest(
                    release_id=release_id,
                    candidate=candidate,
                    release_dir=self.release_dir,
                    history_dir=self.history_dir,
                    private_key_path=self.private_key_path,
                    public_key_path=self.public_key_path,
                )
                now = int(time.time())
                self.db.upsert_component_release(
                    connection=conn,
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
                    connection=conn,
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
            self._reconcile()
            self.db.fail_interrupted_component_jobs(except_id=jid)
            with self._switch(jid, release_id, publish=False) as conn:
                self.db.activate_component_release(release_id, connection=conn)

                checks = [
                    VerificationCheck(
                        name="rollback_signature_and_hash",
                        passed=True,
                        detail=f"归档快照 {release_id} Ed25519 验签与 SHA-256 校验通过并已切换",
                    )
                ]
                summary = (
                    f"已回退至组件快照 {release_id}"
                    f"（Codex {record['codex_version']} / Claude {record['claude_version']}）"
                )
                self.db.finish_component_sync_job(
                    jid,
                    "SUCCEEDED",
                    connection=conn,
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
        # A timer overlapping a check or rollback must not wait for it to
        # finish and then mistake the drained queue for an idle schedule.
        with lock_fn(self.lock_path, blocking=not check_if_empty) as acquired:
            if not acquired:
                return []
            self._reconcile()
            self.db.fail_interrupted_component_jobs()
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
