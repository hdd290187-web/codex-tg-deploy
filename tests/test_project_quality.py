"""Exercise the CI checks against disposable sources, catalogs and archives only."""

from __future__ import annotations

import io
import json
import runpy
import struct
import sys
import tarfile
import zlib
from pathlib import Path

import center_source
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
quality = runpy.run_path(str(SCRIPTS / "check_project.py"))
check_project = quality["main"]
secret_scan = runpy.run_path(str(SCRIPTS / "secret_scan.py"))
inspect_bytes = secret_scan["inspect_bytes"]
Capture = pytest.CaptureFixture[str]

GATEWAY = "gateway/codex_tg"
WEB = "deployment-center/codex_deploy"
UPDATER = f"{GATEWAY}/updater"
PAIRS = {
    f"{GATEWAY}/locales": "greeting",
    f"{GATEWAY}/locales/runtime": "runtime.done",
    f"{UPDATER}/locales": "update.help",
    f"{WEB}/locales": "home.title",
    f"{WEB}/demo": "prompt",
    "release-tools/locales": "tool.error",
}


def write(root: Path, name: str, data: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data, encoding="utf-8")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    write(root, "VERSION", "4.0.0\n")
    write(
        root, "pyproject.toml",
        '[project]\nversion = "4.0.0"\nlicense = "MIT"\nlicense-files = ["LICENSE", "THIRD_PARTY_NOTICES.md"]\n'
        '[tool.example]\nversion = "old"\n',
    )
    terms = (SCRIPTS.parent / "LICENSE").read_text(encoding="utf-8")
    write(root, "release-tools/release_fs.py", 'MIT_SHA256 = "4acc6670ba8cc8e409f48edc2b837cc85fc8e4709abb90c2388000a94304c5bc"\n')
    for prefix in ("", "gateway/"):
        write(root, prefix + "LICENSE", terms)
        write(root, prefix + "THIRD_PARTY_NOTICES.md", "Notices for this distribution.\n")
    for package in (GATEWAY, WEB):
        write(root, f"{package}/__init__.py", '__version__ = "4.0.0"\nraise RuntimeError("never import me")')
    write(root, "CHANGELOG.md", "# Changes\n## [Unreleased] — 4.0.0 candidate\nDetails.\n## [3.0.0]\nHistory.")
    write(root, f"{GATEWAY}/config_defaults.py", 'CODEX_BASELINE_VERSION: Final[str] = "1.2.3"')
    write(root, "gateway/requirements.lock", "openai-codex==1.2.3\nopenai-codex-cli-bin==1.2.3\nshared==1.0")
    write(root, "requirements-center.lock", "shared==1.0\nJinja2==3.1.6")
    write(root, "deployment-center/requirements.txt", "shared==1.0\nJinja2==3.1.6")
    write(root, "requirements-dev.lock", "pytest==9.2.0")
    for directory, key in PAIRS.items():
        for locale in ("en", "zh-CN"):
            write(root, f"{directory}/{locale}.json", json.dumps({key: "OK"}))
    return root


def check(root: Path, capsys: Capture, *, valid: bool = False) -> str:
    status = check_project(root)
    output = capsys.readouterr().out
    assert status == (0 if valid else 1), output
    return output


@pytest.mark.parametrize(
    ("path", "wrong"),
    [
        ("gateway/LICENSE", "MIT License\n\nCopyright (c) 2026 Someone Else\n"),
        ("LICENSE", ""),
        ("release-tools/release_fs.py", "MIT_SHA256 ="),
        ("THIRD_PARTY_NOTICES.md", "  \n"),
        ("gateway/THIRD_PARTY_NOTICES.md", ""),
        ("pyproject.toml", '[project]\nversion = "4.0.0"\nlicense = "MIT"\n'),
        ("pyproject.toml", '[project]\nversion = "4.0.0"\nlicense = "Apache-2.0"\nlicense-files = ["LICENSE", "THIRD_PARTY_NOTICES.md"]\n'),
    ],
)
def test_license_metadata_and_distributed_notices_stay_in_sync(
    project: Path, capsys: Capture, path: str, wrong: str,
) -> None:
    write(project, path, wrong)
    assert ("LICENSE" if path == "release-tools/release_fs.py" else path) in check(project, capsys)


@pytest.mark.parametrize("remove", ["Copyright", "Permission is hereby", "The above copyright", "THE SOFTWARE IS"])
def test_matching_damaged_licenses_fail_even_if_both_copies_agree(project: Path, capsys: Capture, remove: str) -> None:
    terms = (project / "LICENSE").read_text(encoding="utf-8")
    damaged = "\n\n".join(part for part in terms.split("\n\n") if not part.startswith(remove))
    assert damaged != terms
    for file in ("LICENSE", "gateway/LICENSE"):
        write(project, file, damaged)
    assert "LICENSE" in check(project, capsys)


def test_center_documents_link_only_to_files_shipped_with_the_center(tmp_path: Path) -> None:
    _, material = center_source.source_files(SCRIPTS.parent)
    for name, content in material.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    staged = quality["Project"](tmp_path)
    assert {"CHANGELOG.md", "THIRD_PARTY_NOTICES.md", "gateway/THIRD_PARTY_NOTICES.md"} <= staged.files
    staged.documents()
    assert not staged.errors


def test_valid_project_and_static_references(project: Path, capsys: Capture) -> None:
    for locale, message in [("en", "{{x}} {name}: {n:,.1f}"), ("zh-CN", "{n:,.1f} 项，{name} {{x}}")]:
        data = {"greeting": message, "tasks.one": "{count} task", "tasks.other": "{count} tasks"}
        write(project, f"{GATEWAY}/locales/{locale}.json", json.dumps(data))
    write(
        project,
        f"{GATEWAY}/router/menu.py",
        """
from ..i18n import t
# t("comment")
log.info("中文诊断")
ctx.send(chat_id, f"Project ID v{version} {t('runtime.done')}")
t("runtime.done")
t("greeting", name=user, n=5)
t("tasks", count=n)
t(f"state.{name}")
""",
    )
    write(project, "installer/self_host.py", 'from messages import text\nprint(text("update.help"))')
    write(project, "release-tools/tool.py", 'raise ToolError("tool.error")')
    write(project, f"{WEB}/demo/index.html", "{{ tr.prompt }} {{ tr[id] }}")
    write(
        project,
        f"{WEB}/templates/status.html",
        """<section></section>
{% macro badge(key) %}
{% if key %}pill-success
{% else %}pill-danger{% endif %}
{% endmacro %}<footer></footer>""",
    )
    write(project, f"{WEB}/templates/index.html", "{# {{ t('fake') }} #}{{ t('home.title') }}{{ t('job.' ~ code) }}")
    write(
        project,
        f"{WEB}/static/app.js",
        """// t("fake")
/* t("fake") */ const example = 't("fake")';
label.textContent = t("home.title"); t("state." + value);""",
    )
    check(project, capsys, valid=True)
    write(project, "CHANGELOG.md", "## [4.0.0] - 2026-01-01\nReleased.\n## [3.0.0]\nEarlier.")
    check(project, capsys, valid=True)


@pytest.mark.parametrize(
    ("file", "bad"),
    [
        ("VERSION", "4.0.0abc"),
        ("CHANGELOG.md", "## [4.0.0]\n<!-- TODO -->\n## [3.0.0]\nHistory"),
        (f"{GATEWAY}/__init__.py", '__version__ = "3.0.0"'),
        (f"{WEB}/__init__.py", '# __version__ = "4.0.0"\n__version__ = get_version()'),
        ("pyproject.toml", '[project]\nversion = "3.0.0"\n[tool.example]\nversion = "4.0.0"'),
        ("CHANGELOG.md", "## [Unreleased] — 4.0.01 candidate\nSee 4.0.0.\n## [3.0.0]\n4.0.0"),
        ("CHANGELOG.md", "```md\n## [4.0.0]\n```\n## [3.0.0]\n4.0.0"),
        ("gateway/requirements.lock", "openai-codex==1.2.3\nopenai-codex-cli-bin==1.2.4"),
        ("gateway/requirements.lock", "openai-codex==1.2.3\n# openai-codex-cli-bin==1.2.3"),
        ("gateway/requirements.lock", "openai-codex==1.2.3\nopenai-codex==1.2.3\nopenai-codex-cli-bin==1.2.3"),
        (f"{GATEWAY}/config_defaults.py", 'CODEX_BASELINE_VERSION = "0.1.0"'),
        ("requirements-center.lock", "shared==2.0"),
        ("deployment-center/requirements.txt", "-r ../requirements-center.lock"),
        ("deployment-center/requirements.txt", "shared==1.0"),
        ("deployment-center/requirements.txt", "shared==1.0\nJinja2==3.1.5"),
        ("requirements-dev.lock", "pytest>=9.0"),
    ],
)
def test_invalid_metadata(project: Path, capsys: Capture, file: str, bad: str) -> None:
    write(project, file, bad)
    assert file in check(project, capsys)


@pytest.mark.parametrize("directory", PAIRS)
def test_missing_locale_even_if_both_files_removed(project: Path, capsys: Capture, directory: str) -> None:
    for language in ("zh-CN", "en"):
        (project / directory / f"{language}.json").unlink()
        assert f"{directory}/{language}.json" in check(project, capsys)


@pytest.mark.parametrize(
    "bad",
    [
        "[]",
        "{}",
        "{",
        '{"other": "missing"}',
        '{"name": 42}',
        '{"name": "  "}',
        '{"name": "{x}", "name": "{x}"}',
        '{"name": "{x"}',
        '{"name": "{}"}',
        '{"name": "{y}"}',
        '{"name": "{x:.1f}"}',
        '{"name": "{x!r}"}',
        '{"name": "{x}{x}"}',
    ],
)
def test_unexpected_pair_checked_even_outside_known_trees(project: Path, capsys: Capture, bad: str) -> None:
    write(project, "new/ui/en.json", '{"name": "{x}"}')
    write(project, "new/ui/zh-CN.json", bad)
    assert "new/ui/zh-CN.json" in check(project, capsys)


def test_gateway_rejects_shadowing_in_both_languages(project: Path, capsys: Capture) -> None:
    for language in ("en", "zh-CN"):
        write(project, f"{GATEWAY}/locales/runtime/{language}.json", '{"greeting":"OK"}')
    output = check(project, capsys)
    assert "duplicate" in output.lower() and "greeting" in output and "runtime/" in output


@pytest.mark.parametrize(
    ("file", "source"),
    [
        (f"{GATEWAY}/app.py", 't("gone" if flag else "greeting")'),
        (f"{UPDATER}/io_ops.py", 'from .messages import text as tr\ntr("gone")'),
        ("installer/self_host.py", 'text("gone", locale)'),
        (f"{UPDATER}/workflows.py", 'self._t("gone")'),
        (f"{WEB}/demo/index.html", "{{ tr['gone'] }}"),
        (f"{WEB}/routes/login.py", 'raise api_error(401, "gone")'),
        (f"{WEB}/static/app.js", 't(active ? "home.title" : "gone")'),
        (f"{WEB}/templates/login.html", "{{ t('home.title' if ready else 'gone') }}"),
        (f"{WEB}/demo/index.html", "{{ tr.gone }}"),
        (f"{WEB}/demo/server.py", 'catalogs[lang]["gone"]'),
        (f"{WEB}/demo/engine.py", 'self.messages["gone"].format(count=1)'),
        (f"{WEB}/demo/index.html", "{% for id in ['prompt','gone'] %}{{ tr[id] }}{% endfor %}"),
        (f"{WEB}/demo/index.html", "{% for phase in ['gone'] %}{{ tr[phase + 'Tag'] }}{% endfor %}"),
        ("gateway/bin/codex-tg-selftest", '#!/usr/bin/env python3\ntext("self.gone")'),
        ("release-tools/tool.py", 'parser.t("gone")'),
        ("release-tools/tool.py", 'raise ToolError("gone")'),
    ],
)
def test_missing_static_key(project: Path, capsys: Capture, file: str, source: str) -> None:
    write(project, file, source)
    output = check(project, capsys)
    assert f"{file}:" in output and "gone" in output


def test_reference_uses_its_own_catalog_and_parameters(project: Path, capsys: Capture) -> None:
    for locale in ("en", "zh-CN"):
        write(project, f"{GATEWAY}/locales/{locale}.json", '{"greeting": "Hi {name}"}')
    write(project, f"{GATEWAY}/app.py", 't("home.title")\nt("greeting", user=1)\nt("greeting", **params)')
    output = check(project, capsys)
    assert "home.title" in output and "name" in output and "app.py:3" not in output


@pytest.mark.parametrize(
    ("file", "source"),
    [
        (f"{GATEWAY}/router/menu.py", 'ctx.send(chat_id, f"请重新选择 {value}")'),
        (f"{GATEWAY}/router/menu.py", 'button = {"text": "取消", "callback_data": "back"}'),
        (f"{WEB}/templates/home.html", "<button>Save changes</button>"),
        (f"{WEB}/demo/index.html", '<input placeholder="请输入内容">'),
        (f"{WEB}/static/app.js", 'message.textContent = "登录失败";'),
        ("release-tools/tool.py", 'parser.add_argument("--file", help="Choose a file")'),
    ],
)
def test_hardcoded_ui(project: Path, capsys: Capture, file: str, source: str) -> None:
    write(project, file, source)
    assert f"{file}:1" in check(project, capsys)


def test_secret_scan_allows_placeholders_but_detects_synthetic_tokens() -> None:
    for placeholder in (b"<BOT_TOKEN>", b"${TELEGRAM_BOT_TOKEN}", b"[REDACTED]", b"123456:..."):
        assert not inspect_bytes("example.md", b"TELEGRAM_BOT_TOKEN=" + placeholder)
    for token in (b"123456:" + b"A" * 35, b"ghp_" + b"a" * 36, b"sk-" + b"a" * 40):
        assert "credential pattern" in inspect_bytes("example.md", token)


def test_secret_scan_telegram_bot_path_distinguishes_token_from_placeholder() -> None:
    assert not inspect_bytes("example.md", b"/bot<TELEGRAM_BOT_TOKEN>/getMe")
    path = b"/bot" + b"123456:" + b"A" * 35 + b"/getMe"
    assert "credential pattern" in inspect_bytes("example.md", path)


def chunk(kind: bytes, data: bytes = b"") -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def test_secret_scan_png_with_real_crc_and_compressed_pixels() -> None:
    header = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    pixels = zlib.compress(b"\0\xff\0\0")
    end = chunk(b"IDAT", pixels) + chunk(b"IEND")
    name = "docs/assets/demo.png"
    assert not inspect_bytes(name, header + end)
    versioned = "codex-tg-deploy-4.0.0/" + name
    assert not inspect_bytes(versioned, header + end, archive=True)
    assert "binary file" in inspect_bytes(versioned, header + end)
    assert "binary file" in inspect_bytes("untrusted/" + name, header + end, archive=True)
    assert "binary file" in inspect_bytes("codex-tg-deploy-4.0.0/other/" + name, header + end, archive=True)
    for malformed in (
        header + chunk(b"tEXt", b"Author\0private") + end,
        header + chunk(b"iTXt", b"Note\0\0\0\0\0hidden") + end,
        header + chunk(b"IDAT", pixels * 2) + chunk(b"IEND"),
        header + end + b"trailing",
        header + end[:-1] + b"\0",
    ):
        assert any("PNG" in error for error in inspect_bytes(name, malformed))
        assert any("PNG" in error for error in inspect_bytes(versioned, malformed, archive=True))


def scan_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Capture, *files: tuple[str, bytes, bytes]
) -> tuple[int, str]:
    archive = tmp_path / "sample.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        for name, kind, raw in files:
            entry = tarfile.TarInfo(name)
            entry.type, entry.size = kind, len(raw)
            if entry.issym() or entry.islnk():
                entry.linkname = "file"
            bundle.addfile(entry, io.BytesIO(raw))
    monkeypatch.setattr(sys, "argv", ["secret_scan.py", "--archive", str(archive)])
    result = secret_scan["main"]()
    return result, capsys.readouterr().out


def test_secret_scan_archive_success_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Capture
) -> None:
    args = (tmp_path, monkeypatch, capsys)
    assert scan_archive(*args, ("file", tarfile.REGTYPE, b"safe"))[0] == 0
    token = "123456:" + "X" * 35
    status, output = scan_archive(*args, (token, tarfile.REGTYPE, token.encode()))
    assert status == 1 and "credential pattern" in output and token not in output


@pytest.mark.parametrize(
    ("name", "kind", "size"),
    [
        ("../escape", tarfile.REGTYPE, 1),
        ("/rooted", tarfile.REGTYPE, 1),
        (r"dir\file", tarfile.REGTYPE, 1),
        ("symlink", tarfile.SYMTYPE, 0),
        ("hardlink", tarfile.LNKTYPE, 0),
        ("file", tarfile.REGTYPE, 1),
        ("large", tarfile.REGTYPE, 2 * 1024 * 1024 + 1),
    ],
)
def test_secret_scan_archive_unsafe_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Capture, name: str, kind: bytes, size: int
) -> None:
    status, output = scan_archive(
        tmp_path, monkeypatch, capsys, ("file", tarfile.REGTYPE, b"safe"), (name, kind, b"x" * size)
    )
    assert status == 1 and "unsafe" in output


def test_links_support_github_headings_and_skip_examples(project: Path, capsys: Capture) -> None:
    write(project, "docs/Start Here.md", "# 简介 `foo`!\n## Repeat\n## Repeat\n<a id='Manual'></a>\n[up](../VERSION)")
    write(project, "docs/pic(1).png", "image")
    write(
        project,
        "README.md",
        """# Start
[中文](docs/Start%20Here.md?plain=1#%E7%AE%80%E4%BB%8B-foo)
[again](<docs/Start Here.md#repeat-1> "details")
[manual](docs/Start%20Here.md#Manual) ![image](docs/pic(1).png)
[ref]: docs/Start%20Here.md#repeat
[here](#start) [directory](docs/) [mail](mailto:team@example.invalid)
<code>[old example](missing.md)</code>
[detail](#more-info)

__More__ info
-------------
`[example](no.md)` <!-- [old](removed.md) -->

    [example](no.md)

~~~~md
[example](gone.md)
~~~~
````md
```
[example](gone.md)
````
""",
    )
    check(project, capsys, valid=True)


@pytest.mark.parametrize(
    "link",
    [
        "[bad](../VERSION)",
        "[bad](%2e%2e%2fVERSION)",
        "[bad](guide.md)",
        "[bad](Guide.md#Missing)",
        "[bad](#example)",
        "[bad](#example-code)",
        "[bad](#main-1)",
        "![bad](missing.png)",
        "[![badge](VERSION)](missing.md)",
        "[![badge](missing.png)](Guide.md)",
        "[ref]: missing.md",
        '<a href="Guide.md#wrong">Guide</a>',
    ],
)
def test_broken_links_report_document_and_line(project: Path, capsys: Capture, link: str) -> None:
    write(project.parent, "VERSION", "outside")
    write(project, "Guide.md", "# Guide\n")
    write(project, "README.md", f"# Main\n{link}\n```\n# Example\n```\n    # Example code\n")
    assert "README.md:2" in check(project, capsys)


def test_generated_cache_readme_is_not_documentation(project: Path, capsys: Capture) -> None:
    write(project, "tmp/pytest-cache/CACHEDIR.TAG", "Signature: 8a477f597d28d172789f06886806bc55")
    write(project, "tmp/pytest-cache/README.md", "[example](generated.md)")
    check(project, capsys, valid=True)


def test_local_file_uri_is_not_an_external_web_link(project: Path, capsys: Capture) -> None:
    write(project, "README.md", f"[local]({(project / 'VERSION').as_uri()})")
    assert "README.md:1" in check(project, capsys)


def test_escape_through_symlink(project: Path, capsys: Capture) -> None:
    write(project, "docs/Guide.md", "[version](../VERSION)\n[escape](link/VERSION)")
    write(project.parent, "outside/VERSION", "4.0.0")
    link, outside = project / "docs/link", project.parent / "outside"
    if sys.platform == "win32":
        # Junctions exercise resolution without requiring the Windows symlink privilege.
        from _winapi import CreateJunction

        CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    output = check(project, capsys)
    assert "Guide.md:2" in output and "Guide.md:1" not in output
