"""Pure three-way configuration merge, tomlkit AST write-back, and paired invariant helpers."""
from __future__ import annotations

import copy
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Final, TypeGuard

import tomlkit
from tomlkit.container import Container, OutOfOrderTableProxy
from tomlkit.items import InlineTable, Table

from ._config_normalize import (
    CODEX_AGENTS_THREADS_ALIAS,
    CODEX_AGENTS_THREADS_CANONICAL,
    CODEX_CANONICAL_MULTI_AGENT,
    CODEX_DEPRECATED_MULTI_AGENT,
    restrict_permissions,
    template_data,
)

MISSING: Any = object()

CONTEXT_WINDOW_KEY: Final[str] = "model_context_window"
AUTO_COMPACT_LIMIT_KEY: Final[str] = "model_auto_compact_token_limit"
CONTEXT_LIMITS_KEYS: Final[tuple[str, str]] = (CONTEXT_WINDOW_KEY, AUTO_COMPACT_LIMIT_KEY)
CONTEXT_LIMITS_CONFLICT_PATH: Final[str] = f"{CONTEXT_WINDOW_KEY}/{AUTO_COMPACT_LIMIT_KEY}"

_TOML_CONTAINER_TYPES: Final[tuple[type[Any], ...]] = (
    Table,
    InlineTable,
    OutOfOrderTableProxy,
    Container,
)
_CODEX_AST_MIGRATIONS: Final[tuple[tuple[str, str, str], ...]] = (
    ("agents", CODEX_AGENTS_THREADS_ALIAS, CODEX_AGENTS_THREADS_CANONICAL),
    ("features", CODEX_DEPRECATED_MULTI_AGENT, CODEX_CANONICAL_MULTI_AGENT),
)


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


def bind_template(
    engine: str, local: dict[str, Any], template: dict[str, Any],
) -> dict[str, Any]:
    """Freeze routing, executable settings and permissions before resolving any conflicts."""
    from .config_defaults import DEFAULT_CODEX_BASE_URL, DEFAULT_CODEX_ENV_KEY, DEFAULT_CODEX_PROVIDER_ID

    portable = template_data(engine, template)
    if engine == "claude":
        portable["permissions"] = copy.deepcopy(local.get("permissions", {}))
    else:
        pid = str(local.get("model_provider") or DEFAULT_CODEX_PROVIDER_ID)
        local_providers = local.get("model_providers", {})
        if not isinstance(local_providers, dict):
            raise ValueError("model_providers must be a table")
        target = copy.deepcopy(local_providers)
        if pid != "openai":
            # The name and retry/transport settings are portable. The credential
            # destination and all auth metadata are always local, even on first sync.
            source = portable.get("model_providers", {}).get(pid, {})
            saved = target.get(pid, {})
            if not isinstance(saved, dict):
                raise ValueError("Invalid model provider")
            if not saved:
                saved = {"name": "Codex TG", "base_url": DEFAULT_CODEX_BASE_URL}
            saved.update(source)
            if pid == DEFAULT_CODEX_PROVIDER_ID:
                saved.update(env_key=DEFAULT_CODEX_ENV_KEY, wire_api="responses", requires_openai_auth=False)
            target[pid] = saved
        portable["model_provider"] = pid
        if target:
            portable["model_providers"] = target
        else:
            portable.pop("model_providers", None)
        if local.get("sandbox_mode") == "read-only":
            portable["sandbox_mode"] = "read-only"
    restrict_permissions(engine, portable)
    return portable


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


def _is_positive_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def has_invalid_context_limits_pair(doc: Mapping[str, Any]) -> bool:
    """Return True when both context window and compact limit are positive ints with compact >= ctx."""
    ctx = doc.get(CONTEXT_WINDOW_KEY)
    compact = doc.get(AUTO_COMPACT_LIMIT_KEY)
    return _is_positive_int(ctx) and _is_positive_int(compact) and compact >= ctx


def needs_context_limits_pair_resolution(
    merged: Mapping[str, Any],
    local_doc: Mapping[str, Any],
    template_doc: Mapping[str, Any],
) -> bool:
    """Return True when merging two individually valid sides created compact >= ctx."""
    return (
        has_invalid_context_limits_pair(merged)
        and not has_invalid_context_limits_pair(local_doc)
        and not has_invalid_context_limits_pair(template_doc)
    )


def apply_context_limits_pair(merged: dict[str, Any], source: Mapping[str, Any]) -> None:
    """Apply ``(model_context_window, model_auto_compact_token_limit)`` atomically from ``source``."""
    for key in CONTEXT_LIMITS_KEYS:
        if key in source:
            merged[key] = copy.deepcopy(source[key])
        else:
            merged.pop(key, None)


def _build_toml_value(value: Any, *, inline: bool) -> Any:
    if isinstance(value, dict):
        return _build_toml_table(value, inline=inline)
    if inline and isinstance(value, list):
        arr = tomlkit.array()
        for entry in value:
            arr.append(_build_toml_value(entry, inline=True))
        return arr
    return tomlkit.item(value)


def _build_toml_table(mapping: Mapping[str, Any], *, inline: bool = False) -> Any:
    if inline:
        inline_tbl = tomlkit.inline_table()
        for key, val in mapping.items():
            inline_tbl.append(key, _build_toml_value(val, inline=True))
        return inline_tbl
    only_dicts = bool(mapping) and all(isinstance(v, dict) for v in mapping.values())
    tbl = tomlkit.table(is_super_table=only_dicts)
    for key, val in mapping.items():
        if not isinstance(val, dict):
            tbl.add(key, tomlkit.item(val))
    for key, val in mapping.items():
        if isinstance(val, dict):
            tbl.add(key, _build_toml_table(val, inline=False))
    return tbl


def _iter_containers(node: Any) -> Iterator[Container]:
    if isinstance(node, Container):
        yield node
    elif isinstance(node, (Table, InlineTable)):
        yield node.value
    elif isinstance(node, OutOfOrderTableProxy):
        for tbl in node._tables:
            yield from _iter_containers(tbl)


def _has_dotted_key(parent: Any, key: str) -> bool:
    """Return True if ``key`` is declared as a dotted super-table inside ``parent``."""
    for container in _iter_containers(parent):
        for entry_key, _ in container.body:
            if entry_key is not None and entry_key.key == key and entry_key.is_dotted():
                return True
    return False


def _existing_toml_item(node: Any, key: str) -> Any:
    if isinstance(node, Container):
        return node.item(key)
    if isinstance(node, (Table, InlineTable)):
        return node.value.item(key)
    if isinstance(node, OutOfOrderTableProxy):
        for tbl in node._tables:
            if key in tbl:
                return _existing_toml_item(tbl, key)
    return None


def _find_owner_container(node: Any, key: str) -> tuple[Container | None, bool]:
    if isinstance(node, Container):
        return (node, False) if key in node else (None, False)
    if isinstance(node, Table):
        return (node.value, False) if key in node else (None, False)
    if isinstance(node, InlineTable):
        return (node.value, True) if key in node else (None, True)
    if isinstance(node, OutOfOrderTableProxy):
        for tbl in node._tables:
            if key in tbl:
                return _find_owner_container(tbl, key)
    return None, False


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


def _migrate_codex_section_key(
    document: Any,
    section: str,
    old_key: str,
    new_key: str,
    desired_root: Mapping[str, Any],
) -> bool:
    if section not in document:
        return False
    node = document[section]
    if not isinstance(node, _TOML_CONTAINER_TYPES) or old_key not in node:
        return False

    desired_section = desired_root.get(section)
    if not isinstance(desired_section, Mapping) or old_key in desired_section:
        return False

    replaced = False
    if (
        new_key in desired_section
        and not isinstance(desired_section[new_key], dict)
        and new_key not in node
    ):
        owner, is_inline = _find_owner_container(node, old_key)
        old_item = _existing_toml_item(node, old_key)
        if owner is not None and not isinstance(old_item, _TOML_CONTAINER_TYPES):
            new_item = tomlkit.item(desired_section[new_key])
            _copy_scalar_trivia(old_item, new_item, is_inline=is_inline)
            owner._replace(old_key, new_key, new_item)
            replaced = True

    if replaced:
        return True

    deleted = False
    while (
        section in document
        and isinstance(document[section], _TOML_CONTAINER_TYPES)
        and old_key in document[section]
    ):
        del document[section][old_key]
        deleted = True
    return deleted


def _migrate_codex_toml_ast(document: Any, desired_root: Mapping[str, Any]) -> Any:
    mutated = False
    for section, old_key, new_key in _CODEX_AST_MIGRATIONS:
        if _migrate_codex_section_key(document, section, old_key, new_key, desired_root):
            mutated = True
    if mutated:
        # Re-parse after in-place key renames so Container / OutOfOrderTableProxy views stay synced.
        return tomlkit.parse(tomlkit.dumps(document))
    return document


def _verify_toml_roundtrip(rendered: str, expected: Mapping[str, Any]) -> bool:
    if not rendered.strip():
        return not expected
    try:
        parsed: object = tomlkit.loads(rendered).unwrap()
    except Exception:
        return False
    return isinstance(parsed, dict) and _equal(parsed, expected)


def _render_toml_fallback(original_text: str, value: Mapping[str, Any]) -> str:
    """Deterministic TOML fallback preserving leading header comments when AST edit diverges."""
    header_lines: list[str] = []
    for line in original_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            header_lines.append(line)
        elif not stripped and header_lines:
            header_lines.append("")
        else:
            break

    fresh = tomlkit.document()
    for key, item in value.items():
        if not isinstance(item, dict):
            fresh.add(key, _build_toml_value(item, inline=False))
    for key, item in value.items():
        if isinstance(item, dict):
            fresh.add(key, _build_toml_table(item, inline=False))

    body = tomlkit.dumps(fresh)
    prefix = ("\n".join(header_lines).rstrip("\n") + "\n") if any(ln.strip() for ln in header_lines) else ""
    combined = prefix + body
    if combined and not combined.endswith("\n"):
        combined += "\n"
    if _verify_toml_roundtrip(combined, value):
        return combined
    raw = tomlkit.dumps(dict(value))
    return raw if (not raw or raw.endswith("\n")) else raw + "\n"


def render_toml(text: str, value: dict[str, Any]) -> str:
    """Update a TOML document in-place via tomlkit AST, preserving comments and formatting."""
    cleaned = text.lstrip("\ufeff")
    document: Any = tomlkit.parse(cleaned) if cleaned else tomlkit.document()
    document = _migrate_codex_toml_ast(document, value)

    def update(node: Any, desired: Mapping[str, Any], *, inline_new_tables: bool = False) -> None:
        is_inline = isinstance(node, InlineTable)
        use_inline_tables = is_inline or inline_new_tables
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
                if not isinstance(existing_val, _TOML_CONTAINER_TYPES) and _equal(unwrapped, item):
                    continue
                old_item = _existing_toml_item(node, key)
                new_item = _build_toml_value(item, inline=use_inline_tables)
                _copy_scalar_trivia(old_item, new_item, is_inline=is_inline)
                node[key] = new_item
            else:
                node[key] = _build_toml_value(item, inline=use_inline_tables)

        for key, item in desired.items():
            if not isinstance(item, dict):
                continue
            if key in node and isinstance(node[key], _TOML_CONTAINER_TYPES):
                child_dotted = _has_dotted_key(node, key)
                update(node[key], item, inline_new_tables=is_inline or child_dotted)
            else:
                node[key] = _build_toml_table(item, inline=use_inline_tables)

    try:
        update(document, value)
        rendered = tomlkit.dumps(document)
        if rendered and not rendered.endswith("\n"):
            rendered += "\n"
    except Exception:
        return _render_toml_fallback(cleaned, value)

    if not _verify_toml_roundtrip(rendered, value):
        return _render_toml_fallback(cleaned, value)
    return rendered
