"""Managed restores of workspaces with a pre-migration directory."""
from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from _commander_doubles import make_test_config
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from codex_tg.backups import MAGIC, NONCE_SIZE, Backups
from codex_tg.i18n import current_locale, current_timezone, workspace_scope
from codex_tg.storage import UnifiedStorage, WorkspaceRecord
from codex_tg.workspace import WorkspaceManager


@pytest.fixture(params=["dm", "topic"])
def migrated(
    tmp_path: Path, request: pytest.FixtureRequest,
) -> Iterator[tuple[Backups, WorkspaceManager, WorkspaceRecord, Path]]:
    root = tmp_path / "work"
    old = tmp_path / "旧项目"
    root.mkdir()
    old.mkdir()
    config = replace(make_test_config(tmp_path, release_base_url=""), workspace_root=root)
    backups = Backups(
        config.database_path.parent, tmp_path / "private.env", codex_home=tmp_path / "home",
        workspace_root=root, managed_environment=True,
    )
    with UnifiedStorage(config.database_path) as storage:
        manager = WorkspaceManager(config=config, storage=storage, default_cwd=str(root))
        storage.sessions.ensure_chat(1001, 2002)
        if request.param == "topic":
            manager.bind_group(-47, 1001)
            ws = manager.resolve_workspace(-47, 21, "supergroup")
        else:
            ws = manager.resolve_workspace(2002)
        project = Path(ws.cwd) / "副本"
        project.mkdir()
        # Seed the old location directly. Normal directory changes already enforce the new boundary.
        with storage.db.transaction() as conn:
            conn.execute("UPDATE workspaces SET cwd=? WHERE workspace_key=?", (str(old), ws.workspace_key))
        manager.set_model(ws.workspace_key, "saved-codex")
        ws = manager.set_effort(ws.workspace_key, "high", plan_effort="medium")
        legacy = manager.persist_session_id(ws, "legacy-codex")
        yield backups, manager, legacy, project


def test_model_only_change_at_unchanged_blocked_location(migrated) -> None:
    backups, manager, legacy, _ = migrated
    key = legacy.workspace_key
    saved = backups.create()
    manager.set_model(key, "later-codex")

    undo = backups.restore(saved.name, 2002, 1001)
    restored = manager.get_workspace(key)
    assert backups.preserved_locations == 1
    assert (restored.cwd, restored.session_id) == (legacy.cwd, "legacy-codex")
    with pytest.raises(ValueError):
        manager.checked_directory(restored.cwd, workspace=restored)
    assert restored.model == "saved-codex"
    assert restored.metadata["engine_settings"]["codex"]["model"] == "saved-codex"
    backups.restore(undo.name, 2002, 1001)
    assert manager.get_workspace(key).model == "later-codex"


def test_relocated_preferences_and_both_new_directory_sessions(migrated) -> None:
    backups, manager, legacy, project = migrated
    key = legacy.workspace_key
    storage = manager.storage
    storage.db.set_meta_batch({f"locale:{key}": "zh-CN", f"timezone:{key}": "Asia/Shanghai"})
    saved = backups.create()
    storage.db.set_meta_batch({f"locale:{key}": "en", f"timezone:{key}": "UTC"})
    storage.inbox.enqueue_batch([], 711)
    manager.set_model(key, "later-codex")
    manager.set_effort(key, "low", plan_effort="low")
    manager.persist_session_id(manager.change_directory(key, str(project.parent)), "new-parent")
    live = manager.persist_session_id(manager.change_directory(key, str(project)), "new-project")

    backups.restore(saved.name, 2002, 1001)
    restored = manager.get_workspace(key)
    assert (restored.cwd, restored.session_id) == (str(project), "new-project")
    assert restored.metadata["sessions"] == live.metadata["sessions"]
    assert restored.metadata["cwd_sessions"] == live.metadata["cwd_sessions"]
    assert manager.change_directory(key, str(project.parent)).session_id == "new-parent"
    assert manager.change_directory(key, str(project)).session_id == "new-project"
    with pytest.raises(ValueError):
        manager.change_directory(key, legacy.cwd)
    with workspace_scope(storage, key, "en"):
        assert (current_locale(), current_timezone()) == ("zh-CN", "Asia/Shanghai")
    assert storage.inbox.get_offset() == 711
    assert (restored.model, restored.effort, restored.plan_effort) == ("saved-codex", "high", "medium")
    assert restored.metadata["engine_settings"] == legacy.metadata["engine_settings"]


@pytest.mark.parametrize("saved_claude", [False, True])
def test_restore_matches_preferences_to_engine_without_rebinding_sessions(migrated, saved_claude: bool) -> None:
    backups, manager, legacy, project = migrated
    key = legacy.workspace_key
    if saved_claude:
        manager.set_model(key, "saved-claude", engine="claude")
        manager.set_effort(key, "medium", engine="claude")
    saved = backups.create()
    manager.set_model(key, "later-codex")
    manager.set_effort(key, "low", plan_effort="low")
    manager.persist_session_id(manager.change_directory(key, str(project)), "project-codex")
    manager.switch_engine(key, "claude")
    manager.set_model(key, "later-claude")
    live = manager.persist_session_id(manager.set_effort(key, "max"), "project-claude")

    backups.restore(saved.name, 2002, 1001)
    restored = manager.get_workspace(key)
    assert (restored.cwd, restored.engine, restored.session_id) == (str(project), "claude", "project-claude")
    assert restored.metadata["sessions"] == live.metadata["sessions"]
    assert restored.metadata["cwd_sessions"] == live.metadata["cwd_sessions"]
    expected = ("saved-claude", "medium", None) if saved_claude else ("later-claude", "max", None)
    assert (restored.model, restored.effort, restored.plan_effort) == expected
    codex = manager.switch_engine(key, "codex")
    assert codex.session_id == "project-codex"
    assert (codex.model, codex.effort, codex.plan_effort) == ("saved-codex", "high", "medium")
    assert manager.switch_engine(key, "claude").session_id == "project-claude"


@pytest.mark.parametrize("metadata", [None, {"label": "资料"}], ids=["no-metadata", "label-only"])
def test_legacy_snapshot_only_applies_recorded_preferences(migrated, metadata) -> None:
    backups, manager, legacy, project = migrated
    key = legacy.workspace_key
    snapshot = backups.create()
    payload = backups.read(snapshot.name)
    del payload["complete_preferences"]
    del payload["tables"]["dm_cwd_sessions"]
    (row,) = payload["tables"]["workspaces"]
    del row["metadata_json"], row["plan_effort"]
    if metadata is not None:
        row["metadata_json"] = json.dumps(metadata, ensure_ascii=False)
    nonce = os.urandom(NONCE_SIZE)
    cipher = AESGCM(backups.key_file.read_bytes())
    snapshot.write_bytes(MAGIC + nonce + cipher.encrypt(nonce, json.dumps(payload).encode(), MAGIC))
    manager.set_model(key, "later-codex")
    manager.set_effort(key, "low", plan_effort="xhigh")
    manager.change_directory(key, str(project))
    live = manager.persist_session_id(manager.switch_engine(key, "claude"), "new-claude")

    backups.restore(snapshot.name, 2002, 1001)
    active = manager.get_workspace(key)
    assert (active.cwd, active.engine, active.session_id) == (str(project), "claude", "new-claude")
    assert (active.model, active.effort) == (live.model, live.effort)
    if metadata is not None:
        assert active.metadata["label"] == "资料"
    restored = manager.switch_engine(key, "codex")
    assert restored.session_id is None
    assert manager.switch_engine(key, "claude").session_id == "new-claude"
    assert (restored.model, restored.effort, restored.plan_effort) == ("saved-codex", "high", "xhigh")
    assert restored.metadata["engine_settings"]["codex"] == {
        "model": "saved-codex", "effort": "high", "plan_effort": "xhigh",
    }
    with workspace_scope(manager.storage, key, "en"):
        assert (current_locale(), current_timezone()) == ("zh-CN", "Asia/Shanghai")
