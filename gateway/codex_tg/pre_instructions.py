"""Pre-instructions storage, native AGENTS.md sync, and developer_instructions."""
from __future__ import annotations

import hashlib
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Final

MAX_BYTES: Final[int] = 128 * 1024

AGENTS_MD_START_MARKER: Final[str] = "<!-- codex-tg:pre-instructions:start -->"
AGENTS_MD_END_MARKER: Final[str] = "<!-- codex-tg:pre-instructions:end -->"


class PromptValidationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class PromptState:
    enabled: bool
    configured: bool
    length: int
    sha256: str
    updated_at: int | None
    revision: str


def _ensure_owner_mode(path: Path) -> None:
    os.chmod(path, 0o700 if path.is_dir() else 0o600)
    geteuid = getattr(os, "geteuid", None)
    chown = getattr(os, "chown", None)
    if geteuid is not None and chown is not None and geteuid() == 0:
        chown(path, 0, 0)


def _atomic_write_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        try:
            output = os.fdopen(fd, "w", encoding="utf-8", newline="")
        except BaseException:
            os.close(fd)
            raise
        with output:
            output.write(value)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(name, 0o600)
        geteuid = getattr(os, "geteuid", None)
        chown = getattr(os, "chown", None)
        if geteuid is not None and chown is not None and geteuid() == 0:
            chown(name, 0, 0)
        os.replace(name, path)
        if hasattr(os, "O_DIRECTORY"):
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def validate_prompt(value: str) -> str:
    if not isinstance(value, str):
        raise PromptValidationError("前置 Instructions 必须是文本")
    if any(ord(c) < 32 and c not in "\t\r\n" for c in value) or "\x7f" in value:
        raise PromptValidationError("前置 Instructions 包含非文本控制字符")
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        raise PromptValidationError("前置 Instructions 必须是有效 UTF-8 文本") from None
    if len(encoded) > MAX_BYTES:
        raise PromptValidationError(f"前置 Instructions 不能超过 {MAX_BYTES // 1024} KiB")
    return value


class PromptStore:
    """Owner-only current prompt plus immutable revisions for queued tasks."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.versions = path.parent / "codex-pre-instructions.versions"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.versions.mkdir(parents=True, exist_ok=True)
        self._ensure_mode(self.versions)

    @staticmethod
    def _ensure_mode(path: Path) -> None:
        _ensure_owner_mode(path)

    @staticmethod
    def digest(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def read(self) -> str:
        try:
            if self.path.is_symlink():
                raise PromptValidationError("前置 Instructions 不能是符号链接")
            self._ensure_mode(self.path)
            return self._read(self.path)
        except FileNotFoundError:
            return ""

    @staticmethod
    def _read(path: Path) -> str:
        with path.open("rb") as source:
            raw = source.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise PromptValidationError("前置 Instructions 文件超过 128 KiB")
        try:
            # Preserve BOM, CRLF, whitespace and trailing newlines verbatim.
            return validate_prompt(raw.decode("utf-8"))
        except UnicodeError:
            raise PromptValidationError("前置 Instructions 文件不是有效 UTF-8") from None

    def save(self, value: str) -> str:
        if self.path.is_symlink():
            raise PromptValidationError("前置 Instructions 不能是符号链接")
        value = validate_prompt(value)
        revision = self.digest(value) if value else ""
        if value:
            self._atomic_write(self.versions / f"{revision}.txt", value)
        self._atomic_write(self.path, value)
        return revision

    def load_revision(self, revision: str | None) -> str:
        if not revision:
            return ""
        if len(revision) != 64 or any(c not in "0123456789abcdef" for c in revision):
            raise PromptValidationError("前置 Instructions 快照无效")
        try:
            value = self._read(self.versions / f"{revision}.txt")
        except FileNotFoundError:
            raise PromptValidationError("前置 Instructions 快照缺失，请重新提交任务") from None
        if self.digest(value) != revision:
            raise PromptValidationError("前置 Instructions 快照校验失败")
        return value

    def prune(self, retained: set[str]) -> None:
        for path in self.versions.glob("*.txt"):
            if path.stem not in retained:
                path.unlink(missing_ok=True)

    def state(self, enabled: bool, updated_at: int | None) -> PromptState:
        value = self.read()
        revision = self.digest(value) if value else ""
        return PromptState(bool(enabled and value), bool(value), len(value), revision, updated_at, revision)

    def _atomic_write(self, path: Path, value: str) -> None:
        _atomic_write_text(path, value)

    @staticmethod
    def now() -> int:
        return int(time.time())


def _format_managed_block(instructions: str) -> str:
    body = instructions.rstrip("\r\n")
    return f"{AGENTS_MD_START_MARKER}\n{body}\n{AGENTS_MD_END_MARKER}"


def _locate_managed_block(text: str) -> tuple[int, int] | None:
    start_idx = text.find(AGENTS_MD_START_MARKER)
    end_idx = text.find(AGENTS_MD_END_MARKER)
    if start_idx == -1 and end_idx == -1:
        return None
    if start_idx == -1 or end_idx == -1 or end_idx < start_idx:
        raise PromptValidationError("AGENTS.md 中的受管区块标记不完整")
    end_after = end_idx + len(AGENTS_MD_END_MARKER)
    return start_idx, end_after


def sync_agents_md(codex_home: Path, instructions: str, *, enabled: bool) -> Path | None:
    """Atomically manage the Codex-TG pre-instructions block in ``$CODEX_HOME/AGENTS.md``.

    All user-authored content outside the managed markers is preserved verbatim.
    When ``enabled`` is False or ``instructions`` is empty, only the managed
    block is removed; if no user content remains, the file is removed cleanly.
    Symlinks are rejected.
    """
    if codex_home.is_symlink():
        raise PromptValidationError("CODEX_HOME 不能是符号链接")
    target = codex_home / "AGENTS.md"
    if target.is_symlink():
        raise PromptValidationError("AGENTS.md 不能是符号链接")
    if target.exists() and not target.is_file():
        raise PromptValidationError("AGENTS.md 必须是普通文件")

    should_write = bool(enabled and instructions and instructions.strip())
    if should_write:
        validate_prompt(instructions)
        if AGENTS_MD_START_MARKER in instructions or AGENTS_MD_END_MARKER in instructions:
            raise PromptValidationError("前置 Instructions 不能包含受管区块标记")

    if target.exists():
        try:
            existing = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise PromptValidationError("AGENTS.md 不是有效 UTF-8 文件") from None
    else:
        existing = ""

    span = _locate_managed_block(existing)

    if not should_write:
        if not target.exists():
            return None
        if span is None:
            return target if existing else None
        before = existing[: span[0]]
        after = existing[span[1] :]
        has_before = bool(before.strip())
        has_after = bool(after.strip())
        if has_before and has_after:
            updated = before.rstrip("\r\n") + "\n\n" + after.lstrip("\r\n")
        elif has_before:
            updated = before.rstrip("\r\n") + "\n"
        elif has_after:
            updated = after.lstrip("\r\n")
        else:
            target.unlink(missing_ok=True)
            return None
        if updated != existing:
            _atomic_write_text(target, updated)
        return target

    block = _format_managed_block(instructions)
    if span is not None:
        before = existing[: span[0]]
        after = existing[span[1] :]
        updated = before + block + after
        if not updated.endswith("\n"):
            updated += "\n"
    elif existing:
        if existing.endswith("\n\n") or existing.endswith("\r\n\r\n"):
            updated = existing + block + "\n"
        elif existing.endswith("\n"):
            updated = existing + "\n" + block + "\n"
        else:
            updated = existing + "\n\n" + block + "\n"
    else:
        updated = block + "\n"

    if not target.exists() or updated != existing:
        _atomic_write_text(target, updated)
    return target


def _find_git_root(start: Path) -> Path | None:
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def discover_agents_md(cwd: Path, codex_home: Path | None = None) -> list[Path]:
    """Discover existing regular ``AGENTS.md`` files in official Codex precedence order.

    Order:
    1. ``$CODEX_HOME/AGENTS.md`` (global)
    2. From Git repository root down to ``cwd`` (or ``cwd`` alone if outside Git)

    Results are deduplicated by canonical path and symlinks are skipped.
    """
    candidates: list[Path] = []
    if codex_home is not None:
        effective_home = codex_home
    else:
        env_home = os.getenv("CODEX_HOME", "").strip()
        effective_home = Path(env_home) if env_home else (Path.home() / ".codex")
    candidates.append(effective_home / "AGENTS.md")

    base_dir = cwd.resolve()
    if base_dir.is_file():
        base_dir = base_dir.parent

    repo_root = _find_git_root(base_dir)
    if repo_root is not None:
        rel_parts = base_dir.relative_to(repo_root).parts
        cur = repo_root
        candidates.append(cur / "AGENTS.md")
        for part in rel_parts:
            cur = cur / part
            candidates.append(cur / "AGENTS.md")
    else:
        candidates.append(base_dir / "AGENTS.md")

    discovered: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        if path.is_symlink() or not path.exists() or not path.is_file():
            continue
        canonical = path.resolve()
        if canonical in seen:
            continue
        seen.add(canonical)
        discovered.append(canonical)
    return discovered


def compose_developer_instructions(
    prompt_store: PromptStore | None = None,
    *,
    enabled: bool = False,
    revision: str | None = None,
    extra_instructions: str | None = None,
) -> str | None:
    """Assemble official ``developer_instructions`` for ``AsyncCodex.thread_start``.

    Uses immutable ``revision`` snapshots when provided (e.g., queued tasks),
    otherwise reads the live prompt from ``prompt_store`` when ``enabled=True``.
    """
    parts: list[str] = []
    if prompt_store is not None:
        if revision:
            stored = prompt_store.load_revision(revision)
        elif enabled:
            stored = prompt_store.read()
        else:
            stored = ""
        if stored and stored.strip():
            parts.append(stored)

    if extra_instructions is not None:
        validated_extra = validate_prompt(extra_instructions)
        if validated_extra.strip():
            parts.append(validated_extra)

    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    return "\n\n".join(part.rstrip("\r\n") for part in parts)
