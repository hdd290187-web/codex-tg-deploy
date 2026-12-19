#!/usr/bin/env python3
"""Offline consistency checks. Parse project files without importing or running application code."""

from __future__ import annotations

import ast
import hashlib
import html
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from string import Formatter
from urllib.parse import unquote, urlsplit

from jinja2 import Environment, TemplateSyntaxError, nodes

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = "gateway/codex_tg"
WEB = "deployment-center/codex_deploy"
UPDATER = f"{GATEWAY}/updater"
DEMO = f"{WEB}/demo"
RELEASE = "release-tools"
# More specific source trees come first. The installer uses the updater's messages.
SCOPES = {
    UPDATER: UPDATER,
    "gateway/bin": UPDATER,
    "installer": UPDATER,
    DEMO: DEMO,
    WEB: WEB,
    GATEWAY: GATEWAY,
    RELEASE: RELEASE,
}
CATALOGS = {scope if scope == DEMO else f"{scope}/locales": scope for scope in SCOPES.values()}
CATALOGS[f"{GATEWAY}/locales/runtime"] = GATEWAY
LANGUAGES = ("en", "zh-CN")
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
Fields = Counter[tuple[str, str, str | None]]


def project_files(root: Path) -> Iterator[str]:
    """Include new, untracked resources too. Do not descend into local environments or caches."""
    generated = {".git", "__pycache__", "node_modules", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
    for folder, dirs, names in os.walk(root):
        path = Path(folder)
        dirs[:] = [
            d
            for d in dirs
            if d not in generated
            and not (path / d).is_symlink()
            and (path / d).resolve() == path / d
            and not (path / d / "pyvenv.cfg").is_file()
            and not (path / d / "CACHEDIR.TAG").is_file()
        ]
        for name in names:
            yield (path / name).relative_to(root).as_posix()


def literal(tree: ast.Module, name: str) -> str | None:
    values = []
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == name for target in targets):
                values.append(node.value)
    if len(values) == 1 and isinstance(values[0], ast.Constant) and isinstance(values[0].value, str):
        return values[0].value
    return None


def catalog_object(pairs: list[tuple[str, object]]) -> dict[str, Fields]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        if not key.strip() or not isinstance(value, str) or not value.strip():
            raise ValueError(f"expected nonempty key and string for {key!r}")
        fields: Fields = Counter()
        try:
            for _, name, spec, conversion in Formatter().parse(value):
                if name is not None:
                    if not name.isidentifier() or conversion not in (None, "s", "r", "a"):
                        raise ValueError("expected a named field with a valid conversion")
                    fields[name, spec or "", conversion] += 1
        except ValueError as exc:
            raise ValueError(f"invalid placeholder in {key!r}: {exc}") from exc
        result[key] = fields
    return result


class Project:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.files = set(project_files(self.root))
        self.errors: list[str] = []
        self.messages: dict[str, dict[str, Fields]] = {}

    def read(self, file: str) -> str:
        path = self.root / file
        try:
            if file not in self.files or not path.resolve().is_relative_to(self.root) or not path.is_file():
                raise ValueError("missing or outside project")
            return path.read_text(encoding="utf-8")
        except (OSError, RuntimeError, ValueError) as exc:
            self.errors.append(f"{file}: {exc}")
            return ""

    def metadata(self) -> None:
        version = self.read("VERSION").strip()
        if not re.fullmatch(VERSION, version):
            self.errors.append("VERSION: expected major.minor.patch")
        try:
            project = tomllib.loads(self.read("pyproject.toml"))["project"]
            if project["version"] != version:
                raise ValueError
            declared = project.get("license-files")
            if (project.get("license") != "MIT" or not isinstance(declared, list)
                    or len(declared) != 2 or "LICENSE" not in declared or "THIRD_PARTY_NOTICES.md" not in declared):
                self.errors.append("pyproject.toml: expected MIT and both distribution notices")
        except (ValueError, KeyError, TypeError):
            self.errors.append(f"pyproject.toml: expected [project] version {version}")
        # The Gateway also ships alone. Its copy must track the top-level terms.
        license_text = self.read("LICENSE")
        try:
            approved = literal(ast.parse(self.read(f"{RELEASE}/release_fs.py")), "MIT_SHA256")
        except SyntaxError:
            approved = None
        if (not license_text.startswith("MIT License\n\nCopyright (c) ")
                or self.read("gateway/LICENSE") != license_text
                or hashlib.sha256(license_text.encode("utf-8")).hexdigest() != approved):
            self.errors.append("LICENSE: expected the complete reviewed MIT license in LICENSE and gateway/LICENSE")
        for notice in ("THIRD_PARTY_NOTICES.md", "gateway/THIRD_PARTY_NOTICES.md"):
            if not self.read(notice).strip():
                self.errors.append(f"{notice}: missing distribution notices")
        for package in (GATEWAY, WEB):
            self.constant(f"{package}/__init__.py", "__version__", version)

        # Only the current release heading counts, never examples or prose about older versions.
        sections = re.split(r"^##[ \t]+", markdown(self.read("CHANGELOG.md")), flags=re.M)[1:]
        if sections and re.fullmatch(r"\[?Unreleased\]?\s*", sections[0].partition("\n")[0], re.I):
            sections.pop(0)
        heading, _, notes = (sections[0] if sections else "").partition("\n")
        heading = re.sub(r"^\[?Unreleased\]?\s*[-–—:]?\s*", "", heading, flags=re.I)
        if not notes.strip() or not re.match(rf"^\[?{re.escape(version)}(?:\]|\s|$)", heading):
            self.errors.append(
                f"CHANGELOG.md: expected a current release or Unreleased heading and notes for {version}"
            )

        # The dependency graph can process deployment-center without its parent directory.
        mirror = "deployment-center/requirements.txt"
        if self.read(mirror) != self.read("requirements-center.lock"):
            self.errors.append(f"{mirror}: copy requirements-center.lock here to keep standalone pins in sync")

        versions: dict[str, tuple[str, str]] = {}
        for file in ("gateway/requirements.lock", "requirements-center.lock", "requirements-dev.lock"):
            pins: dict[str, str] = {}
            for number, line in enumerate(self.read(file).splitlines(), 1):
                line = line.partition("#")[0].strip()
                if not line:
                    continue
                match = re.fullmatch(r"([\w.-]+)==([0-9][\w.+-]*)", line, re.ASCII)
                if not match:
                    self.errors.append(f"{file}:{number}: expected a pinned dependency (name==version)")
                    continue
                name = re.sub(r"[-_.]+", "-", match[1].lower())
                if name in pins:
                    self.errors.append(f"{file}:{number}: duplicate pin {name}")
                pins[name] = match[2]
                other, source = versions.setdefault(name, (match[2], file))
                if other != match[2]:
                    self.errors.append(f"{file}:{number}: {name} differs from {source} ({other})")
            if not pins:
                self.errors.append(f"{file}: no pins")
            if file == "gateway/requirements.lock":
                sdk = pins.get("openai-codex", "")
                if not re.fullmatch(VERSION, sdk) or sdk != pins.get("openai-codex-cli-bin"):
                    self.errors.append(f"{file}: openai-codex and openai-codex-cli-bin must have matching pins")
                else:
                    self.constant(f"{GATEWAY}/config_defaults.py", "CODEX_BASELINE_VERSION", sdk)

    def constant(self, file: str, name: str, expected: str) -> None:
        try:
            if literal(ast.parse(self.read(file)), name) != expected:
                self.errors.append(f"{file}: expected one literal {name} = {expected!r}")
        except SyntaxError as exc:
            self.errors.append(f"{file}:{exc.lineno}: {exc.msg}")

    def locales(self) -> None:
        directories = {f.rpartition("/")[0] for f in self.files if f.rpartition("/")[2] in ("en.json", "zh-CN.json")}
        origins: dict[tuple[str, str, str], str] = {}
        for folder in sorted(directories | CATALOGS.keys()):
            scope = CATALOGS.get(folder, folder)
            if folder.startswith(f"{GATEWAY}/locales/"):
                scope = GATEWAY
            pair = {}
            for language in LANGUAGES:
                file = f"{folder}/{language}.json" if folder else f"{language}.json"
                try:
                    data = json.loads(self.read(file), object_pairs_hook=catalog_object)
                    if not isinstance(data, dict) or not data:
                        raise ValueError("expected a nonempty object")
                except ValueError as exc:
                    self.errors.append(f"{file}: {exc}")
                    continue
                for key in data:
                    prior = origins.setdefault((scope, language, key), file)
                    if prior != file:
                        self.errors.append(f"{file}: duplicate key {key!r} also in {prior}")
                if language == "en":
                    self.messages.setdefault(scope, {}).update(data)
                pair[file] = data
            if len(pair) == 2:
                (en_file, en), (zh_file, zh) = pair.items()
                for key in sorted(en.keys() | zh.keys()):
                    if key not in en or key not in zh:
                        self.errors.append(f"{en_file if key not in en else zh_file}: missing key {key!r}")
                    elif en[key] != zh[key]:
                        self.errors.append(f"{zh_file}: placeholders differ from {en_file} for {key!r}")

    def sources(self) -> None:
        for file in sorted(self.files):
            python = file.endswith(".py") or file.startswith("gateway/bin/codex-tg-")
            if not python and not file.endswith((".html", ".js")):
                continue
            scope = next((s for folder, s in SCOPES.items() if file.startswith(folder + "/")), None)
            if scope is None:
                continue
            source = Source(file, scope, self.messages.get(scope, {}), self.errors)
            text = self.read(file)
            try:
                if python:
                    source.python(ast.parse(text))
                elif file.endswith(".html"):
                    source.template(text)
                else:
                    source.javascript(text)
            except (SyntaxError, TemplateSyntaxError) as exc:
                self.errors.append(f"{file}:{exc.lineno}: {exc}")

    def documents(self) -> None:
        docs = {f: markdown(self.read(f)) for f in sorted(self.files) if f.lower().endswith(".md")}
        anchors = {file: heading_ids(body) for file, body in docs.items()}
        for file, body in docs.items():
            for number, line in enumerate(body.splitlines(), 1):
                for link in links(line):
                    try:
                        url = urlsplit(html.unescape(link))
                        if url.scheme == "file" or len(url.scheme) == 1:
                            raise ValueError("local filesystem path")
                        if url.scheme or url.netloc:
                            continue
                        path = unquote(url.path, errors="strict")
                        target = self.link_target(file, path) if path else file
                        anchor = unquote(url.fragment, errors="strict")
                        if anchor and target in anchors and anchor not in anchors[target]:
                            raise ValueError("unknown anchor")
                    except (ValueError, OSError, RuntimeError) as exc:
                        self.errors.append(f"{file}:{number}: {exc} in {link!r}")

    def link_target(self, file: str, path: str) -> str:
        if any(c in path for c in ("\\", "\0", ":")):
            raise ValueError("invalid project path")
        target = self.root if path.startswith("/") else (self.root / file).parent
        for part in path.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                if target == self.root:
                    raise ValueError("path escapes project")
                target = target.parent
            else:
                # Explicit directory entries enforce the same spelling on Linux and Windows.
                if not target.is_dir() or not any(p.name == part for p in target.iterdir()):
                    raise ValueError("missing path or incorrect case")
                target /= part
                if not target.resolve().is_relative_to(self.root):
                    raise ValueError("path escapes project")
        if not target.exists() or (path.endswith("/") and not target.is_dir()):
            raise ValueError("missing path")
        return target.relative_to(self.root).as_posix()


# Positions of literal message keys and of user-facing Telegram text, respectively.
WEB_KEYS = {
    "api_error": 1,
    "DeployServiceError": 1,
    "ProviderServiceError": 1,
    "TelegramError": 0,
    "_UpstreamError": 0,
    "issue": 0,
    "_fail": 0,
}
TELEGRAM_TEXT = {
    "send": 1,
    "send_message": 1,
    "send_keyboard": 1,
    "send_or_edit_keyboard": 1,
    "answer_callback": 1,
    "edit": 2,
    "edit_keyboard": 2,
    "send_document": 2,
    "reply_text": 0,
}


def strings(node: ast.AST | nodes.Node | None) -> Iterator[str]:
    """Only literal alternatives, not fragments of concatenations or dynamic keys."""
    if isinstance(node, (ast.Constant, nodes.Const)) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, ast.IfExp):
        yield from strings(node.body)
        yield from strings(node.orelse)
    elif isinstance(node, nodes.CondExpr):
        yield from strings(node.expr1)
        yield from strings(node.expr2)


class Source:
    def __init__(self, path: str, scope: str, messages: dict[str, Fields], errors: list[str]):
        self.path, self.scope, self.messages, self.errors = path, scope, messages, errors

    def reference(self, line: int, key: str, params: set[str] | None = None) -> None:
        names = [key]
        if key not in self.messages:
            names = [key + ".one", key + ".other"]
            if not all(name in self.messages for name in names):
                self.errors.append(f"{self.path}:{line}: unknown translation {key!r} in {self.scope}")
                return
        if params is not None:
            needed = {field for name in names for field, _, _ in self.messages[name]}
            if len(names) == 2:
                needed.add("count")
            if missing := needed - params:
                self.errors.append(f"{self.path}:{line}: {key!r} needs {', '.join(sorted(missing))}")

    def visible(self, line: int, value: str, *, control: bool = True) -> None:
        # Sample only direct UI literals. Avoid protocol codes, branding, paths and internal diagnostics.
        if re.search(r"[\u3400-\u9fff]|\b[A-Za-z]{2,}[ \t]+(?:[a-z][ \t]+)?[a-z]{2,}\b", value) or (
            control and re.fullmatch(r"[A-Za-z][a-z]+[.!?]?", value.strip())
        ):
            self.errors.append(f"{self.path}:{line}: hardcoded UI text, use a translation")

    def python(self, tree: ast.Module) -> None:
        positions = {"t": 0}
        if self.scope == WEB:
            positions.update(WEB_KEYS)
        elif self.scope == UPDATER:
            positions.update(text=0, tr=0, _t=0)
        elif self.scope == RELEASE:
            positions.update(text=0, ToolError=0)
        for statement in tree.body:
            if isinstance(statement, ast.ImportFrom) and (statement.module or "").endswith(("i18n", "messages")):
                for item in statement.names:
                    if item.asname and item.name in positions:
                        positions[item.asname] = positions[item.name]
        for node in ast.walk(tree):
            if isinstance(node, ast.Subscript) and self.scope == DEMO:
                ref = node.value
                if (isinstance(ref, ast.Attribute) and ref.attr == "messages") or (
                    isinstance(ref, ast.Subscript) and isinstance(ref.value, ast.Name) and ref.value.id == "catalogs"
                ):
                    for key in strings(node.slice):
                        self.reference(node.lineno, key)
            if isinstance(node, ast.Dict) and self.scope == GATEWAY:
                fields = {
                    k.value: v for k, v in zip(node.keys, node.values, strict=True) if isinstance(k, ast.Constant)
                }
                if "callback_data" in fields and "text" in fields:
                    self.python_text(fields["text"])
            if not isinstance(node, ast.Call):
                continue
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            kwargs = {kw.arg: kw.value for kw in node.keywords}
            if name in positions and len(node.args) > positions[name]:
                params = None if None in kwargs or name in WEB_KEYS else {k for k in kwargs if k}
                for key in strings(node.args[positions[name]]):
                    self.reference(node.lineno, "update." + key if name == "_t" else key, params)
            if self.scope == GATEWAY and name in TELEGRAM_TEXT:
                index = TELEGRAM_TEXT[name]
                self.python_text(
                    node.args[index] if len(node.args) > index else kwargs.get("text") or kwargs.get("caption")
                )
            if self.scope in (UPDATER, RELEASE):
                if name in ("print", "input", "getpass", "_progress") and node.args:
                    self.python_text(node.args[0])
                for field in ("help", "description"):
                    self.python_text(kwargs.get(field))

    def python_text(self, node: ast.expr | None) -> None:
        if isinstance(node, ast.JoinedStr):
            for part in node.values:
                self.python_text(part)
        elif node is not None:
            for value in strings(node):
                self.visible(node.lineno, value)

    def template(self, text: str) -> None:
        tree = Environment().parse(text)
        for call in tree.find_all(nodes.Call):
            if isinstance(call.node, nodes.Name) and call.node.name == "t" and call.args:
                params = None if call.dyn_kwargs else {kw.key for kw in call.kwargs}
                for key in strings(call.args[0]):
                    self.reference(call.lineno, key, params)
        for attribute in tree.find_all(nodes.Getattr):
            if isinstance(attribute.node, nodes.Name) and attribute.node.name == "tr":
                self.reference(attribute.lineno, attribute.attr)
        for item in tree.find_all(nodes.Getitem):
            if isinstance(item.node, nodes.Name) and item.node.name == "tr":
                for key in strings(item.arg):
                    self.reference(item.lineno, key)
        # The demo uses literal loop lists for tr[id] and tr[phase + 'Tag'].
        for loop in tree.find_all(nodes.For):
            if not isinstance(loop.target, nodes.Name) or not isinstance(loop.iter, (nodes.List, nodes.Tuple)):
                continue
            for item in loop.find_all(nodes.Getitem):
                if not isinstance(item.node, nodes.Name) or item.node.name != "tr":
                    continue
                var, suffix = item.arg, ""
                if (
                    isinstance(var, nodes.Add)
                    and isinstance(var.right, nodes.Const)
                    and isinstance(var.right.value, str)
                ):
                    suffix, var = var.right.value, var.left
                if isinstance(var, nodes.Name) and var.name == loop.target.name:
                    for entry in loop.iter.items:
                        for key in strings(entry):
                            self.reference(item.lineno, key + suffix)
        static = re.sub(r"{{.*?}}|{%.*?%}|{#.*?#}|<!--.*?-->", blank, text, flags=re.S)
        for match in VISIBLE_HTML.finditer(static):
            self.visible(static.count("\n", 0, match.start()) + 1, match[1] or match[2], control=bool(match[1]))

    def javascript(self, text: str) -> None:
        # Tokenize first: examples inside strings and comments cannot start a call.
        tokens = [m for m in JS_TOKEN.finditer(text) if not m[0].startswith(("//", "/*"))]
        words = [m[0] for m in tokens]
        for i, word in enumerate(words):
            if word[0] in "'\"`" and i >= 2:
                before = words[i - 2 : i]
                if (before[0] in ("textContent", "innerText", "placeholder", "title") and before[1] == "=") or (
                    before[0] in ("alert", "confirm", "prompt") and before[1] == "("
                ):
                    self.visible(text.count("\n", 0, tokens[i].start()) + 1, word[1:-1])
            if word != "t" or words[i + 1 : i + 2] != ["("]:
                continue
            depth = 0
            for j in range(i + 2, len(words) - 1):
                part = words[j]
                if depth == 0 and part in (",", ")"):
                    break
                if (
                    depth == 0
                    and words[j - 1] in ("(", "?", ":")
                    and words[j + 1] in (",", ")", ":")
                    and part[0] in "'\"`"
                    and "${" not in part
                ):
                    self.reference(text.count("\n", 0, tokens[j].start()) + 1, part[1:-1])
                depth += (part == "(") - (part == ")")


JS_TOKEN = re.compile(r"""//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|[\w$]+|\S""", re.S)
VISIBLE_HTML = re.compile(
    r"""(?:\s(?:aria-label|alt|placeholder|title)=["']|<button\b[^>]*>)([^<>"']+)["'<]|>([^<>]+)(?=<)""", re.I
)


def blank(match: re.Match[str]) -> str:
    return "\n" * match[0].count("\n")


def markdown(source: str) -> str:
    """Keep line numbers while removing fenced/indented examples and HTML comments."""
    lines = []
    fence = ""
    for line in source.splitlines():
        content = re.sub(r"^(?: {0,3}> ?)+", "", line)
        if fence:
            if re.fullmatch(rf" {{0,3}}{fence[0]}{{{len(fence)},}}\s*", content):
                fence = ""
        elif match := re.match(r"^ {0,3}(`{3,}|~{3,})", content):
            fence = match[1]
        elif not content.startswith(("    ", "\t")):
            lines.append(line)
            continue
        lines.append("")
    return re.sub(r"<!--.*?-->|<pre\b[^>]*>.*?</pre>", blank, "\n".join(lines), flags=re.S | re.I)


INLINE_CODE = re.compile(r"<code\b[^>]*>.*?</code>|(`+).*?\1", re.I)
DESTINATION = r"<([^>]+)>|((?:[^\s()\\]|\\.|\([^()\s]*\))+)"
# A lookahead keeps both the image and the surrounding link in a clickable badge.
LINK = re.compile(rf"(?=(?<!\\)\[(?:[^\[\]]|\[[^\[\]]*\])*\]\(\s*(?:{DESTINATION})(?=\s|\)))")
DEFINITION = re.compile(rf"^ {{0,3}}\[(?!\^)[^]]+\]:\s*(?:{DESTINATION})")


def links(line: str) -> Iterator[str]:
    line = INLINE_CODE.sub("", line)
    for pattern in (LINK, DEFINITION):
        for match in pattern.finditer(line):
            yield re.sub(r"\\([()])", r"\1", match[1] or match[2])
    yield from re.findall(r"""<(?:a|img|source)\b[^>]*?\s(?:href|src)=["']([^"']+)["']""", line, re.I)


def heading_ids(body: str) -> set[str]:
    ids: set[str] = set()
    for match in re.finditer(r"^ {0,3}#{1,6}[ \t]+(.+?)\s*$|^([^\n]+)\n(?:=+|-+)[ \t]*$", body, re.M):
        text = re.sub(r"\s+#+$", "", match[1] or match[2])
        text = re.sub(r"!?\[([^]]*)\]\([^)]*\)", r"\1", text)
        text = html.unescape(re.sub(r"<[^>]+>", "", text)).strip().lower()
        text = re.sub(r"(?<!\w)(_{1,2})(\S.*?)\1(?!\w)", r"\2", text)
        base = re.sub(r"[^\w -]", "", text).replace(" ", "-")
        slug, count = base, 0
        while slug in ids:
            count += 1
            slug = f"{base}-{count}"
        ids.add(slug)
    ids.update(re.findall(r"""<\w+\b[^>]*?\s(?:id|name)=["']([^"']+)["']""", INLINE_CODE.sub("", body), re.I))
    return ids


def main(root: Path = ROOT) -> int:
    project = Project(root)
    project.metadata()
    project.locales()
    project.sources()
    project.documents()
    for error in sorted(project.errors):
        print(error)
    keys = sum(len(catalog) for catalog in project.messages.values())
    print(f"Project check: {keys} translation keys, {len(project.errors)} findings")
    return int(bool(project.errors))


if __name__ == "__main__":
    raise SystemExit(main())
