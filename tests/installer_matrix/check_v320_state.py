#!/usr/bin/env python3
"""Exercise real v3.2.0 configuration, storage and 4.x migration offline in a temporary directory."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "gateway"), str(Path(__file__).resolve().parent)]
from prepare_matrix import LEGACY_COMMIT, LEGACY_GATEWAY_TREE, export_legacy  # noqa: E402

from codex_tg.app import Gateway  # noqa: E402
from codex_tg.backups import Backups  # noqa: E402
from codex_tg.credentials import Credentials  # noqa: E402
from codex_tg.storage import UnifiedStorage, make_topic_workspace_key  # noqa: E402
from codex_tg.updater import UpdaterPaths, deployment, recovery, switch_symlink  # noqa: E402
from codex_tg.updater.probe import current_version  # noqa: E402

# The old version gets its own interpreter, module search path, synthetic environment and HOME.
OLD_STATE = r'''
import os, sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root / 'legacy/gateway'))
import codex_tg
from codex_tg.backups import Backups
from codex_tg.config_defaults import render_codex_config, render_claude_settings
from codex_tg.storage import UnifiedStorage, make_topic_workspace_key
from codex_tg.updater import UpdaterPaths, initialize_configurations
assert codex_tg.__version__ == '3.2.0'
assert Path(codex_tg.__file__).resolve().is_relative_to(root / 'legacy')
paths = UpdaterPaths(root=root / 'app', env_file=root / 'admin.env', codex_home=root / 'personal/.codex',
                     release_public_key=root / 'release.pub', config_public_key=root / 'config.pub')
claim = dict(telegram_bot_token=f'{123456789}:SYNTHETIC_OFFLINE_FIXTURE_123456789', allowed_user_id=10001,
             allowed_chat_id=10001, gateway_version='3.2.0', release_base_url='https://release.example.invalid',
             codex_config_template=render_codex_config(), claude_config_template=render_claude_settings(),
             base_url='https://codex.example.invalid/v1', api_key='synthetic-codex-credential',
             claude_base_url='https://claude.example.invalid', claude_api_key='synthetic-claude-credential',
             codex_pre_instructions='Keep this instruction.', codex_pre_instructions_enabled=True)
initialize_configurations(claim, paths=paths, env={})
if os.name == 'nt':
    # Historical v3.2.0 targeted Linux and wrote unquoted paths; escape Windows backslashes for POSIX env parsing.
    quoted = []
    for line in paths.env_file.read_text(encoding='utf-8').splitlines():
        key, sep, value = line.partition('=')
        if sep and '\\' in value and not value.startswith(('"', "'")):
            escaped = value.replace('\\', '\\\\').replace('"', '\\"')
            quoted.append(f'{key}="{escaped}"')
        else:
            quoted.append(line)
    paths.env_file.write_text('\n'.join(quoted) + '\n', encoding='utf-8')
(paths.codex_home / 'auth.json').write_bytes(b'{"personal":"never-transfer"}')
paths.uploads_dir.mkdir(parents=True, exist_ok=True)
(paths.uploads_dir / 'saved.txt').write_bytes(b'original upload')
legacy_dm = str(root / 'external/project')
legacy_topic = str(root / 'external/topic')
with UnifiedStorage(paths.database_path) as storage:
    storage.sessions.ensure_chat(10001, 10001)
    storage.sessions.bind_group(-10007, 10001, 'Example')
    storage.sessions.upsert_workspace('dm:10001', chat_id=10001, cwd=legacy_dm, session_id='private-v320')
    storage.sessions.upsert_workspace(make_topic_workspace_key(-10007, 12), chat_id=-10007, topic_id=12,
                                      engine='claude', cwd=legacy_topic, session_id='topic-v320')
    storage.sessions.set_dm_cwd_session(10001, 'codex', legacy_dm, 'private-v320')
    with storage.db.transaction() as conn:
        assert conn.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0] == 6
        conn.execute("INSERT INTO tasks(chat_id,user_id,workspace_key,text,status,created_at,completed_at,final_response,cwd) VALUES(10001,10001,'dm:10001','old task','DONE',1,2,'output from 3.2.0','/srv/legacy')")
old_backups = Backups(paths.data_dir, environment=paths.env_file, codex_home=paths.codex_home)
archive = old_backups.create('3.2.0-with-administrator-environment')
assert old_backups.read(archive.name)['files']['environment']
'''


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_state(root: Path) -> dict[str, str | int]:
    version = (ROOT / "VERSION").read_text("ascii").strip()
    assert version.startswith("4.")
    export_legacy(ROOT, root / "legacy")
    env = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR", "PATH", "COMSPEC") if name in os.environ}
    env.update(HOME=str(root / "personal"), USERPROFILE=str(root / "personal"), CODEX_HOME=str(root / "personal/.codex"),
               TEMP=str(root), TMP=str(root), TMPDIR=str(root), LANG="C.UTF-8")
    subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", OLD_STATE, str(root)], cwd=root, env=env, check=True)
    paths = UpdaterPaths(root=root / "app", env_file=root / "admin.env", codex_home=root / "service/.codex",
                         release_public_key=root / "release.pub", config_public_key=root / "config.pub",
                         service_unit=root / "units/gateway.service", update_unit=root / "units/update.service",
                         updater_bin=root / "bin/updater", cli_wrapper=root / "bin/wrapper")
    paths.codex_home.mkdir(parents=True)
    historical = paths.releases / "3.2.0"
    historical.mkdir(parents=True)
    shutil.copyfile(root / "legacy/VERSION", historical / "VERSION")
    switch_symlink(paths.current, historical)
    personal = root / "personal/.codex"
    originals = {path: digest(path) for path in (paths.database_path, paths.credentials_path, paths.env_file,
        paths.claude_settings_path, paths.pre_instructions_path, paths.uploads_dir / "saved.txt", personal / "config.toml",
        personal / "auth.json", personal / ".env")}
    old_backup = next((paths.data_dir / "backups").glob("*.ctgbackup"))
    old_archive = {path: digest(path) for path in (paths.data_dir / "backup.key", old_backup)}
    snapshot = recovery.capture(paths, active=False, enabled=False, reason="offline-3.2.0")
    # Supply the root policy source only to the private staging step.
    shutil.copyfile(personal / "config.toml", snapshot / "legacy-config.toml")
    stage = root / "stage"
    stage.mkdir()
    args = argparse.Namespace(action="migrate", env_file=root / "next.env", claim=None, auth=None, bot_language=None,
                              release_base="https://release.example.invalid")
    with patch.dict(os.environ, env, clear=True):
        values = deployment.prepare_config(args, paths, snapshot, stage, version, legacy=True, claude=True)
    assert values["CODEX_TG_EXECUTION_MODE"] == "workspace"
    assert values["CODEX_TG_BOT_LANGUAGE"] == "zh-CN" and values["CODEX_TG_TIMEZONE"] == "Asia/Shanghai"
    assert values["ALLOWED_USER_ID"] == values["ALLOWED_CHAT_ID"] == "10001"
    assert "danger-full-access" not in (stage / "home/config.toml").read_text("utf-8")
    assert "bypassPermissions" not in (stage / "data/claude/settings.json").read_text("utf-8")
    assert not (stage / "home/auth.json").exists() and not (stage / "home/.env").exists()
    assert not (stage / "data/backups").exists() and not (stage / "data/backup.key").exists()
    assert digest(stage / "data/credentials.json") == originals[paths.credentials_path]
    vault = Credentials(stage / "data/credentials.json")
    for engine in ("codex", "claude"):
        endpoint = vault.get(engine)
        assert endpoint["api_key"] == f"synthetic-{engine}-credential"
        assert endpoint["base_url"].startswith(f"https://{engine}.example.invalid")
    with UnifiedStorage(stage / "data/gateway.db") as storage:
        preferences = SimpleNamespace(allowed_chat_id=10001, initial_locale=values["CODEX_TG_BOT_LANGUAGE"],
                                      initial_timezone=values["CODEX_TG_TIMEZONE"])
        Gateway._initialize_preferences(cast(Gateway, SimpleNamespace(storage=storage, config=preferences)))
        topic = make_topic_workspace_key(-10007, 12)
        for key, session in (("dm:10001", "private-v320"), (topic, "topic-v320")):
            workspace = storage.sessions.get_workspace(key)
            assert workspace and workspace.session_id == session
            assert storage.db.get_meta("locale:" + key) == "zh-CN"
            assert storage.db.get_meta("timezone:" + key) == "Asia/Shanghai"
        assert storage.sessions.is_group_authorized(-10007)
        historical_session = storage.sessions.get_dm_cwd_session(10001, "codex", str(root / "external/project"))
        assert historical_session and historical_session.session_id == "private-v320"
        with storage.db.transaction() as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("SELECT final_response FROM tasks WHERE text='old task'").fetchone()[0] == "output from 3.2.0"
    # Replace data only inside the disposable tree, then restore the exact prior database and configuration.
    paths.data_dir.replace(root / "old-data")
    (stage / "data").replace(paths.data_dir)
    args.env_file.replace(paths.env_file)
    recovery.save_home_files(paths, stage / "home")
    assert all(digest(path) == originals[path] for path in (paths.pre_instructions_path, paths.uploads_dir / "saved.txt"))
    workspace_root = root / "service/workspaces"
    workspace_root.mkdir()
    backups = Backups(paths.data_dir, environment=paths.env_file, codex_home=paths.codex_home,
                      workspace_root=workspace_root, managed_environment=True)
    saved = backups.create("after-migration")
    assert "environment" not in backups.read(saved.name)["files"]
    assert digest(backups.key_file) != old_archive[backups.key_file]
    assert not old_backup.exists()
    env_digest = digest(paths.env_file)
    paths.credentials_path.write_bytes(b'{"active":{},"versions":{}}')
    with UnifiedStorage(paths.database_path) as storage:
        storage.db.set_meta("locale:dm:10001", "en")
    assert backups.restore(saved.name, 10001, 10001).is_file()
    with UnifiedStorage(paths.database_path) as storage:
        assert storage.db.get_meta("locale:dm:10001") == "zh-CN"
        restored_dm = storage.sessions.get_workspace("dm:10001")
        assert restored_dm and restored_dm.cwd == str(root / "external/project") and restored_dm.session_id == "private-v320"
    assert digest(paths.credentials_path) == originals[paths.credentials_path] and digest(paths.env_file) == env_digest
    recovery.restore(paths, snapshot)
    assert all(digest(path) == before for path, before in old_archive.items())
    assert current_version(paths) == "3.2.0" and all(digest(path) == before for path, before in originals.items())
    assert not (paths.codex_home / "config.toml").exists()
    return {"state": "PASS", "legacy_commit": LEGACY_COMMIT, "legacy_tree": LEGACY_GATEWAY_TREE,
            "candidate": version, "schema": 6, "workspaces": 2, "restored_sha256_matches": len(originals),
            "legacy_backup_sha256_matches": len(old_archive), "managed_backup_restore": "PASS",
            "systemd": "NOT RUN", "model_requests": 0}


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without Python optimization so all checks are enforced")
    with tempfile.TemporaryDirectory(prefix="codex-tg-v320-state-") as temp:
        print(json.dumps(check_state(Path(temp).resolve()), indent=2))
