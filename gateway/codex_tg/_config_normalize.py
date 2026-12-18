"""Single-source idempotent configuration normalization for Codex and Claude Code.

Normalizes legacy key aliases and deprecated keys before three-way merging,
status comparison, installer initialization, and v2 -> v3 migration.
"""
from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any, Final

CODEX_AGENTS_THREADS_CANONICAL: Final[str] = "max_threads"
CODEX_AGENTS_THREADS_ALIAS: Final[str] = "max_concurrent_threads_per_session"
CODEX_DEPRECATED_MULTI_AGENT: Final[str] = "multi_agent"
CODEX_CANONICAL_MULTI_AGENT: Final[str] = "multi_agent_v2"
CODEX_DEPRECATED_FEATURES: Final[frozenset[str]] = frozenset({CODEX_DEPRECATED_MULTI_AGENT})

CLAUDE_EFFORT_LEVELS: Final[tuple[str, ...]] = (
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)


def _clone_value(value: Any) -> Any:
    """Deeply clone a config value, converting any Mapping into a plain dict."""
    if isinstance(value, Mapping):
        return {k: _clone_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_value(item) for item in value]
    return copy.deepcopy(value)


def _clone_mapping(doc: Mapping[str, Any]) -> dict[str, Any]:
    return {k: _clone_value(v) for k, v in doc.items()}


def _is_missing_claude_effort(doc: Mapping[str, Any]) -> bool:
    raw = doc.get("effortLevel")
    return raw is None or (isinstance(raw, str) and not raw.strip())


def _normalize_claude_effort_value(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if normalized in CLAUDE_EFFORT_LEVELS else None


def _normalize_codex_doc(normalized: dict[str, Any]) -> list[str]:
    stripped: list[str] = []

    agents = normalized.get("agents")
    if isinstance(agents, dict) and CODEX_AGENTS_THREADS_ALIAS in agents:
        alias_value = agents.pop(CODEX_AGENTS_THREADS_ALIAS)
        stripped.append(f"agents.{CODEX_AGENTS_THREADS_ALIAS}")
        if CODEX_AGENTS_THREADS_CANONICAL not in agents:
            agents[CODEX_AGENTS_THREADS_CANONICAL] = alias_value

    features = normalized.get("features")
    if isinstance(features, dict) and CODEX_DEPRECATED_MULTI_AGENT in features:
        legacy_value = features.pop(CODEX_DEPRECATED_MULTI_AGENT)
        stripped.append(f"features.{CODEX_DEPRECATED_MULTI_AGENT}")
        if legacy_value is True and CODEX_CANONICAL_MULTI_AGENT not in features:
            features[CODEX_CANONICAL_MULTI_AGENT] = True

    return stripped


def _normalize_claude_doc(normalized: dict[str, Any]) -> list[str]:
    stripped: list[str] = []

    model_settings = normalized.get("modelSettings")
    if isinstance(model_settings, dict):
        removed_deprecated = False
        if "effortLevel" in model_settings:
            legacy_effort = model_settings.pop("effortLevel")
            removed_deprecated = True
            stripped.append("modelSettings.effortLevel")
            valid_effort = _normalize_claude_effort_value(legacy_effort)
            if valid_effort is not None and _is_missing_claude_effort(normalized):
                normalized["effortLevel"] = valid_effort

        empty_models: list[str] = []
        for model_name, model_cfg in list(model_settings.items()):
            if isinstance(model_cfg, dict) and "maxEffortLevel" in model_cfg:
                model_cfg.pop("maxEffortLevel", None)
                removed_deprecated = True
                stripped.append(f"modelSettings.{model_name}.maxEffortLevel")
                if not model_cfg:
                    empty_models.append(str(model_name))
        for model_name in empty_models:
            model_settings.pop(model_name, None)

        if removed_deprecated and not model_settings:
            normalized.pop("modelSettings", None)

    if "maxEffortLevel" in normalized:
        legacy_max = normalized.pop("maxEffortLevel")
        stripped.append("maxEffortLevel")
        valid_max = _normalize_claude_effort_value(legacy_max)
        if valid_max is not None and _is_missing_claude_effort(normalized):
            normalized["effortLevel"] = valid_max

    return stripped


def normalize_config_with_report(
    engine: str,
    doc: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Return an idempotently normalized deep copy of ``doc`` and stripped legacy key paths.

    Never mutates ``doc``. Raises ``ValueError`` for unsupported engines.
    """
    if engine == "codex":
        normalized = _clone_mapping(doc)
        return normalized, _normalize_codex_doc(normalized)
    if engine == "claude":
        normalized = _clone_mapping(doc)
        return normalized, _normalize_claude_doc(normalized)
    raise ValueError(f"Unsupported engine: {engine!r} (expected 'codex' or 'claude')")


def normalize_config_for_sync(engine: str, doc: Mapping[str, Any]) -> dict[str, Any]:
    """Return an idempotently normalized deep copy of ``doc`` for config sync/merge.

    Never mutates ``doc``. Raises ``ValueError`` for unsupported engines.
    """
    normalized, _ = normalize_config_with_report(engine, doc)
    return normalized


def codex_read_only(doc: Mapping[str, Any]) -> bool:
    # Do not promote a restrictive or unfamiliar named profile to workspace writes.
    profile = doc.get("default_permissions")
    return doc.get("sandbox_mode") == "read-only" or profile not in (None, ":workspace", ":danger-full-access")


def claude_restrictions(permissions: object) -> dict[str, Any]:
    """Retain local denial rules and plan-only access in a non-interactive session."""
    if not isinstance(permissions, Mapping):
        raise ValueError("Claude permissions must be an object")
    rules: dict[str, Any] = {}
    for name in ("deny", "ask"):
        if name in permissions:
            items = permissions[name]
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                raise ValueError("Invalid local Claude permission rules")
            rules[name] = list(items)
    if permissions.get("defaultMode") == "plan":
        rules["deny"] = list(dict.fromkeys([*rules.get("deny", []), "Edit", "Write", "NotebookEdit"]))
    return rules


def legacy_full_access(engine: str, doc: Mapping[str, Any]) -> bool:
    if engine == "codex":
        workspace = doc.get("sandbox_workspace_write")
        return (
            doc.get("sandbox_mode") == "danger-full-access"
            or doc.get("default_permissions") == ":danger-full-access"
            or isinstance(workspace, Mapping) and bool(workspace.get("writable_roots") or workspace.get("network_access"))
        )
    permissions = doc.get("permissions")
    return isinstance(permissions, Mapping) and permissions.get("defaultMode") == "bypassPermissions"


def restrict_permissions(engine: str, doc: dict[str, Any]) -> None:
    """Apply the portable baseline. Local full access exists only in the process."""
    if engine == "codex":
        doc["approval_policy"] = "never"
        doc["sandbox_mode"] = "read-only" if codex_read_only(doc) else "workspace-write"
        for key in ("default_permissions", "permissions", "sandbox_workspace_write"):
            doc.pop(key, None)
    elif engine == "claude":
        permissions = doc.setdefault("permissions", {})
        if not isinstance(permissions, dict):
            raise ValueError("Claude 配置模板无效：permissions 必须是对象")
        permissions.update(claude_restrictions(permissions))
        permissions["defaultMode"] = "dontAsk"
    else:
        raise ValueError("Unsupported engine")


# Signed templates distribute data, never machine trust, processes, or routing.
_CODEX_TEMPLATE_KEYS = frozenset({
    "model", "review_model", "model_provider", "model_providers", "model_reasoning_effort",
    "plan_mode_reasoning_effort", "model_reasoning_summary", "model_verbosity", "model_context_window",
    "model_auto_compact_token_limit", "approval_policy", "sandbox_mode", "web_search", "features", "agents",
})
_CLAUDE_TEMPLATE_KEYS = frozenset({
    "model", "language", "effortLevel", "modelSettings", "autoCompactEnabled", "autoMemoryEnabled",
    "fileCheckpointingEnabled", "showThinkingSummaries", "permissions",
})
_PROVIDER_DATA_KEYS = frozenset({
    "name", "supports_websockets", "websocket_connect_timeout_ms", "request_max_retries",
    "stream_max_retries", "stream_idle_timeout_ms",
})


def template_data(engine: str, document: Mapping[str, Any]) -> dict[str, Any]:
    """Return only portable, non-executable data from an installer or sync template."""
    keys = _CODEX_TEMPLATE_KEYS if engine == "codex" else _CLAUDE_TEMPLATE_KEYS
    doc = {key: _clone_value(value) for key, value in document.items() if key in keys}
    restrict_permissions(engine, doc)
    if engine == "claude":
        doc["permissions"] = {"defaultMode": "dontAsk"}
        if isinstance(models := doc.get("modelSettings"), dict):
            doc["modelSettings"] = {
                key: {"effortLevel": value["effortLevel"]} for key, value in models.items()
                if isinstance(value, dict) and "effortLevel" in value
            }
        return doc
    if isinstance(agents := doc.get("agents"), dict):
        doc["agents"] = {
            key: ({k: v for k, v in value.items() if k in {"description", "nickname_candidates"}}
                  if isinstance(value, dict) else value)
            for key, value in agents.items()
            if not isinstance(value, dict) or "description" in value
        }
    if isinstance(features := doc.get("features"), dict):
        doc["features"] = {key: value for key, value in features.items() if key in {
            "api_key_model_discovery", "image_generation", "goals", "memories", "multi_agent_v2",
        }}
    if isinstance(providers := doc.get("model_providers"), dict):
        doc["model_providers"] = {
            key: {name: v for name, v in value.items() if name in _PROVIDER_DATA_KEYS}
            for key, value in providers.items() if isinstance(value, dict)
        }
    return doc
