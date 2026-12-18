"""Filesystem and recipient boundaries shared by Telegram, recovery and the file worker."""
from __future__ import annotations

from pathlib import Path

from .i18n import t
from .storage import make_dm_workspace_key, make_topic_workspace_key


def topic_root(root: Path, chat_id: int, topic_id: int, *, create: bool = False) -> Path:
    """Use numeric IDs, never a chat title or another untrusted path component."""
    if chat_id >= 0 or topic_id < 0:
        raise ValueError(t("runtime.wrong_topic"))
    path = root
    for segment in ("topics", str(chat_id), str(topic_id)):
        path = path / segment
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(t("runtime.outside_workspace"))
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
    return path


def scoped_directory(root: Path, cwd: Path, chat: int, topic: int | None, key: str) -> Path:
    """Validate the recorded directory again immediately before an operation."""
    if not cwd.is_absolute() or root.is_symlink() or not root.is_dir():
        raise ValueError(t("runtime.outside_workspace"))
    if chat < 0:
        if key != make_topic_workspace_key(chat, topic or 0):
            raise ValueError(t("runtime.wrong_topic"))
        boundary = topic_root(root, chat, topic or 0)
    else:
        if topic is not None or key != make_dm_workspace_key(chat):
            raise ValueError(t("runtime.wrong_topic"))
        boundary = root
    resolved = cwd.resolve(strict=True)
    if not resolved.is_dir() or not resolved.is_relative_to(boundary):
        raise ValueError(t("runtime.outside_workspace"))
    return resolved


def checked_upload(path: Path, upload_dir: Path, chat_id: int, limit: int) -> Path:
    parent = upload_dir / str(chat_id)
    if (not path.is_absolute() or not path.is_file() or path.is_symlink() or upload_dir.is_symlink()
            or parent.is_symlink() or not path.resolve().is_relative_to(parent)
            or path.stat().st_nlink != 1 or path.stat().st_size > limit):
        raise ValueError(t("runtime.bad_upload"))
    return path
