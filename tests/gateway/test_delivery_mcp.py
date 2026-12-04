"""Comprehensive tests for MCP file delivery, artifact security rules, >48 MB splitting, and receipts."""
from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from codex_tg.artifacts import CHUNK_SIZE, ArtifactError, Artifacts
from codex_tg.credentials import Credentials, atomic_json
from codex_tg.delivery import call_tool, serve
from codex_tg.operations import DeliveryService
from codex_tg.storage import UnifiedStorage
from codex_tg.telegram import TelegramDeliveryUncertain


def _make_running_task(
    storage: UnifiedStorage,
    *,
    chat_id: int = 9,
    user_id: int = 7,
    engine: str = "codex",
    workspace_key: str | None = "dm:9",
    topic_id: int | None = None,
) -> int:
    storage.sessions.ensure_chat(user_id, chat_id)
    task_id, _, _ = storage.tasks.enqueue(
        user_id,
        chat_id,
        f"sess-{engine}",
        "send requested files",
        [],
        engine=engine,
        session_id=f"sess-{engine}",
        workspace_key=workspace_key,
        topic_id=topic_id,
    )
    claimed = storage.tasks.claim_next(workspace_key=workspace_key)
    assert claimed is not None and claimed["id"] == task_id
    return task_id


def _write_context(
    data_dir: Path,
    *,
    task_id: int,
    engine: str,
    token: str,
    expires_at: float | None = None,
) -> None:
    payload: dict[str, Any] = {
        "task_id": task_id,
        "engine": engine,
        "token": token,
    }
    if expires_at is not None:
        payload["expires_at"] = expires_at
    atomic_json(data_dir / "delivery-context.json", payload)


def _rpc_roundtrip(
    data_dir: Path,
    db_path: Path,
    *,
    engine: str,
    chat_id: int,
    user_id: int,
    token: str,
    lines: list[str],
    env_file: Path | None = None,
) -> list[dict[str, Any]]:
    stdin = io.StringIO("\n".join(lines) + "\n")
    stdout = io.StringIO()
    serve(
        data_dir,
        db_path,
        engine,
        chat_id,
        user_id,
        token=token,
        stdin=stdin,
        stdout=stdout,
        env_file=env_file,
    )
    output_lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
    return [json.loads(line) for line in output_lines]


# ---------------------------------------------------------------------------
# 1. Dual-engine Stdio JSON-RPC 2.0 MCP protocol tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("engine", ["codex", "claude"])
def test_stdio_jsonrpc_full_protocol_both_engines(tmp_path: Path, engine: str) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "gateway.db"
    token = "tok-" + "x" * 28

    with UnifiedStorage(db_path) as storage:
        task_id = _make_running_task(storage, engine=engine)

    _write_context(data_dir, task_id=task_id, engine=engine, token=token, expires_at=time.time() + 300)

    good_file = tmp_path / "report.txt"
    good_file.write_text("quarterly summary ok", encoding="utf-8")
    bad_file = tmp_path / "payload.exe"
    bad_file.write_bytes(b"MZfake")

    requests = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),  # notification: no response
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "telegram_send_file",
                    "arguments": {"paths": [str(good_file), str(good_file), str(bad_file)]},
                },
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "telegram_file_status", "arguments": {}},
            }
        ),
        json.dumps({"jsonrpc": "2.0", "id": 6, "method": "unknown/method"}),
        "{not-valid-json",
        json.dumps(["not", "an", "object"]),
        json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": "bad-params"}),
    ]

    responses = _rpc_roundtrip(
        data_dir,
        db_path,
        engine=engine,
        chat_id=9,
        user_id=7,
        token=token,
        lines=requests,
    )

    assert len(responses) == 9  # notification produced no response

    # id=1: initialize
    assert responses[0]["id"] == 1
    assert responses[0]["result"]["protocolVersion"] == "2024-11-05"
    assert responses[0]["result"]["serverInfo"]["name"] == "codex-tg-files"
    assert "tools" in responses[0]["result"]["capabilities"]

    # id=2: ping
    assert responses[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}

    # id=3: tools/list
    assert responses[2]["id"] == 3
    tool_names = [t["name"] for t in responses[2]["result"]["tools"]]
    assert tool_names == ["telegram_send_file", "telegram_file_status"]

    # id=4: tools/call telegram_send_file (deduplicated good_file + rejected bad_file)
    assert responses[3]["id"] == 4
    assert responses[3]["result"]["isError"] is False
    send_payload = json.loads(responses[3]["result"]["content"][0]["text"])
    assert len(send_payload["files"]) == 2
    assert send_payload["files"][0]["status"] == "READY"
    assert send_payload["files"][0]["name"] == "report.txt"
    assert send_payload["files"][1]["status"] == "REJECTED"
    assert "DELIVERED" in send_payload["receipt"]

    # id=5: tools/call telegram_file_status
    assert responses[4]["id"] == 5
    assert responses[4]["result"]["isError"] is False
    status_payload = json.loads(responses[4]["result"]["content"][0]["text"])
    assert len(status_payload["files"]) == 1
    assert status_payload["files"][0]["name"] == "report.txt"
    assert status_payload["files"][0]["status"] == "READY"

    # id=6: unknown method -> -32601
    assert responses[5]["id"] == 6
    assert responses[5]["error"]["code"] == -32601

    # invalid JSON -> -32602
    assert responses[6]["id"] is None
    assert responses[6]["error"]["code"] == -32602

    # non-object JSON -> -32602
    assert responses[7]["id"] is None
    assert responses[7]["error"]["code"] == -32602

    # id=7: malformed params -> -32602
    assert responses[8]["id"] == 7
    assert responses[8]["error"]["code"] == -32602


# ---------------------------------------------------------------------------
# 2. Strict authentication & task state rejection tests
# ---------------------------------------------------------------------------


def test_call_tool_auth_and_lifecycle_rejections(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "gateway.db"
    token = "tok-" + "m" * 28
    report = tmp_path / "doc.txt"
    report.write_text("hello", encoding="utf-8")

    # Missing context file
    with pytest.raises(ValueError, match="no active authorized task"):
        call_tool(data_dir, db_path, token, "codex", 9, 7, "telegram_send_file", {"paths": [str(report)]})

    with UnifiedStorage(db_path) as storage:
        storage.sessions.ensure_chat(7, 9)
        queued_id, _, _ = storage.tasks.enqueue(7, 9, "s1", "work", [], engine="codex")

    # Wrong token
    _write_context(data_dir, task_id=queued_id, engine="codex", token=token, expires_at=time.time() + 60)
    with pytest.raises(ValueError, match="no active authorized task"):
        call_tool(data_dir, db_path, "wrong-token", "codex", 9, 7, "telegram_send_file", {"paths": [str(report)]})

    # Expired context
    _write_context(data_dir, task_id=queued_id, engine="codex", token=token, expires_at=time.time() - 5)
    with pytest.raises(ValueError, match="expired"):
        call_tool(data_dir, db_path, token, "codex", 9, 7, "telegram_send_file", {"paths": [str(report)]})

    # Task is QUEUED (not RUNNING)
    _write_context(data_dir, task_id=queued_id, engine="codex", token=token, expires_at=time.time() + 60)
    with pytest.raises(ValueError, match="not authorized or no longer running"):
        call_tool(data_dir, db_path, token, "codex", 9, 7, "telegram_send_file", {"paths": [str(report)]})

    # Claim task -> RUNNING
    with UnifiedStorage(db_path) as storage:
        claimed = storage.tasks.claim_next()
        assert claimed is not None and claimed["id"] == queued_id

    # Engine mismatch
    with pytest.raises(ValueError, match="no active authorized task"):
        call_tool(data_dir, db_path, token, "claude", 9, 7, "telegram_send_file", {"paths": [str(report)]})

    # Wrong user_id
    with pytest.raises(ValueError, match="not authorized"):
        call_tool(data_dir, db_path, token, "codex", 9, 999, "telegram_send_file", {"paths": [str(report)]})

    # Wrong chat_id
    with pytest.raises(ValueError, match="not authorized"):
        call_tool(data_dir, db_path, token, "codex", 888, 7, "telegram_send_file", {"paths": [str(report)]})

    # Unknown tool & invalid paths count
    with pytest.raises(ValueError, match="Unknown file tool"):
        call_tool(data_dir, db_path, token, "codex", 9, 7, "other_tool", {})
    with pytest.raises(ValueError, match="1-40"):
        call_tool(data_dir, db_path, token, "codex", 9, 7, "telegram_send_file", {"paths": []})
    with pytest.raises(ValueError, match="1-40"):
        call_tool(
            data_dir,
            db_path,
            token,
            "codex",
            9,
            7,
            "telegram_send_file",
            {"paths": [str(report)] * 41},
        )

    # Context says claude, but DB task is codex
    _write_context(data_dir, task_id=queued_id, engine="claude", token=token, expires_at=time.time() + 60)
    with pytest.raises(ValueError, match="not authorized"):
        call_tool(data_dir, db_path, token, "claude", 9, 7, "telegram_send_file", {"paths": [str(report)]})

    # Complete task -> rejected
    _write_context(data_dir, task_id=queued_id, engine="codex", token=token, expires_at=time.time() + 60)
    with UnifiedStorage(db_path) as storage:
        storage.tasks.complete(queued_id, "done")
    with pytest.raises(ValueError, match="no longer running"):
        call_tool(data_dir, db_path, token, "codex", 9, 7, "telegram_send_file", {"paths": [str(report)]})


# ---------------------------------------------------------------------------
# 3. Comprehensive artifact security screening rules
# ---------------------------------------------------------------------------


def test_artifact_security_path_links_dirs_names_and_extensions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with UnifiedStorage(data_dir / "gateway.db") as storage:
        artifacts = Artifacts(data_dir, storage.artifacts, lambda: [])

        # 1) Relative path, control characters, and '..' traversal
        with pytest.raises(ArtifactError):
            artifacts.register(Path("relative/report.txt"), 9)
        with pytest.raises(ArtifactError):
            artifacts.register(Path(str(tmp_path) + "/bad\x07.txt"), 9)
        safe = tmp_path / "safe.txt"
        safe.write_text("ok", encoding="utf-8")
        sub = tmp_path / "sub"
        sub.mkdir()
        traversal = Path(str(sub) + os.sep + ".." + os.sep + "safe.txt")
        with pytest.raises(ArtifactError):
            artifacts.register(traversal, 9)

        # 2) File symlink & ancestor directory symlink
        sym_file = tmp_path / "sym.txt"
        sym_dir = tmp_path / "symdir"
        sym_dir.mkdir()
        inside_sym_dir = sym_dir / "inside.txt"
        inside_sym_dir.write_text("ok", encoding="utf-8")
        real_symlink_created = False
        try:
            sym_file.symlink_to(safe)
            real_symlink_created = True
        except OSError:
            sym_file.write_text("placeholder", encoding="utf-8")

        if real_symlink_created:
            with pytest.raises(ArtifactError):
                artifacts.register(sym_file, 9)
        else:
            orig_is_symlink = Path.is_symlink

            def fake_file_symlink(self_path: Path) -> bool:
                if self_path == sym_file:
                    return True
                return orig_is_symlink(self_path)

            monkeypatch.setattr(Path, "is_symlink", fake_file_symlink)
            with pytest.raises(ArtifactError):
                artifacts.register(sym_file, 9)
            monkeypatch.setattr(Path, "is_symlink", orig_is_symlink)

        # Ancestor parent directory symlink
        orig_is_symlink = Path.is_symlink

        def fake_parent_symlink(self_path: Path) -> bool:
            if self_path == sym_dir:
                return True
            return orig_is_symlink(self_path)

        monkeypatch.setattr(Path, "is_symlink", fake_parent_symlink)
        with pytest.raises(ArtifactError):
            artifacts.register(inside_sym_dir, 9)
        monkeypatch.setattr(Path, "is_symlink", orig_is_symlink)

        # 3) Hard link (st_nlink > 1) and non-regular file (FIFO)
        hard = tmp_path / "hard.txt"
        os.link(safe, hard)
        try:
            with pytest.raises(ArtifactError):
                artifacts.register(hard, 9)
        finally:
            hard.unlink()

        fifo_sim = tmp_path / "fifo.txt"
        fifo_sim.write_text("ok", encoding="utf-8")
        fifo_resolved = fifo_sim.resolve()
        real_stat = Path.stat

        def fake_fifo_stat(self_path: Path, *, follow_symlinks: bool = True) -> Any:
            res = real_stat(self_path, follow_symlinks=follow_symlinks)
            if self_path == fifo_resolved:
                return SimpleNamespace(
                    st_mode=stat.S_IFIFO | 0o600,
                    st_nlink=1,
                    st_size=res.st_size,
                    st_mtime_ns=res.st_mtime_ns,
                    st_ctime_ns=res.st_ctime_ns,
                )
            return res

        monkeypatch.setattr(Path, "stat", fake_fifo_stat)
        with pytest.raises(ArtifactError):
            artifacts.register(fifo_sim, 9)
        monkeypatch.setattr(Path, "stat", real_stat)

        # 4) System/credential directories (~/.ssh, ~/.codex, ~/.claude, /etc, and Gateway internal data/)
        fake_home = tmp_path / "fakehome"
        for hidden_dir in (".ssh", ".codex", ".claude"):
            d = fake_home / hidden_dir
            d.mkdir(parents=True)
            f = d / "export.txt"
            f.write_text("hello", encoding="utf-8")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        for hidden_dir in (".ssh", ".codex", ".claude"):
            with pytest.raises(ArtifactError):
                artifacts.register(fake_home / hidden_dir / "export.txt", 9)

        with pytest.raises(ArtifactError):
            artifacts.register(Path("/etc/passwd"), 9)

        internal_data_file = data_dir / "internal.txt"
        internal_data_file.write_text("internal state", encoding="utf-8")
        with pytest.raises(ArtifactError):
            artifacts.register(internal_data_file, 9)

        # 5) Private filenames & suffixes
        for bad_name in (
            ".env",
            ".hidden.txt",
            "credentials.json",
            "auth.json",
            "gateway.db",
            "shadow",
            "passwd",
            "id_rsa",
            "id_ed25519",
            "config.json",
            "backup.key",
            "inbox.key",
            "release-private.pem",
            "tls.key",
            "cert.pem",
            "bundle.p12",
            "store.pfx",
            "snap.ctgbackup",
        ):
            p = tmp_path / bad_name
            p.write_text("content", encoding="utf-8")
            with pytest.raises(ArtifactError, match="不交付凭据|不能直接交付"):
                artifacts.register(p, 9)

        # 6) Disallowed extension
        exe_file = tmp_path / "tool.exe"
        exe_file.write_bytes(b"binary")
        with pytest.raises(ArtifactError):
            artifacts.register(exe_file, 9)

        # Vault must contain zero leaked temporary directories after rejections
        assert list(artifacts.vault.iterdir()) == []


def test_artifact_security_secret_content_and_cross_block_boundary(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    runtime_secret = "rt-secret-" + "9" * 18
    env_secret = "env-secret-" + "8" * 18
    env_file = tmp_path / "codex-tg.env"
    env_file.write_text(f'CUSTOM_API_TOKEN="{env_secret}"\n', encoding="utf-8")

    with UnifiedStorage(data_dir / "gateway.db") as storage:
        artifacts = Artifacts(data_dir, storage, lambda: [runtime_secret])

        # Dynamically constructed test fixtures (never literals matching secret_scan.py)
        secret_payloads = {
            "pem.txt": ("-----BEGIN " + "RSA PRIVATE KEY-----\nMIIE...").encode("ascii"),
            "tg.txt": ("token=" + "123456789:" + "A" * 24).encode("ascii"),
            "openai.txt": ("key=" + "sk-" + "a" * 36).encode("ascii"),
            "anthropic.txt": ("key=" + "sk-ant-" + "b" * 36).encode("ascii"),
            "github.txt": ("pat=" + "ghp_" + "c" * 36).encode("ascii"),
            "github_fine.txt": ("pat=" + "github_" + "pat_" + "d" * 44).encode("ascii"),
            "aws.txt": ("aws=" + "AKIA" + "E" * 16).encode("ascii"),
            "runtime.txt": f"leaked {runtime_secret} here".encode("ascii"),
        }

        for filename, content in secret_payloads.items():
            f = tmp_path / filename
            f.write_bytes(content)
            with pytest.raises(ArtifactError, match="密钥|凭据"):
                artifacts.register(f, 9)

        # Cross-1-MiB-block boundary split secret must be caught by the 8 KiB sliding window:
        # Chunk 1 ends with "\nkey=sk-zzzzzzz" (too short to match alone); chunk 2 has the remaining 29 chars.
        cross_secret = ("sk-" + "z" * 36).encode("ascii")
        boundary_file = tmp_path / "boundary.log"
        padding = b"X" * (1024 * 1024 - 15) + b"\nkey="
        boundary_file.write_bytes(padding + cross_secret + b"\ntrailer\n")
        with pytest.raises(ArtifactError, match="密钥|凭据"):
            artifacts.register(boundary_file, 9)

        # Verify env_file secret is also blocked via delivery.call_tool and never echoed
        task_id = _make_running_task(storage, engine="codex")

    token = "tok-" + "q" * 24
    _write_context(data_dir, task_id=task_id, engine="codex", token=token, expires_at=time.time() + 300)
    Credentials(data_dir / "credentials.json").save("codex", "https://relay.invalid", runtime_secret)

    env_leak = tmp_path / "env_leak.txt"
    env_leak.write_text(f"value={env_secret}", encoding="utf-8")
    result = call_tool(
        data_dir,
        data_dir / "gateway.db",
        token,
        "codex",
        9,
        7,
        "telegram_send_file",
        {"paths": [str(env_leak)]},
        env_file=env_file,
    )
    assert result["files"][0]["status"] == "REJECTED"
    assert env_secret not in json.dumps(result)
    assert runtime_secret not in json.dumps(result)


def test_artifact_security_zip_deep_scan_and_ooxml_allowlist(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with UnifiedStorage(data_dir / "gateway.db") as storage:
        artifacts = Artifacts(data_dir, storage, lambda: [])

        # 1) Path traversal inside ZIP
        z_trav = tmp_path / "traversal.zip"
        with zipfile.ZipFile(z_trav, "w") as zf:
            zf.writestr("../escape.txt", "boom")
        with pytest.raises(ArtifactError, match="异常路径"):
            artifacts.register(z_trav, 9)

        # 2) Absolute path inside ZIP
        z_abs = tmp_path / "abs.zip"
        with zipfile.ZipFile(z_abs, "w") as zf:
            zf.writestr("/etc/hosts", "127.0.0.1 localhost")
        with pytest.raises(ArtifactError, match="异常路径"):
            artifacts.register(z_abs, 9)

        # 3) Private filename inside ZIP
        z_priv = tmp_path / "priv.zip"
        with zipfile.ZipFile(z_priv, "w") as zf:
            zf.writestr("nested/.env", "FOO=bar")
        with pytest.raises(ArtifactError, match="私有配置"):
            artifacts.register(z_priv, 9)

        # 4) Symlink entry inside ZIP
        z_sym = tmp_path / "symlink.zip"
        with zipfile.ZipFile(z_sym, "w") as zf:
            info = zipfile.ZipInfo("link.txt")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, "/etc/passwd")
        with pytest.raises(ArtifactError, match="链接|加密"):
            artifacts.register(z_sym, 9)

        # 5) Encrypted entry inside ZIP (flag_bits & 1)
        z_enc = tmp_path / "encrypted.zip"
        with zipfile.ZipFile(z_enc, "w") as zf:
            zf.writestr("secret.txt", "hello")
        raw = bytearray(z_enc.read_bytes())
        # Patch general-purpose bit flag in both Local File Header (offset 6) and Central Directory Header
        raw[6] |= 0x01
        cd_offset = raw.find(b"PK\x01\x02")
        assert cd_offset > 0
        raw[cd_offset + 8] |= 0x01
        z_enc.write_bytes(bytes(raw))
        with pytest.raises(ArtifactError, match="链接|加密"):
            artifacts.register(z_enc, 9)

        # 6) Secret content inside ZIP (split across 1 MiB chunk boundary)
        z_secret = tmp_path / "secret_inside.zip"
        leaked_key = ("sk-ant-" + "f" * 36).encode("ascii")
        with zipfile.ZipFile(z_secret, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("logs/app.log", b"A" * (1024 * 1024 - 15) + b"\nkey=" + leaked_key)
        with pytest.raises(ArtifactError, match="密钥|凭据"):
            artifacts.register(z_secret, 9)

        # 6b) ZIP bomb (>10,000 entries) rejected before decompression
        z_bomb = tmp_path / "bomb.zip"
        with zipfile.ZipFile(z_bomb, "w") as zf:
            for idx in range(10_001):
                zf.writestr(f"e/{idx}.txt", "")
        with pytest.raises(ArtifactError, match="过大"):
            artifacts.register(z_bomb, 9)

        # 7) Legitimate OOXML .xlsx with _rels/.rels passes cleanly
        good_xlsx = tmp_path / "payroll.xlsx"
        with zipfile.ZipFile(good_xlsx, "w") as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr("_rels/.rels", "<Relationships/>")
            zf.writestr("xl/_rels/workbook.xml.rels", "<Relationships/>")
            zf.writestr("xl/workbook.xml", "<workbook/>")
        record_id = artifacts.register(good_xlsx, 9)
        item = storage.artifacts.get_artifact(record_id, 9)
        assert item is not None and item["name"] == "payroll.xlsx"


# ---------------------------------------------------------------------------
# 4. Immutable vault copy isolation
# ---------------------------------------------------------------------------


def test_immutable_vault_copy_survives_source_mutation(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    src = tmp_path / "snapshot.txt"
    original_bytes = b"version-1-immutable-snapshot\n"
    src.write_bytes(original_bytes)
    expected_sha = hashlib.sha256(original_bytes).hexdigest()

    with UnifiedStorage(data_dir / "gateway.db") as storage:
        artifacts = Artifacts(data_dir, storage, lambda: [])
        record_id = artifacts.register(src, 9)

        # Mutate and even delete source after registration
        src.write_bytes(b"version-2-mutated-later\n")
        src.unlink()

        item = storage.artifacts.get_artifact(record_id, 9)
        assert item is not None
        vault_file = Path(item["stored_path"])
        assert vault_file.is_file()
        assert vault_file.read_bytes() == original_bytes
        assert item["sha256"] == expected_sha
        assert hashlib.sha256(vault_file.read_bytes()).hexdigest() == expected_sha


# ---------------------------------------------------------------------------
# 5. Real >48 MB (49,000,000 bytes) file splitting & real .merge.py execution
# ---------------------------------------------------------------------------


def test_real_over_48mb_chunking_and_merge_py_byte_exact_restore(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    total_size = 49_000_000
    assert total_size > CHUNK_SIZE

    large_file = tmp_path / "large-archive.tar"
    # Build deterministic 49,000,000-byte binary content (includes \r, \n, \x00 to verify O_BINARY safety)
    pattern = bytes(range(256)) * 4096  # 1 MiB binary block with all byte values 0x00..0xFF
    expected_hash = hashlib.sha256()
    remaining = total_size
    with large_file.open("wb") as out:
        while remaining > 0:
            chunk = pattern if remaining >= len(pattern) else pattern[:remaining]
            out.write(chunk)
            expected_hash.update(chunk)
            remaining -= len(chunk)
    expected_sha = expected_hash.hexdigest()

    with UnifiedStorage(data_dir / "gateway.db") as storage:
        artifacts = Artifacts(data_dir, storage, lambda: [])
        record_id = artifacts.register(large_file, 9)
        item = storage.artifacts.get_artifact(record_id, 9)
        assert item is not None
        assert item["size"] == total_size
        assert item["sha256"] == expected_sha

        parts = artifacts.parts(item)
        # Expect: part001 (48,000,000), part002 (1,000,000), .merge.json, .merge.py
        assert len(parts) == 4
        names = [Path(p["path"]).name for p in parts]
        assert names == [
            "large-archive.tar.part001",
            "large-archive.tar.part002",
            "large-archive.tar.merge.json",
            "large-archive.tar.merge.py",
        ]
        assert parts[0]["size"] == CHUNK_SIZE
        assert parts[1]["size"] == total_size - CHUNK_SIZE

        manifest = json.loads(Path(parts[2]["path"]).read_text(encoding="utf-8"))
        assert manifest["file"] == "large-archive.tar"
        assert manifest["size"] == total_size
        assert manifest["sha256"] == expected_sha
        assert len(manifest["parts"]) == 2

        # Copy all delivered artifacts into a completely independent restore directory
        restore_dir = tmp_path / "restore_target"
        restore_dir.mkdir()
        for part in parts:
            src_part = Path(part["path"])
            (restore_dir / src_part.name).write_bytes(src_part.read_bytes())

        # Execute .merge.py in a real Python subprocess
        merge_script = restore_dir / "large-archive.tar.merge.py"
        proc = subprocess.run(
            [sys.executable, str(merge_script)],
            cwd=restore_dir,
            check=True,
            capture_output=True,
            text=True,
        )
        assert "Restored: large-archive.tar" in proc.stdout

        restored_file = restore_dir / "large-archive.tar"
        assert restored_file.is_file()
        assert restored_file.stat().st_size == total_size
        restored_hash = hashlib.sha256()
        with restored_file.open("rb") as fh:
            while block := fh.read(1024 * 1024):
                restored_hash.update(block)
        assert restored_hash.hexdigest() == expected_sha


def test_custom_chunk_size_constructor_override(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    sample = tmp_path / "custom.txt"
    sample.write_bytes(b"0123456789" * 10)  # 100 bytes

    with UnifiedStorage(data_dir / "gateway.db") as storage:
        artifacts = Artifacts(data_dir, storage, lambda: [], chunk_size=40)
        record_id = artifacts.register(sample, 9)
        item = storage.artifacts.get_artifact(record_id, 9)
        assert item is not None
        parts = artifacts.parts(item)
        # 40 + 40 + 20 + merge.json + merge.py = 5 parts
        assert len(parts) == 5
        assert [p["size"] for p in parts[:3]] == [40, 40, 20]


def test_parts_crash_retry_with_leftover_merge_files_is_idempotent(tmp_path: Path) -> None:
    """Crash after writing .part/.merge.json/.merge.py but before DB commit must retry cleanly."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    original_bytes = bytes(range(256)) + b"binary-tail-\r\n\x00-end"
    expected_sha = hashlib.sha256(original_bytes).hexdigest()
    sample = tmp_path / "crash-resume.tar"
    sample.write_bytes(original_bytes)

    with UnifiedStorage(data_dir / "gateway.db") as storage:
        artifacts = Artifacts(data_dir, storage, lambda: [], chunk_size=100)
        record_id = artifacts.register(sample, 9)
        item = storage.artifacts.get_artifact(record_id, 9)
        assert item is not None

        # Simulate prior crash after writing partial/stale files to disk before _save_parts() committed
        vault_source = Path(item["stored_path"])
        vault_source.with_name(f"{vault_source.name}.part001").write_bytes(b"corrupt-stale-part")
        vault_source.with_name(f"{vault_source.name}.merge.json").write_text("{broken json", encoding="utf-8")
        vault_source.with_name(f"{vault_source.name}.merge.py").write_text("# stale script", encoding="utf-8")
        assert storage.artifacts.list_parts(record_id) == []

        # Retry parts(): must atomically replace stale files without FileExistsError
        parts = artifacts.parts(item)
        assert len(parts) == 5  # 100 + 100 + 75 + .merge.json + .merge.py

        restore_dir = tmp_path / "restore_after_crash"
        restore_dir.mkdir()
        for part in parts:
            src_part = Path(part["path"])
            (restore_dir / src_part.name).write_bytes(src_part.read_bytes())

        merge_script = restore_dir / f"{vault_source.name}.merge.py"
        proc = subprocess.run(
            [sys.executable, str(merge_script)],
            cwd=restore_dir,
            check=True,
            capture_output=True,
            text=True,
        )
        assert f"Restored: {vault_source.name}" in proc.stdout
        restored = restore_dir / vault_source.name
        assert restored.read_bytes() == original_bytes
        assert hashlib.sha256(restored.read_bytes()).hexdigest() == expected_sha


# ---------------------------------------------------------------------------
# 6. Receipt verification, idempotent redelivery & Topic delivery (DeliveryService)
# ---------------------------------------------------------------------------


class _FakeTelegramDelivery:
    def __init__(self) -> None:
        self.sent_texts: list[tuple[int, str, int | None]] = []
        self.sent_docs: list[tuple[int, str, int | None]] = []

    async def send(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
    ) -> list[int]:
        self.sent_texts.append((chat_id, text, message_thread_id))
        return [len(self.sent_texts)]

    async def send_document(
        self,
        chat_id: int,
        path: Path,
        caption: str = "",
        *,
        message_thread_id: int | None = None,
    ) -> dict[str, Any]:
        self.sent_docs.append((chat_id, path.name, message_thread_id))
        return {
            "message_id": 100 + len(self.sent_docs),
            "document": {"file_id": f"fid-{path.name}"},
        }


def _make_delivery_service(
    data_dir: Path,
    *,
    chunk_size: int | None = None,
) -> tuple[DeliveryService, UnifiedStorage, _FakeTelegramDelivery]:
    db_path = data_dir / "gateway.db"
    storage = UnifiedStorage(db_path)
    tg = _FakeTelegramDelivery()
    service = DeliveryService(
        data_dir=data_dir,
        database_path=db_path,
        storage=storage,
        telegram=tg,
        allowed_chat_id=9,
        allowed_user_id=7,
        secrets_provider=lambda: [],
        chunk_size=chunk_size,
    )
    return service, storage, tg


@pytest.mark.asyncio
async def test_deliver_artifact_idempotent_resume_and_missing_receipt_rejection(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    service, storage, tg = _make_delivery_service(data_dir, chunk_size=30)
    try:
        # Cross-platform updating() must work cleanly on Windows & POSIX without fcntl crash
        assert service.updating() is False

        src = tmp_path / "multi.txt"
        src.write_bytes(b"abcdefghij" * 7)  # 70 bytes -> 3 data parts + merge.json + merge.py = 5 parts
        record_id = service.artifacts.register(src, 9)
        item = storage.artifacts.claim_artifact(9)
        assert item is not None

        uploaded_names: list[str] = []
        fail_part2_once = True

        async def flaky_send_document(
            chat_id: int,
            path: Path,
            caption: str = "",
            *,
            message_thread_id: int | None = None,
        ) -> dict[str, Any]:
            nonlocal fail_part2_once
            assert chat_id == 9
            assert message_thread_id is None
            if path.name.endswith(".part002") and fail_part2_once:
                fail_part2_once = False
                raise TelegramDeliveryUncertain("network dropped mid-upload")
            uploaded_names.append(path.name)
            return {
                "message_id": 1000 + len(uploaded_names),
                "document": {"file_id": f"tg-fid-{len(uploaded_names)}"},
            }

        tg.send_document = flaky_send_document  # type: ignore[method-assign]

        # First attempt: part001 confirmed, part002 uncertain
        with pytest.raises(TelegramDeliveryUncertain):
            await service.deliver_artifact(item)
        storage.artifacts.set_state(record_id, "UNKNOWN", "network dropped mid-upload")

        parts_after_fail = storage.artifacts.list_parts(record_id)
        assert parts_after_fail[0]["message_id"] == 1001
        assert parts_after_fail[0]["file_id"] == "tg-fid-1"
        assert parts_after_fail[1]["message_id"] is None
        assert parts_after_fail[1]["attempts"] == 1

        # Resend: part001 MUST be skipped (idempotent), remaining parts delivered
        assert storage.artifacts.resend_artifact(record_id, 9) is True
        claimed_again = storage.artifacts.claim_artifact(9)
        assert claimed_again is not None
        await service.deliver_artifact(claimed_again)

        assert uploaded_names.count("multi.txt.part001") == 1
        assert uploaded_names.count("multi.txt.part002") == 1
        assert uploaded_names.count("multi.txt.part003") == 1
        assert uploaded_names.count("multi.txt.merge.json") == 1
        assert uploaded_names.count("multi.txt.merge.py") == 1
        final_art = storage.artifacts.get_artifact(record_id, 9)
        assert final_art is not None and final_art["status"] == "DELIVERED"

        # Missing file_id in Telegram response MUST raise TelegramDeliveryUncertain
        src2 = tmp_path / "single.txt"
        src2.write_text("check missing file_id", encoding="utf-8")
        rec2 = service.artifacts.register(src2, 9)
        item2 = storage.artifacts.claim_artifact(9)
        assert item2 is not None

        async def incomplete_ack(
            chat_id: int,
            path: Path,
            caption: str = "",
            *,
            message_thread_id: int | None = None,
        ) -> dict[str, Any]:
            return {"message_id": 2001, "document": {}}  # missing file_id!

        tg.send_document = incomplete_ack  # type: ignore[method-assign]
        with pytest.raises(TelegramDeliveryUncertain):
            await service.deliver_artifact(item2)
        assert storage.artifacts.list_parts(rec2)[0]["message_id"] is None

        # Tampered vault part SHA-256 mismatch MUST fail with ArtifactError
        src3 = tmp_path / "tamper.txt"
        src3.write_text("intact content", encoding="utf-8")
        rec3 = service.artifacts.register(src3, 9)
        item3 = storage.artifacts.claim_artifact(9)
        assert item3 is not None
        service.artifacts.parts(item3)
        part_path = Path(storage.artifacts.list_parts(rec3)[0]["path"])
        part_path.write_text("tampered content!", encoding="utf-8")
        with pytest.raises(ArtifactError):
            await service.deliver_artifact(item3)

        # Unauthorized chat_id MUST fail with ArtifactError
        bad_item = dict(item3)
        bad_item["chat_id"] = 99999
        with pytest.raises(ArtifactError, match="授权"):
            await service.deliver_artifact(bad_item)
    finally:
        storage.close()


@pytest.mark.asyncio
async def test_delivery_service_topic_thread_routing_and_concurrent_context(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    service, storage, tg = _make_delivery_service(data_dir, chunk_size=30)
    try:
        group_chat_id = -100123456
        topic_id = 42
        storage.sessions.bind_group(group_chat_id, bound_by_user_id=7, title="Dev Forum")

        # Register two concurrent active tasks (DM codex + Topic claude)
        dm_tid = _make_running_task(storage, chat_id=9, user_id=7, engine="codex", workspace_key="dm:9")
        topic_tid = _make_running_task(
            storage,
            chat_id=group_chat_id,
            user_id=7,
            engine="claude",
            workspace_key=f"topic:{group_chat_id}:{topic_id}",
            topic_id=topic_id,
        )
        service.register_active_task(dm_tid, engine="codex", chat_id=9, workspace_key="dm:9")
        service.register_active_task(
            topic_tid,
            engine="claude",
            chat_id=group_chat_id,
            workspace_key=f"topic:{group_chat_id}:{topic_id}",
            topic_id=topic_id,
        )
        assert service.delivery_context.is_file()

        # Claude MCP call resolves topic task_id & group_chat_id even when argv chat_id is DM 9
        topic_file = tmp_path / "topic_bundle.txt"
        topic_file.write_bytes(b"0123456789" * 6)  # 60 bytes -> triggers chunk split notice
        mcp_res = call_tool(
            data_dir,
            data_dir / "gateway.db",
            service.delivery_token,
            "claude",
            9,
            7,
            "telegram_send_file",
            {"paths": [str(topic_file)]},
        )
        assert mcp_res["files"][0]["status"] == "READY"

        # Claiming across all chats delivers to group_chat_id with message_thread_id=42
        claimed = storage.artifacts.claim_artifact(None)
        assert claimed is not None
        assert claimed["chat_id"] == group_chat_id
        assert claimed["topic_id"] == topic_id
        await service.deliver_artifact(claimed)

        assert any(c == group_chat_id and t == topic_id for c, _txt, t in tg.sent_texts)
        assert len(tg.sent_docs) == 4  # 2 data parts + merge.json + merge.py
        assert all(c == group_chat_id and t == topic_id for c, _name, t in tg.sent_docs)

        # Unregistering first task keeps delivery-context.json alive for second task
        service.unregister_active_task(dm_tid)
        assert service.delivery_context.is_file()
        # Unregistering last task removes delivery-context.json
        service.unregister_active_task(topic_tid)
        assert not service.delivery_context.exists()
    finally:
        storage.close()


def test_same_engine_concurrent_mcp_delivery_task_id_binding_cwd_disambiguation_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_shared = tmp_path / "proj_shared"
    for d in (proj_a, proj_b, proj_shared):
        d.mkdir()

    service, storage, _tg = _make_delivery_service(data_dir)
    try:
        group_chat = -100777111
        storage.sessions.bind_group(group_chat, bound_by_user_id=7, title="Concurrent Lab")

        # --- Case 1: Dual concurrent Claude tasks sharing IDENTICAL cwd (DM + Topic) ---
        # Bound deterministically by CODEX_TG_DELIVERY_TASK_ID, with zero fallback on invalid ID!
        cl_dm_tid = _make_running_task(storage, chat_id=9, user_id=7, engine="claude", workspace_key="dm:9")
        cl_topic_tid = _make_running_task(
            storage,
            chat_id=group_chat,
            user_id=7,
            engine="claude",
            workspace_key=f"topic:{group_chat}:55",
            topic_id=55,
        )
        service.register_active_task(
            cl_dm_tid, engine="claude", chat_id=9, workspace_key="dm:9", cwd=str(proj_shared)
        )
        service.register_active_task(
            cl_topic_tid,
            engine="claude",
            chat_id=group_chat,
            workspace_key=f"topic:{group_chat}:55",
            topic_id=55,
            cwd=str(proj_shared),
        )

        f_dm = proj_shared / "dm_report.txt"
        f_dm.write_text("for dm", encoding="utf-8")
        f_topic = proj_shared / "topic_report.txt"
        f_topic.write_text("for topic 55", encoding="utf-8")

        monkeypatch.setenv("CODEX_TG_DELIVERY_TASK_ID", str(cl_topic_tid))
        res_topic = call_tool(
            data_dir,
            data_dir / "gateway.db",
            service.delivery_token,
            "claude",
            9,
            7,
            "telegram_send_file",
            {"paths": [str(f_topic)]},
        )
        assert res_topic["files"][0]["status"] == "READY"
        art_topic = storage.artifacts.get_artifact(int(res_topic["files"][0]["id"]), group_chat)
        assert art_topic is not None
        assert art_topic["chat_id"] == group_chat and art_topic["topic_id"] == 55
        assert art_topic["task_id"] == cl_topic_tid

        monkeypatch.setenv("CODEX_TG_DELIVERY_TASK_ID", str(cl_dm_tid))
        res_dm = call_tool(
            data_dir,
            data_dir / "gateway.db",
            service.delivery_token,
            "claude",
            9,
            7,
            "telegram_send_file",
            {"paths": [str(f_dm)]},
        )
        assert res_dm["files"][0]["status"] == "READY"
        art_dm = storage.artifacts.get_artifact(int(res_dm["files"][0]["id"]), 9)
        assert art_dm is not None
        assert art_dm["chat_id"] == 9 and art_dm["topic_id"] is None
        assert art_dm["task_id"] == cl_dm_tid

        # Status tool with exact task_id returns ONLY that task's artifacts
        st_topic = call_tool(
            data_dir,
            data_dir / "gateway.db",
            service.delivery_token,
            "claude",
            9,
            7,
            "telegram_file_status",
            {},
        )
        assert [f["name"] for f in st_topic["files"]] == ["dm_report.txt"]

        # Mismatched / non-existent task_id MUST strictly fail (NEVER fall back to another task!)
        monkeypatch.setenv("CODEX_TG_DELIVERY_TASK_ID", "999999")
        with pytest.raises(ValueError, match="not authorized|no longer running|task_id"):
            call_tool(
                data_dir,
                data_dir / "gateway.db",
                service.delivery_token,
                "claude",
                9,
                7,
                "telegram_send_file",
                {"paths": [str(f_dm)]},
            )
        monkeypatch.delenv("CODEX_TG_DELIVERY_TASK_ID", raising=False)
        service.unregister_active_task(cl_dm_tid)
        service.unregister_active_task(cl_topic_tid)
        storage.tasks.complete(cl_dm_tid, "done")
        storage.tasks.complete(cl_topic_tid, "done")

        # --- Case 2: Dual concurrent Codex tasks (shared process, NO task_id env) with DISTINCT cwds ---
        cx_a_tid = _make_running_task(
            storage,
            chat_id=group_chat,
            user_id=7,
            engine="codex",
            workspace_key=f"topic:{group_chat}:101",
            topic_id=101,
        )
        cx_b_tid = _make_running_task(
            storage,
            chat_id=group_chat,
            user_id=7,
            engine="codex",
            workspace_key=f"topic:{group_chat}:202",
            topic_id=202,
        )
        service.register_active_task(
            cx_a_tid,
            engine="codex",
            chat_id=group_chat,
            workspace_key=f"topic:{group_chat}:101",
            topic_id=101,
            cwd=str(proj_a),
        )
        service.register_active_task(
            cx_b_tid,
            engine="codex",
            chat_id=group_chat,
            workspace_key=f"topic:{group_chat}:202",
            topic_id=202,
            cwd=str(proj_b),
        )

        file_a = proj_a / "out_a.txt"
        file_a.write_text("from proj_a", encoding="utf-8")
        file_b = proj_b / "out_b.txt"
        file_b.write_text("from proj_b", encoding="utf-8")

        res_a = call_tool(
            data_dir,
            data_dir / "gateway.db",
            service.delivery_token,
            "codex",
            9,
            7,
            "telegram_send_file",
            {"paths": [str(file_a)]},
        )
        res_b = call_tool(
            data_dir,
            data_dir / "gateway.db",
            service.delivery_token,
            "codex",
            9,
            7,
            "telegram_send_file",
            {"paths": [str(file_b)]},
        )
        art_a = storage.artifacts.get_artifact(int(res_a["files"][0]["id"]), group_chat)
        art_b = storage.artifacts.get_artifact(int(res_b["files"][0]["id"]), group_chat)
        assert art_a is not None and art_a["topic_id"] == 101 and art_a["task_id"] == cx_a_tid
        assert art_b is not None and art_b["topic_id"] == 202 and art_b["task_id"] == cx_b_tid

        # Spanning files from both cwds in one call or calling telegram_file_status MUST fail closed!
        with pytest.raises(ValueError, match="span multiple concurrent"):
            call_tool(
                data_dir,
                data_dir / "gateway.db",
                service.delivery_token,
                "codex",
                9,
                7,
                "telegram_send_file",
                {"paths": [str(file_a), str(file_b)]},
            )
        with pytest.raises(ValueError, match="cannot disambiguate file status"):
            call_tool(
                data_dir,
                data_dir / "gateway.db",
                service.delivery_token,
                "codex",
                9,
                7,
                "telegram_file_status",
                {},
            )

        # --- Case 3: Dual concurrent Codex tasks sharing the SAME cwd -> MUST fail closed (never misroute!) ---
        service.unregister_active_task(cx_b_tid)
        cx_same_tid = _make_running_task(
            storage,
            chat_id=9,
            user_id=7,
            engine="codex",
            workspace_key="dm:9",
        )
        service.register_active_task(
            cx_same_tid, engine="codex", chat_id=9, workspace_key="dm:9", cwd=str(proj_a)
        )
        count_before = len(storage.artifacts.list_artifacts(group_chat, 20)) + len(
            storage.artifacts.list_artifacts(9, 20)
        )
        with pytest.raises(ValueError, match="share the same working directory"):
            call_tool(
                data_dir,
                data_dir / "gateway.db",
                service.delivery_token,
                "codex",
                9,
                7,
                "telegram_send_file",
                {"paths": [str(file_a)]},
            )
        count_after = len(storage.artifacts.list_artifacts(group_chat, 20)) + len(
            storage.artifacts.list_artifacts(9, 20)
        )
        assert count_after == count_before
    finally:
        storage.close()

