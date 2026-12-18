"""Run only the pre-install signature and archive checks with offline, synthetic data."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mock_center import MatrixState

ROOT = Path(__file__).resolve().parents[2]


def _shell() -> str:
    if os.name == "nt":
        git = Path(shutil.which("git") or "").resolve()
        for parent in git.parents:
            candidate = parent / "bin/bash.exe"
            if candidate.is_file():
                return str(candidate)
    return shutil.which("bash") or "bash"


def _function(script: str, name: str) -> str:
    start = script.index(f"\n{name}() {{\n") + 1
    return script[start:script.index("\n}\n", start) + 3]


def _signed_inputs(directory: Path, failure: str) -> None:
    key = Ed25519PrivateKey.generate()
    (directory / "work").mkdir()
    (directory / "work/release-public.pem").write_bytes(key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    archive = directory / "release.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        for name, data in (("VERSION", b"4.0.0\n"), ("bin/codex-tg-manage", b"# fixture, never execute\n")):
            item = tarfile.TarInfo(name)
            item.size = len(data)
            bundle.addfile(item, io.BytesIO(data))
        if failure == "link":
            link = tarfile.TarInfo("bad-link")
            link.type = tarfile.SYMTYPE
            link.linkname = "../escape"
            bundle.addfile(link)
    manifest = {"version": "4.0.0", "archive": "codex-tg-4.0.0.tar.gz", "size": archive.stat().st_size,
                "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    for name, data in (("manifest", json.dumps(manifest).encode()), ("components", b'{"format": 1}')):
        (directory / f"{name}.json").write_bytes(data)
        signature = key.sign(data)
        if failure == name:
            signature = bytes([signature[0] ^ 1]) + signature[1:]
        (directory / f"{name}.json.sig").write_bytes(signature)
    if failure == "digest":
        archive.write_bytes(archive.read_bytes() + b"changed")


@pytest.mark.parametrize("script_name", ["install.sh", "migrate-v3.sh"])
@pytest.mark.parametrize(("failure", "error"), [("", ""), ("manifest", "verification failed (manifest)"),
    ("components", "verification failed (components)"), ("digest", "SHA-256 mismatch"), ("link", "UNSAFE_ARCHIVE")])
def test_shell_authentication_precedes_unpacking(tmp_path: Path, script_name: str, failure: str, error: str) -> None:
    _signed_inputs(tmp_path, failure)
    script = (ROOT / "installer" / script_name).read_text("utf-8")
    # Deliberately do not source the full installer. No apt, sudo, systemctl, curl, account or host writes.
    functions = "\n".join(_function(script, name) for name in ("msg", "validate_url", "verify_and_unpack"))
    harness = r'''set -Eeuo pipefail
python3() { "$TEST_PYTHON" "$@"; }
die() { printf '%s\n' "$1" >&2; exit 1; }
release_curl() {
    local target="${!#}"
    case "$target" in
        work/manifest.json|work/manifest.json.sig|work/components.json|work/components.json.sig|work/release.tar.gz)
            cp -- "${target#work/}" "$target" ;;
        *) exit 96 ;;
    esac
}
TMP_DIR=work
RELEASE_BASE_URL=https://fixture.example.invalid/releases
RELEASE_MANIFEST_URL=$RELEASE_BASE_URL/latest.json
COMPONENTS_MANIFEST_URL=$RELEASE_BASE_URL/components.json
GATEWAY_VERSION=4.0.0
''' + functions + "\nverify_and_unpack\n"
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC", "PATH") if k in os.environ}
    env.update(TEST_PYTHON=Path(sys.executable).as_posix(), HOME=tmp_path.as_posix(), CODEX_TG_LANGUAGE="en")
    (tmp_path / "verify.sh").write_text(harness, encoding="utf-8", newline="\n")
    proc = subprocess.run([_shell(), "--noprofile", "--norc", "verify.sh"], cwd=tmp_path,
                          env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    if error:
        assert proc.returncode != 0 and error in proc.stderr, (proc.returncode, proc.stderr)
        if failure != "link":
            assert not (tmp_path / "work/release").exists()
    else:
        assert proc.returncode == 0, proc.stderr
        assert (tmp_path / "work/release/VERSION").read_text("ascii").strip() == "4.0.0"
    assert not (tmp_path / "escape").exists()


def test_matrix_records_read_only_verification_and_explicit_takeover(tmp_path: Path) -> None:
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    token = "matrix-only"
    (fixtures / "claim-template.json").write_text(json.dumps({"telegram_bot_token": token}), encoding="utf-8")
    (fixtures / "release-public.pem").write_text("test-public-key", encoding="ascii")
    state = MatrixState(public_base_url="https://example.invalid", installer_path=ROOT / "installer/install.sh",
        releases_dir=tmp_path / "releases", fixtures_dir=fixtures, cache_dir=None, state_dir=tmp_path / "state",
        active_version="4.0.0")
    created = state.create_deployment()
    code, script = state.render_installer(created["claim_token"])
    assert code == 200 and created["claim_token"] in script and "__CLAIM_TOKEN__" not in script
    assert state.claim(created["claim_token"], {})[0] == 200
    assert state.claim(created["claim_token"], {})[0] == 410
    assert state.set_control({"webhook_active": True})[0] == 200
    def call(method: str, **params: Any) -> Any:
        status, response = state.handle_telegram(token, method, params)
        assert status == 200 and response["ok"]
        return response["result"]
    assert call("getWebhookInfo")["url"]
    assert "deleteWebhook" not in state.telegram_summary()["counts"]
    assert call("deleteWebhook", drop_pending_updates=False)
    assert call("getWebhookInfo")["url"] == ""
    assert state.telegram_summary()["kept_pending_updates"] == [True]


def test_matrix_records_button_once_and_replays_only_the_original_data(tmp_path: Path) -> None:
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    token = "matrix-only"
    (fixtures / "claim-template.json").write_text(json.dumps({"telegram_bot_token": token}), encoding="utf-8")
    (fixtures / "release-public.pem").write_text("test-public-key", encoding="ascii")
    state = MatrixState(public_base_url="https://example.invalid", installer_path=ROOT / "installer/install.sh",
        releases_dir=tmp_path / "releases", fixtures_dir=fixtures, cache_dir=None, state_dir=tmp_path / "state",
        active_version="4.0.0")
    assert state.queue_update("arbitrary")[0] == 409
    assert state.queue_update("request")[0] == 200
    assert state.queue_update("confirm")[0] == 409
    command = state.handle_telegram(token, "getUpdates", {})[1]["result"][0]
    assert command["message"]["text"] == "/update normal" and command["message"]["from"]["id"] == 10001
    data = "upd:confirm:temporary"
    sent = state.handle_telegram(token, "sendMessage", {"chat_id": 10001, "reply_markup": {
        "inline_keyboard": [[{"callback_data": data}]]}})[1]["result"]
    assert state.telegram_summary()["confirmation_ready"] and data not in json.dumps(state.telegram_summary())
    assert state.queue_update("confirm")[0] == 200 and state.queue_update("replay")[0] == 200
    assert state.queue_update("confirm")[0] == state.queue_update("replay")[0] == 409
    replies = state.handle_telegram(token, "getUpdates", {"offset": command["update_id"] + 1})[1]["result"]
    assert len(replies) == 2
    for item, key in zip(replies, ("matrix-confirm", "matrix-replay"), strict=True):
        callback = item["callback_query"]
        assert callback["id"] == key and callback["data"] == data and callback["message"]["message_id"] == sent["message_id"]
        state.handle_telegram(token, "answerCallbackQuery", {"callback_query_id": key, "show_alert": key.endswith("replay")})
    state.resolve_release_asset("latest.json.sig")
    assert state.telegram_summary()["callback_alerts"] == {"matrix-confirm": False, "matrix-replay": True}
    assert state.telegram_summary()["latest_signatures"] == 1


def test_journal_scan_rejects_binary_and_text_canaries_without_printing_content() -> None:
    from systemd_checks import check_redaction

    marker = "sensitive-synthetic-test-marker"
    check_redaction([{"MESSAGE": "Ready", "_UID": "0"}], [marker])
    for rows in ([], [{"MESSAGE": "oops " + marker}], [{"MESSAGE": list(marker.encode())}],
                 [{"MESSAGE": ["ready", list(marker.encode())]}], [{"MESSAGE": ["ok", marker]}],
                 [{"_CMDLINE": "matrix-claim-secret-123456"}], [{"MESSAGE": f"{123456789}:" + "x" * 20}]):
        with pytest.raises(AssertionError) as exc:
            check_redaction(rows, [marker])
        assert marker not in str(exc.value)
