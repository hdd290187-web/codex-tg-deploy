from __future__ import annotations

import ast
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _resolve_bash() -> str:
    bash = shutil.which("bash")
    if bash:
        return bash
    git = shutil.which("git")
    if git:
        for rel in (("bin", "bash.exe"), ("usr", "bin", "bash.exe")):
            candidate = Path(git).resolve().parents[1].joinpath(*rel)
            if candidate.is_file():
                return str(candidate)
    return "bash"


def test_installer_shell_syntax() -> None:
    subprocess.run([_resolve_bash(), "-n", str(ROOT / "installer/install.sh")], check=True)


def test_installer_forces_official_codex_noninteractive_mode() -> None:
    installer = (ROOT / "installer/install.sh").read_text("utf-8")
    components = (ROOT / "gateway/codex_tg/components.py").read_text("utf-8")
    assert "from codex_cli_bin import bundled_codex_path" in components
    assert "codex_tg.updater.install_helper install-codex" in installer
    assert "codex_tg.updater.install_helper install-claude" in installer
    assert "codex_tg.updater.config_init" in installer
    assert "codex_tg.components --exec-codex" in installer
    assert "https://chatgpt.com/codex/install.sh" not in installer
    assert "sanitize_codex_install_log" in installer
    # Single authoritative config template source: install.sh must never duplicate default config.toml.
    assert "model_auto_compact_token_limit = 850000" not in installer
    assert "codex_tg.native" not in installer


def test_installer_direct_install_and_no_global_proxy() -> None:
    installer = (ROOT / "installer/install.sh").read_text("utf-8")
    assert "env -u HTTP_PROXY -u HTTPS_PROXY" in installer
    assert "export HTTP_PROXY" not in installer
    assert "export HTTPS_PROXY" not in installer


def test_updater_never_assumes_a_venv_pip_executable_exists() -> None:
    updater_files = [
        ROOT / "gateway/bin/codex-tg-updater",
        *sorted((ROOT / "gateway/codex_tg/updater").glob("*.py")),
    ]
    combined = "\n".join(path.read_text("utf-8") for path in updater_files)
    assert ".venv/bin/pip" not in combined
    assert 'str(python), "-m", "pip"' in combined
    assert "activate_runtime_venv" in combined
    assert "restore_runtime_venv" in combined
    assert not (ROOT / "gateway/codex_tg/native.py").exists()


def test_gateway_lock_contains_python310_conditional_dependencies() -> None:
    requirements = (ROOT / "gateway/requirements.lock").read_text("utf-8")
    assert "exceptiongroup==" in requirements


def test_default_password_is_not_in_frontend() -> None:
    frontend = "\n".join(
        path.read_text("utf-8")
        for path in (ROOT / "deployment-center/codex_deploy").rglob("*")
        if path.is_file() and path.suffix in {".html", ".js", ".css"}
    )
    assert "test-only-login-passphrase" not in frontend


def test_no_private_key_in_source_tree() -> None:
    for path in [ROOT / "gateway", ROOT / "installer", ROOT / "deployment-center"]:
        content = "\n".join(
            item.read_text("utf-8", errors="ignore") for item in path.rglob("*") if item.is_file()
        )
        assert "BEGIN PRIVATE KEY" not in content


def test_deployment_ui_preserves_verified_bot_token_until_deployment() -> None:
    script = (ROOT / "deployment-center/codex_deploy/static/app.js").read_text("utf-8")
    template = (ROOT / "deployment-center/codex_deploy/templates/index.html").read_text("utf-8")
    assert "verifiedToken" in script
    assert script.count('byId("bot-token").value = ""') == 1
    assert 'id="codex-pre-instructions"' in template
    assert 'id="codex-prompt-file"' in template
    assert "codex_pre_instructions_enabled" in script
    assert "codex_pre_instructions: codexPromptText()" in script


def test_installer_preserves_codex_pre_instructions_file() -> None:
    installer = (ROOT / "installer/install.sh").read_text("utf-8")
    config_init = (ROOT / "gateway/codex_tg/updater/config_init.py").read_text("utf-8")
    assert "codex-pre-instructions.txt" in installer
    assert "codex_tg.updater.config_init" in installer
    assert "CODEX_TG_CODEX_PROMPT_ENABLED" in config_init
    assert "codex_pre_instructions" in config_init
    # Staged env file must live under private 0700 TMP_DIR, never written to /etc/codex-tg.env.new.
    assert 'staged_env="$TMP_DIR/codex-tg.env.new"' in installer
    assert '--env-file "$staged_env"' in installer
    assert '--env-file /etc/codex-tg.env.new' not in installer
    # Progress detail must respect Deployment Center ProgressUpdate 240-char limit.
    assert 'os.environ["DETAIL"][:240]' in installer


def test_gateway_avoids_python311_only_imports() -> None:
    """Gateway must remain compatible with Python 3.10+ (Ubuntu 22.04)."""
    forbidden_from = {("enum", "StrEnum"), ("datetime", "UTC")}
    violations: list[str] = []
    py_targets = [
        *sorted((ROOT / "gateway").rglob("*.py")),
        ROOT / "gateway/bin/codex-tg-updater",
        ROOT / "gateway/bin/codex-tg-selftest",
    ]
    for path in py_targets:
        tree = ast.parse(path.read_text("utf-8"), filename=str(path))
        for stmt in tree.body:
            if isinstance(stmt, ast.Import) and any(a.name == "tomllib" for a in stmt.names):
                violations.append(f"{path.relative_to(ROOT)}:{stmt.lineno} unconditional import tomllib")
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if (node.module, alias.name) in forbidden_from:
                        violations.append(
                            f"{path.relative_to(ROOT)}:{node.lineno} from {node.module} import {alias.name}"
                        )
    assert violations == [], f"Python 3.11+ only imports in gateway/: {violations}"
