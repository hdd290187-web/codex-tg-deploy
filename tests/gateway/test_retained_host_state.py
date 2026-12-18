"""Offline regressions for redeploys, managed configuration restore and v3.2 batches."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
import tomlkit

from codex_tg._bootstrap import cleanup_expired_uploads, seed_initial_credentials
from codex_tg.backups import Backups
from codex_tg.config import Config
from codex_tg.config_defaults import (
    ClaudeTemplateOptions,
    CodexTemplateOptions,
    render_claude_settings,
    render_codex_config,
)
from codex_tg.config_sync import ConfigSync, digest
from codex_tg.credentials import Credentials
from codex_tg.i18n import current_locale, current_timezone, workspace_scope
from codex_tg.storage import UnifiedStorage
from codex_tg.updater.config_init import initialize_configurations
from codex_tg.updater.migrate_helper import parse_env_file
from codex_tg.updater.models import UpdaterPaths


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> UpdaterPaths:
    monkeypatch.chdir(tmp_path)
    result = UpdaterPaths(root=tmp_path, codex_home=tmp_path / "home", env_file=tmp_path / "host.env")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(result.codex_home))
    monkeypatch.setenv("CODEX_TG_WORKSPACE_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("CODEX_TG_VERSION_FILE", str(tmp_path / "VERSION"))
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    return result


def deploy(paths: UpdaterPaths, *, target_env: Path | None = None, **options: Any) -> None:
    claim = {
        "telegram_bot_token": "101:fixture",
        "allowed_user_id": 101,
        "allowed_chat_id": 101,
        "gateway_version": "4.0.0",
        "release_base_url": "",
        **options,
    }
    initialize_configurations(claim, paths=paths, target_env=target_env, env={})


def managed_backups(paths: UpdaterPaths) -> Backups:
    with UnifiedStorage(paths.database_path) as storage:
        storage.sessions.ensure_chat(101, 101)
    return Backups(paths.data_dir, paths.env_file, codex_home=paths.codex_home, managed_environment=True)


def load_config(env: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    for key, value in parse_env_file(env).items():
        monkeypatch.setenv(key, value)
    return Config.from_env()


@pytest.mark.parametrize("initial", ["no-file", "empty", "explicit", "login", "bearer"])
def test_restored_bindings_survive_restart_with_newer_host_seeds(
    paths: UpdaterPaths,
    monkeypatch: pytest.MonkeyPatch,
    initial: str,
) -> None:
    if initial == "login":
        deploy(paths, codex_auth_mode="login")
    elif initial == "bearer":
        deploy(paths, claude_auth="bearer", claude_api_key="fixture-old", claude_base_url="https://old.invalid")
    elif initial == "explicit":
        deploy(paths, codex_auth_mode="unconfigured", claude_auth_mode="unconfigured")
    else:
        deploy(paths)
        if initial == "no-file":
            paths.credentials_path.unlink()
    original = Credentials(paths.credentials_path)
    backups = managed_backups(paths)
    saved = backups.create()
    deploy(paths, api_key="fixture-later", base_url="https://later.invalid/v1", claude_api_key="fixture-claude")
    later = Credentials(paths.credentials_path)
    env = paths.env_file.read_bytes()
    undo = backups.restore(saved.name, 101, 101)
    assert paths.env_file.read_bytes() == env
    config = load_config(paths.env_file, monkeypatch)
    vault = Credentials(paths.credentials_path)
    seed_initial_credentials(config, vault)
    for engine in ("codex", "claude"):
        assert vault.get(engine) == original.get(engine)
        if original.current_ref(engine):
            assert vault.current_ref(engine) == original.current_ref(engine)
        else:
            assert vault.current_ref(engine) and not vault.get(engine)
    backups.restore(undo.name, 101, 101)
    assert Credentials(paths.credentials_path).data == later.data


@pytest.mark.parametrize("had_vault", [True, False])
def test_failed_restore_keeps_the_exact_previous_vault(
    paths: UpdaterPaths,
    monkeypatch: pytest.MonkeyPatch,
    had_vault: bool,
) -> None:
    deploy(paths, codex_auth_mode="login")
    backups = managed_backups(paths)
    saved = backups.create()
    deploy(paths, api_key="fixture-now")
    if not had_vault:
        paths.credentials_path.unlink()
    before = paths.credentials_path.read_bytes() if had_vault else None
    replace = Path.replace

    def fail_once(source: Path, target: Path) -> Path:
        if target == paths.claude_settings_path:
            monkeypatch.setattr(Path, "replace", replace)
            raise OSError("synthetic interrupted write")
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", fail_once)
    with pytest.raises(OSError, match="interrupted write"):
        backups.restore(saved.name, 101, 101)
    assert (paths.credentials_path.read_bytes() if paths.credentials_path.exists() else None) == before


def test_restore_keeps_real_revisions_even_with_stale_status_or_unbound_history(
    paths: UpdaterPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deploy(paths, codex_auth_mode="login")
    vault = Credentials(paths.credentials_path)
    vault.data["active"]["claude"] = "legacy"
    vault.data["versions"]["legacy"] = {"engine": "claude", "auth": "api_key", "api_key": "fixture-unbound"}
    paths.credentials_path.write_text(json.dumps(vault.data), encoding="utf-8")
    backups = managed_backups(paths)
    with UnifiedStorage(paths.database_path) as storage:
        storage.db.set_meta("endpoint_state:codex", "UNCONFIGURED")
    saved = backups.create()
    deploy(paths, api_key="fixture-later", claude_api_key="fixture-new")
    backups.restore(saved.name, 101, 101)
    restored = Credentials(paths.credentials_path)
    seed_initial_credentials(load_config(paths.env_file, monkeypatch), restored)
    assert restored.data == vault.data
    assert restored.get("codex")["auth"] == "login" and not restored.get("claude")


@pytest.mark.parametrize("missing_field", [True, False])
def test_legacy_backup_without_vault_keeps_bindings_and_restores_chinese_topics(
    paths: UpdaterPaths,
    missing_field: bool,
) -> None:
    deploy(paths, codex_auth_mode="login", claude_api_key="fixture-keep")
    original = paths.credentials_path.read_bytes()
    backups = managed_backups(paths)
    with UnifiedStorage(paths.database_path) as storage:
        storage.sessions.ensure_chat(101, -64)
        storage.sessions.bind_group(-64, 101)
        for topic in (0, 7):
            storage.sessions.upsert_workspace(
                f"topic:-64:{topic}",
                chat_id=-64,
                topic_id=topic,
                mode="topic",
                cwd=str(paths.root),
                session_id=f"session-{topic}",
            )
        storage.db.set_meta_batch(
            {"workspace_locales_v1": "1", "locale:topic:-64:7": "en", "timezone:topic:-64:7": "UTC"}
        )
        storage.inbox.enqueue_batch([], 111)
    legacy = backups.read(backups.create().name)
    del legacy["complete_preferences"]
    if missing_field:
        del legacy["files"]["credentials"]
    else:
        legacy["files"]["credentials"] = None
    legacy["meta"] = []
    backups._restore(legacy)
    assert paths.credentials_path.read_bytes() == original
    with UnifiedStorage(paths.database_path) as storage:
        assert storage.sessions.is_group_authorized(-64, 101) and storage.inbox.get_offset() == 111
        assert storage.sessions.get_workspace("topic:-64:0").session_id == "session-0"
        with workspace_scope(storage, "topic:-64:0", "en"):
            assert (current_locale(), current_timezone()) == ("zh-CN", "Asia/Shanghai")
        with workspace_scope(storage, "topic:-64:7", "zh"):
            assert (current_locale(), current_timezone()) == ("en", "UTC")


def test_redeploy_preserves_upload_retention_for_interrupted_tasks(
    paths: UpdaterPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deploy(paths)
    assert parse_env_file(paths.env_file)["CODEX_TG_UPLOAD_RETENTION_DAYS"] == "7"
    raw = (
        b"TELEGRAM_BOT_TOKEN=101:fixture\nALLOWED_USER_ID=101\nALLOWED_CHAT_ID=101\n"
        b'CODEX_TG_VERSION=3.2.0\nCODEX_TG_UPLOAD_RETENTION_DAYS="30"\n'
    )
    paths.env_file.write_bytes(raw)
    candidate = paths.root / "candidate.env"
    deploy(paths, target_env=candidate, upload_retention_days=1)
    assert paths.env_file.read_bytes() == raw
    config = load_config(candidate, monkeypatch)
    assert config.database_path == paths.database_path
    assert config.log_dir == paths.logs_dir
    assert config.upload_dir.is_absolute() and config.upload_dir == paths.uploads_dir
    assert config.upload_dir.resolve().is_relative_to(paths.root.resolve())
    now = 1_800_000_000
    config.upload_dir.mkdir(parents=True, exist_ok=True)
    recent, expired = (config.upload_dir / name for name in ("retry.txt", "expired.txt"))
    for file, days in ((recent, 10), (expired, 31)):
        file.write_bytes(b"fixture")
        os.utime(file, (now - days * 86400,) * 2)
    with UnifiedStorage(paths.database_path) as storage:
        storage.sessions.ensure_chat(101, 101)
        storage.tasks.enqueue(101, 101, "thread", "retry", [{"path": str(recent)}], status="INTERRUPTED")
        assert cleanup_expired_uploads(config, storage, now) == 1
    assert recent.is_file() and not expired.exists()
    assert config.upload_retention_days == 30


def test_invalid_host_retention_cannot_silently_shorten_the_window(paths: UpdaterPaths) -> None:
    deploy(paths)
    raw = b"TELEGRAM_BOT_TOKEN=101:fixture\nALLOWED_USER_ID=101\nCODEX_TG_UPLOAD_RETENTION_DAYS=unknown\n"
    paths.env_file.write_bytes(raw)
    with pytest.raises(ValueError):
        deploy(paths, codex_auth_mode="login")
    assert paths.env_file.read_bytes() == raw and not Credentials(paths.credentials_path).current_ref("codex")


@pytest.mark.parametrize("state", ["OPEN", "ERROR", "SUBMIT", "SUBMITTING"])
def test_v32_general_group_batch_recovers_and_enqueues_once(paths: UpdaterPaths, state: str) -> None:
    key = "topic:-64:0"
    with UnifiedStorage(paths.database_path) as storage:
        storage.sessions.ensure_chat(101, -64)
        storage.sessions.bind_group(-64, 101)
        batch = storage.batches
        bid = batch.create_batch(-64, "manual", workspace_key=key, topic_id=None)["id"]
        assert batch.add_member(-64, 1, bid, '{"text":"old"}')
        batch.update_member(-64, 1, "READY", None, "[]")
        batch.set_batch_state(bid, state)
    with UnifiedStorage(paths.database_path) as storage:
        batch = storage.batches
        batch.recover_submitting()
        if state in ("OPEN", "ERROR"):
            assert (
                batch.stage_member(
                    -64,
                    2,
                    '{"text":"new"}',
                    batch_id=bid,
                    manual=True,
                    group_id=None,
                    workspace_key=key,
                    topic_id=0,
                    limit=40,
                )
                == "added"
            )
            batch.update_member(-64, 2, "READY", None, "[]")
            assert batch.mark_submit_and_retry_failed(bid)
        current, members = batch.claim_submission(bid, 0)
        assert (current["workspace_key"], current["topic_id"]) == (key, 0)
        assert [row["message_id"] for row in members] == ([1, 2] if state in ("OPEN", "ERROR") else [1])
        tid, _, _ = storage.tasks.enqueue(
            101, -64, "thread", "old", [], workspace_key=key, topic_id=0, source_ref=f"batch:{bid}", batch_id=bid
        )
        assert batch.finish_submission(bid, tid) == tid
        batch.recover_submitting()
        assert storage.tasks.queue_count(key) == 1 and not batch.pending_batches()


@pytest.mark.parametrize("task_topic", [None, 0])
def test_batch_recovery_matches_committed_general_task_without_retargeting_other_topics(
    paths: UpdaterPaths,
    task_topic: int | None,
) -> None:
    with UnifiedStorage(paths.database_path) as storage:
        storage.sessions.ensure_chat(101, -64)
        batches = storage.batches
        key = "topic:-64:0"
        bid = batches.create_batch(-64, "manual", workspace_key=key)["id"]
        batches.set_batch_state(bid, "SUBMITTING")
        tid, _, _ = storage.tasks.enqueue(
            101, -64, "thread", "sent", [], workspace_key=key, topic_id=task_topic, source_ref=f"batch:{bid}"
        )
        storage.tasks.complete(tid, "done")
        other = [
            batches.create_batch(chat, "manual", workspace_key=ws, topic_id=topic)
            for chat, ws, topic in (
                (101, "dm:101", None),
                (-64, "topic:-64:7", None),
                (-64, "topic:-65:0", None),
                (-64, "topic:-64:7", 7),
            )
        ]
        finished = batches.create_batch(-64, "manual", workspace_key=key)["id"]
        batches.set_batch_state(finished, "SUBMITTED")
        history = batches.get_batch(finished)
        batches.recover_submitting()
        assert batches.get_batch(bid)["task_id"] == tid
        assert batches.get_batch(bid)["state"] == "SUBMITTED" and not storage.tasks.queue_count()
        assert all(batches.get_batch(row["id"]) == row for row in other)
        assert batches.get_batch(finished) == history


async def test_redeploy_replaces_only_supplied_merge_bases_and_preserves_subsequent_edits(paths: UpdaterPaths) -> None:
    first = render_codex_config(CodexTemplateOptions(agents_max_threads=2))
    second = render_codex_config(CodexTemplateOptions(agents_max_threads=4))
    old_claude = render_claude_settings(ClaudeTemplateOptions(language="chinese"))
    new_claude = render_claude_settings(ClaudeTemplateOptions(language="english"))
    deploy(
        paths,
        codex_config_template=first,
        codex_config_template_version=1,
        claude_config_template=old_claude,
        claude_config_template_version=5,
        api_key="fixture-original",
        base_url="https://original.invalid/v1",
    )
    original = Credentials(paths.credentials_path).data
    sync = ConfigSync(paths.data_dir, "", paths.config_public_key)
    state = json.loads(sync.state_file.read_bytes())
    state["codex"].update(pending_version="2", conflicts=["agents.max_threads"])
    sync.state_file.write_text(json.dumps(state), encoding="utf-8")
    deploy(paths, codex_config_template=second, codex_config_template_version=2, claude_config_template="")
    assert sync.status("claude")["template_version"] == "5"
    assert sync.status("claude")["base_hash"] == digest(old_claude)
    deploy(paths, claude_config_template=new_claude, claude_config_template_version=6)
    assert Credentials(paths.credentials_path).data == original
    local = paths.codex_home / "config.toml"
    doc = tomlkit.loads(local.read_text("utf-8"))
    assert doc["agents"]["max_threads"] == 4
    doc["agents"]["max_threads"] = 2
    local.write_text(tomlkit.dumps(doc), encoding="utf-8")
    claude = json.loads(paths.claude_settings_path.read_bytes())
    assert claude["language"] == "english"
    claude["language"] = "chinese"
    paths.claude_settings_path.write_text(json.dumps(claude), encoding="utf-8")
    for engine, text, version in [("codex", second, "2"), ("claude", new_claude, "6")]:
        status = sync.status(engine)
        assert status["template_version"] == version and status["base_hash"] == digest(text)
        assert not status["conflicts"] and not status["pending_version"]
    payload = {
        "version": 8,
        "codex": {"content": second, "version": 2},
        "claude": {"content": new_claude, "version": 6},
    }
    assert not (await sync._apply(payload, None, None, {}))["conflicts"]
    assert tomlkit.loads(local.read_text("utf-8"))["agents"]["max_threads"] == 2
    assert json.loads(paths.claude_settings_path.read_bytes())["language"] == "chinese"


@pytest.mark.parametrize("version", [1, "broken"])
def test_stale_or_invalid_claim_cannot_lower_template_version_or_replace_local_files(
    paths: UpdaterPaths,
    version: int | str,
) -> None:
    deploy(paths, codex_config_template=render_codex_config(), codex_config_template_version=2)
    originals = {
        path: path.read_bytes()
        for path in (
            paths.env_file,
            paths.credentials_path,
            paths.codex_home / "config.toml",
            paths.config_state_dir / "state.json",
            paths.config_state_dir / "codex.toml",
        )
    }
    with pytest.raises(ValueError):
        deploy(
            paths,
            codex_config_template=render_codex_config(CodexTemplateOptions(agents_max_threads=3)),
            codex_config_template_version=version,
            codex_auth_mode="login",
        )
    assert all(path.read_bytes() == raw for path, raw in originals.items())
