"""Signed configuration template synchronization with tomlkit AST three-way merge."""
from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

import httpx
import tomlkit
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from tomlkit.container import Container, OutOfOrderTableProxy
from tomlkit.items import InlineTable, Table

from .activity import acquire_activity
from .config_audit import validate_claude_document, validate_codex_document
from .config_files import atomic_write, config_target, redact_config

_MAX_MANIFEST_BYTES = 3 * 1024 * 1024
_ED25519_SIG_BYTES = 64
_VALID_ENGINES: frozenset[str] = frozenset({"codex", "claude"})


class ConfigSyncError(RuntimeError):
    pass


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _default_codex_home() -> Path:
    env_home = os.getenv("CODEX_HOME", "").strip()
    if env_home:
        return Path(env_home)
    return Path("/root/.codex") if os.name == "posix" else (Path.home() / ".codex")


def _paths(base: Path, engine: str) -> tuple[Path, Path]:
    if engine == "codex":
        return _default_codex_home() / "config.toml", base / "config-template-state/codex.toml"
    if engine == "claude":
        return base / "claude/settings.json", base / "config-template-state/claude.json"
    raise ConfigSyncError(f"不支持的引擎：{engine}")


MISSING: Any = object()


def _equal(left: Any, right: Any) -> bool:
    """Strict structural equality distinguishing MISSING and bool vs int."""
    if left is MISSING or right is MISSING:
        return left is right
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right, strict=True))
    return bool(left == right)


def three_way(
    base: dict[str, Any],
    current: dict[str, Any],
    template: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Three-way merge of nested configuration mappings.

    Distinguishes:
    - Template-only additions/updates/deletions -> auto-merged & recorded in ``changes``
    - Local-only additions/updates/deletions -> auto-preserved
    - Identical changes on both sides -> auto-preserved without conflict
    - Divergent edits or template deletion of locally modified keys -> recorded
      in ``conflicts`` while keeping local value in ``merged`` pending resolution.
    """
    changes: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []

    def merge(old: Any, local: Any, new: Any, path: tuple[str, ...]) -> Any:
        if (
            all(isinstance(v, dict) or v is MISSING for v in (old, local, new))
            and new is not MISSING
            and local is not MISSING
        ):
            result: dict[str, Any] = {}
            old_keys = set(old) if isinstance(old, dict) else set()
            for key in sorted(old_keys | set(local) | set(new)):
                merged_val = merge(
                    old.get(key, MISSING) if isinstance(old, dict) else MISSING,
                    local.get(key, MISSING),
                    new.get(key, MISSING),
                    (*path, key),
                )
                if merged_val is not MISSING:
                    result[key] = merged_val
            return result

        info: dict[str, Any] = {"path": ".".join(path), "keys": list(path)}
        if _equal(local, old) and not _equal(new, old):
            action = "delete" if new is MISSING else ("add" if old is MISSING else "update")
            changes.append({**info, "action": action, "source": "template"})
            return copy.deepcopy(new) if new is not MISSING else MISSING
        if _equal(new, old) or _equal(local, new):
            return copy.deepcopy(local) if local is not MISSING else MISSING
        conflicts.append(
            {
                **info,
                "local": None if local is MISSING else copy.deepcopy(local),
                "template": None if new is MISSING else copy.deepcopy(new),
                "deleted": new is MISSING,
                "base": None if old is MISSING else copy.deepcopy(old),
            }
        )
        return copy.deepcopy(local) if local is not MISSING else MISSING

    merged = merge(base, current, template, ())
    return merged if isinstance(merged, dict) else {}, changes, conflicts


def set_path(value: dict[str, Any], path: Sequence[str], item: Any, delete: bool = False) -> None:
    if not path:
        raise ValueError("path 不能为空")
    node: dict[str, Any] = value
    for key in path[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            if delete:
                return
            child = {}
            node[key] = child
        node = child
    if delete:
        node.pop(path[-1], None)
    else:
        node[path[-1]] = copy.deepcopy(item)


def _build_toml_table(mapping: Mapping[str, Any], *, inline: bool = False) -> Any:
    if inline:
        return tomlkit.item(dict(mapping))
    only_dicts = bool(mapping) and all(isinstance(v, dict) for v in mapping.values())
    tbl = tomlkit.table(is_super_table=only_dicts)
    for key, val in mapping.items():
        if not isinstance(val, dict):
            tbl.add(key, tomlkit.item(val))
    for key, val in mapping.items():
        if isinstance(val, dict):
            tbl.add(key, _build_toml_table(val, inline=False))
    return tbl


def _existing_toml_item(node: Any, key: str) -> Any:
    if isinstance(node, Container):
        return node.item(key)
    if isinstance(node, (Table, InlineTable)):
        return node.value.item(key)
    return None


def _copy_scalar_trivia(old_item: Any, new_item: Any, *, is_inline: bool) -> None:
    old_trivia = getattr(old_item, "trivia", None)
    new_trivia = getattr(new_item, "trivia", None)
    if old_trivia is None or new_trivia is None:
        return
    if old_trivia.comment:
        new_trivia.comment_ws = old_trivia.comment_ws or " "
        new_trivia.comment = old_trivia.comment
    if not is_inline and old_trivia.trail:
        new_trivia.trail = old_trivia.trail
    if not is_inline and old_trivia.indent:
        new_trivia.indent = old_trivia.indent


def render_toml(text: str, value: dict[str, Any]) -> str:
    """Update a TOML document in-place via tomlkit AST, preserving comments and formatting."""
    cleaned = text.lstrip("\ufeff")
    document = tomlkit.parse(cleaned) if cleaned else tomlkit.document()

    def update(node: Any, desired: Mapping[str, Any]) -> None:
        is_inline = isinstance(node, InlineTable)
        for key in list(node.keys()):
            if key not in desired:
                del node[key]

        # Apply scalars/lists first so newly inserted top-level keys sit cleanly before new tables.
        for key, item in desired.items():
            if isinstance(item, dict):
                continue
            if key in node:
                existing_val = node[key]
                unwrapped = existing_val.unwrap() if hasattr(existing_val, "unwrap") else existing_val
                if not isinstance(existing_val, (Table, InlineTable, OutOfOrderTableProxy, Container)) and _equal(
                    unwrapped, item
                ):
                    continue
                old_item = _existing_toml_item(node, key)
                new_item = tomlkit.item(item)
                _copy_scalar_trivia(old_item, new_item, is_inline=is_inline)
                node[key] = new_item
            else:
                node[key] = tomlkit.item(item)

        for key, item in desired.items():
            if not isinstance(item, dict):
                continue
            if key in node and isinstance(node[key], (Table, InlineTable, OutOfOrderTableProxy, Container)):
                update(node[key], item)
            else:
                node[key] = _build_toml_table(item, inline=is_inline)

    update(document, value)
    rendered = tomlkit.dumps(document)
    if rendered and not rendered.endswith("\n"):
        rendered += "\n"
    return rendered


def _resolve_local_endpoint(endpoint: str) -> Path | None:
    lower = endpoint.lower()
    if lower.startswith(("http://", "https://")):
        return None
    if lower.startswith("file://"):
        parsed = urlsplit(endpoint)
        raw_path = unquote(parsed.path)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            raw_path = f"//{parsed.netloc}{raw_path}"
        return Path(url2pathname(raw_path))
    return Path(endpoint)


class ConfigSync:
    """Ed25519-verified configuration template synchronizer and redacted exporter."""

    def __init__(self, data_dir: Path, release_base: str, public_key: Path) -> None:
        self.data_dir = data_dir
        self.release_base = release_base.rstrip("/")
        self.public_key = public_key
        self.state_file = data_dir / "config-template-state/state.json"
        self.lock = asyncio.Lock()

    def endpoint(self) -> str:
        override = os.getenv("CODEX_TG_CONFIG_TEMPLATE_URL", "").strip()
        if override:
            return override.rstrip("/") if override.lower().startswith(("http://", "https://")) else override
        if not self.release_base.lower().startswith(("http://", "https://")) and self.release_base.endswith(".json"):
            return self.release_base
        return self.release_base.rsplit("/releases", 1)[0] + "/config-templates/latest.json"

    def _state(self) -> dict[str, Any]:
        try:
            loaded = json.loads(self.state_file.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_state(self, value: dict[str, Any]) -> None:
        atomic_write(self.state_file, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    @staticmethod
    def parse(
        engine: str,
        text: str,
        *,
        validate: bool = True,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        if engine not in _VALID_ENGINES:
            raise ConfigSyncError(f"不支持的引擎：{engine}")
        normalized = text.lstrip("\ufeff")
        if allow_empty and not normalized.strip():
            return {}
        try:
            raw: object = tomlkit.loads(normalized).unwrap() if engine == "codex" else json.loads(normalized)
            if not isinstance(raw, dict):
                raise ValueError("root must be mapping")
        except Exception:
            raise ConfigSyncError(f"{engine} 配置格式无效") from None

        if allow_empty and not raw:
            return {}
        if validate:
            error = validate_codex_document(raw) if engine == "codex" else validate_claude_document(raw)
            if error:
                raise ConfigSyncError(error)
        return raw

    @staticmethod
    def render(engine: str, value: dict[str, Any]) -> str:
        if engine == "codex":
            rendered = tomlkit.dumps(value)
            return rendered if (not rendered or rendered.endswith("\n")) else rendered + "\n"
        if engine == "claude":
            return json.dumps(value, ensure_ascii=False, indent=2) + "\n"
        raise ConfigSyncError(f"不支持的引擎：{engine}")

    def local(self, engine: str) -> tuple[Path, str]:
        path = config_target(_paths(self.data_dir, engine)[0])
        return path, path.read_text(encoding="utf-8") if path.exists() else ""

    def status(self, engine: str) -> dict[str, Any]:
        path, text = self.local(engine)
        base_path = _paths(self.data_dir, engine)[1]
        base_text = base_path.read_text(encoding="utf-8") if base_path.exists() else ""
        state = self._state().get(engine, {})
        try:
            current_doc = self.parse(engine, text, validate=False, allow_empty=True)
            base_doc = self.parse(engine, base_text, validate=False, allow_empty=True)
            changed = not _equal(current_doc, base_doc)
        except ConfigSyncError:
            changed = True
        return {
            "engine": engine,
            "path": str(path),
            "template_version": state.get("version"),
            "local_hash": digest(text),
            "base_hash": digest(base_text),
            "local_modified": changed,
            "conflicts": state.get("conflicts", []),
            "pending_version": state.get("pending_version"),
        }

    def _load_public_key(self) -> Ed25519PublicKey:
        try:
            key = serialization.load_pem_public_key(self.public_key.read_bytes())
        except Exception:
            raise ConfigSyncError("配置模板公钥无法加载") from None
        if not isinstance(key, Ed25519PublicKey):
            raise ConfigSyncError("配置模板公钥必须是 Ed25519 类型")
        return key

    @staticmethod
    def _read_local_manifest_pair(manifest_path: Path) -> tuple[bytes, bytes]:
        sig_path = manifest_path.with_name(manifest_path.name + ".sig")
        if not manifest_path.is_file() or not sig_path.is_file():
            raise ConfigSyncError("本地配置模板或签名文件不存在")
        if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES or sig_path.stat().st_size != _ED25519_SIG_BYTES:
            raise ConfigSyncError("配置清单大小异常")
        return manifest_path.read_bytes(), sig_path.read_bytes()

    async def _fetch_manifest_pair(self, endpoint: str) -> tuple[bytes, bytes]:
        local_path = _resolve_local_endpoint(endpoint)
        if local_path is not None:
            return self._read_local_manifest_pair(local_path)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=8), trust_env=False) as client:
                response, signature = await asyncio.gather(
                    client.get(endpoint),
                    client.get(endpoint + ".sig"),
                )
            response.raise_for_status()
            signature.raise_for_status()
        except httpx.HTTPError as exc:
            raise ConfigSyncError(f"拉取配置模板失败：{exc}") from None
        return response.content, signature.content

    async def fetch(self) -> dict[str, Any]:
        endpoint = self.endpoint()
        public_key = self._load_public_key()
        payload: dict[str, Any] = {}
        # Two HTTP GETs can straddle an admin save; retry the signature pair once.
        attempts = 1 if _resolve_local_endpoint(endpoint) is not None else 2
        for attempt in range(attempts):
            body, sig = await self._fetch_manifest_pair(endpoint)
            if len(body) > _MAX_MANIFEST_BYTES or len(sig) != _ED25519_SIG_BYTES:
                raise ConfigSyncError("配置清单大小异常")
            try:
                public_key.verify(sig, body)
                decoded: object = json.loads(body.decode("utf-8"))
                if not isinstance(decoded, dict):
                    raise ValueError("manifest root must be object")
                payload = decoded
                break
            except Exception:
                if attempt + 1 >= attempts:
                    raise ConfigSyncError("配置模板签名校验失败") from None

        if payload.get("format") != 1:
            raise ConfigSyncError("配置模板格式版本无效")

        state = self._state()
        for engine in ("codex", "claude"):
            item = payload.get(engine)
            if not isinstance(item, dict):
                raise ConfigSyncError(f"{engine} 配置模板缺失")
            content = item.get("content")
            if not isinstance(content, str) or digest(content) != item.get("sha256"):
                raise ConfigSyncError(f"{engine} 配置模板哈希不匹配")
            version = item.get("version", payload.get("version"))
            if not re.fullmatch(r"\d+", str(version)):
                raise ConfigSyncError("配置模板版本格式无效")
            version_str = str(version)
            current_version = int(state.get(engine, {}).get("version") or 0)
            if int(version_str) < current_version:
                raise ConfigSyncError("拒绝回放旧模板；中心回滚必须发布新版本")
            item["version"] = version_str
            self.parse(engine, content, validate=True, allow_empty=(engine == "claude"))

        if "version" in payload:
            if not re.fullmatch(r"\d+", str(payload["version"])):
                raise ConfigSyncError("配置模板版本格式无效")
            payload["version"] = str(payload["version"])
        else:
            payload["version"] = str(sum(int(payload[e]["version"]) for e in ("codex", "claude")))
        return payload

    @staticmethod
    def _validate_resolutions(resolutions: Mapping[str, str] | None) -> dict[str, str]:
        if resolutions is None:
            return {}
        normalized: dict[str, str] = {}
        for key, choice in resolutions.items():
            if choice not in {"local", "template"}:
                raise ConfigSyncError(f"冲突解决策略无效：{key}={choice!r}")
            normalized[str(key)] = choice
        return normalized

    @staticmethod
    def _resolve_choice(
        engine: str,
        path: str,
        strategy: str | None,
        resolutions: Mapping[str, str],
    ) -> str | None:
        scoped = f"{engine}:{path}"
        if scoped in resolutions:
            return resolutions[scoped]
        if path in resolutions:
            return resolutions[path]
        return strategy

    async def sync(
        self,
        strategy: str | None = None,
        activate: Callable[[], Awaitable[Any]] | None = None,
        resolutions: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        if strategy not in {None, "local", "template"}:
            raise ConfigSyncError("同步策略无效")
        normalized_resolutions = self._validate_resolutions(resolutions)
        async with self.lock:
            payload = await self.fetch()
            activity = acquire_activity(self.data_dir, exclusive=True)
            if activity is None:
                raise ConfigSyncError("Agent、文件交付或维护正在执行，请稍后同步")
            with activity:
                return await self._apply(payload, strategy, activate, normalized_resolutions)

    async def _apply(
        self,
        payload: dict[str, Any],
        strategy: str | None,
        activate: Callable[[], Awaitable[Any]] | None,
        resolutions: Mapping[str, str],
    ) -> dict[str, Any]:
        state = self._state()
        conflict_state = copy.deepcopy(state)
        applied_state = copy.deepcopy(state)
        result: dict[str, Any] = {"version": str(payload["version"]), "engines": {}, "conflicts": []}
        writes: dict[Path, bytes] = {}

        for engine in ("codex", "claude"):
            path, local_text = self.local(engine)
            base_path = _paths(self.data_dir, engine)[1]
            # A first sync has no evidence that local fields came from a
            # template: retain them and ask on conflict, never delete them.
            base_text = base_path.read_text(encoding="utf-8") if base_path.exists() else ""
            template_text = payload[engine]["content"]
            version = str(payload[engine].get("version", payload["version"]))
            if int(version) < int(state.get(engine, {}).get("version") or 0):
                raise ConfigSyncError("拒绝回放旧模板；中心回滚必须发布新版本")

            base_doc = self.parse(engine, base_text, validate=False, allow_empty=True)
            local_doc = self.parse(engine, local_text, validate=False, allow_empty=True)
            template_doc = self.parse(engine, template_text, validate=True, allow_empty=(engine == "claude"))

            merged, changes, conflicts = three_way(base_doc, local_doc, template_doc)
            unresolved: list[dict[str, Any]] = []
            resolved_choices: list[tuple[dict[str, Any], str]] = []
            for conflict in conflicts:
                choice = self._resolve_choice(engine, conflict["path"], strategy, resolutions)
                if choice is None:
                    unresolved.append(conflict)
                else:
                    resolved_choices.append((conflict, choice))

            if unresolved:
                # Conflict state stores paths only, never local secrets.
                conflict_paths = [c["path"] for c in unresolved]
                conflict_state.setdefault(engine, {}).update(pending_version=version, conflicts=conflict_paths)
                result["conflicts"].extend(
                    {"engine": engine, "path": c["path"], "deleted": c["deleted"]} for c in unresolved
                )
                continue

            for conflict, choice in resolved_choices:
                if choice == "template":
                    set_path(merged, conflict["keys"], conflict["template"], conflict["deleted"])

            rendered = render_toml(local_text, merged) if engine == "codex" else self.render(engine, merged)
            if rendered.strip():
                self.parse(engine, rendered, validate=True, allow_empty=(engine == "claude"))
            if rendered != local_text:
                writes[path] = rendered.encode("utf-8")
            writes[base_path] = template_text.encode("utf-8")
            applied_state[engine] = {
                "version": version,
                "conflicts": [],
                "updated_at": int(time.time()),
                "base_hash": digest(template_text),
            }
            result["engines"][engine] = {
                "changes": changes,
                "conflicts": [c["path"] for c in conflicts],
            }

        if result["conflicts"]:
            self._write_state(conflict_state)
            return result  # all engines are applied together only after resolution

        writes[self.state_file] = (json.dumps(applied_state, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        originals: dict[Path, bytes | None] = {p: p.read_bytes() if p.exists() else None for p in writes}
        backups: list[Path] = []
        try:
            for path, raw in writes.items():
                if originals[path] is not None:
                    backup_name = f"{path.name}.before-sync-{time.time_ns()}-{uuid.uuid4().hex[:8]}"
                    backup_path = path.with_name(backup_name)
                    atomic_write(backup_path, originals[path] or b"")
                    backups.append(backup_path)
                atomic_write(path, raw)
            if activate is not None:
                await activate()
        except BaseException:
            for orig_path, orig_raw in originals.items():
                if orig_raw is None:
                    orig_path.unlink(missing_ok=True)
                else:
                    atomic_write(orig_path, orig_raw)
            for backup_path in backups:
                backup_path.unlink(missing_ok=True)
            if activate is not None:
                with contextlib.suppress(Exception):
                    await activate()
            raise
        return result

    def export(self, engine: str) -> Path:
        _, text = self.local(engine)
        value = self.parse(engine, text, validate=False, allow_empty=True)
        output = self.render(engine, redact_config(value))
        path = self.data_dir / f"agent-config-{engine}-export-{uuid.uuid4().hex}.txt"
        atomic_write(path, output.encode("utf-8"))
        return path
