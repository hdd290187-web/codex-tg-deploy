"""Data-only preferences shared by the installer and the offline upgrader."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .. import config_defaults as cd
from .._config_normalize import CODEX_AGENTS_THREADS_ALIAS, claude_restrictions, codex_read_only

# Match the unprivileged listener in host.assert_port_free. Keep file sizes
# and retention within positive signed integers without imposing a 20 MiB cap.
_HOST_LIMITS = {
    "CODEX_TG_UPLOAD_RETENTION_DAYS": (1, 2**63 - 1),
    "CODEX_TG_HEALTH_PORT": (1024, 65535),
    "CODEX_TG_MAX_UPLOAD_BYTES": (1, 2**63 - 1),
}


def validated_host_limits(source: Mapping[str, object]) -> dict[str, str]:
    """Keep only explicit limits. Never echo malformed environment or claim data."""
    limits = {}
    for key, (minimum, maximum) in _HOST_LIMITS.items():
        if key not in source:
            continue
        value = source[key]
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
            value = int(value)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"Invalid {key}")
        limits[key] = str(value)
    return limits


# Claude's language field accepts free text. Keep a closed set of names and
# locale tags instead of carrying instructions, paths or opaque tokens.
_LANGUAGES = frozenset({
    "chinese", "simplified chinese", "traditional chinese", "chinese (simplified)", "chinese (traditional)",
    "中文", "简体中文", "繁體中文", "繁体中文",
    "zh", "zh-cn", "zh-tw", "zh-hk", "zh-hans", "zh-hant", "english", "en", "en-us", "en-gb",
    "japanese", "日本語", "ja", "ja-jp", "korean", "한국어", "ko", "ko-kr", "german", "deutsch", "de", "de-de",
    "french", "français", "fr", "fr-fr", "spanish", "español", "es", "es-es", "italian", "it", "it-it",
    "portuguese", "português", "pt", "pt-br", "pt-pt", "russian", "русский", "ru", "ru-ru", "ukrainian", "uk",
    "arabic", "ar", "dutch", "nl", "polish", "pl", "turkish", "tr", "indonesian", "id", "hindi", "hi",
    "vietnamese", "vi", "thai", "th", "swedish", "sv", "danish", "da", "finnish", "fi", "norwegian", "no",
})
_DEFAULTS = cd.CodexTemplateOptions()
_AGENT_LIMITS = (
    ("max_threads", "max_threads", _DEFAULTS.agents_max_threads),
    (CODEX_AGENTS_THREADS_ALIAS, "max_threads", _DEFAULTS.agents_max_threads),
    ("job_max_runtime_seconds", "job_max_runtime_seconds", _DEFAULTS.agents_job_max_runtime_seconds),
)


def codex_sources(doc: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Only the selected profile can further restrict the top-level policy."""
    sources = [doc]
    if "profile" in doc:
        profile = doc["profile"]
        profiles = doc.get("profiles")
        if (not isinstance(profile, str) or not isinstance(profiles, Mapping)
                or not isinstance(profiles.get(profile), Mapping)):
            raise ValueError("Cannot determine the selected Codex profile")
        sources.append(profiles[profile])
    return sources


def portable_codex(local: Mapping[str, Any], personal: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Read only tighter numeric limits and opt-outs from the personal account."""
    sources = codex_sources(local)
    if personal is not None:
        sources.extend(codex_sources(personal))
    agents: dict[str, Any] = {}
    features: dict[str, bool] = {}
    for source in sources:
        if isinstance(table := source.get("agents"), Mapping):
            for name, key, limit in _AGENT_LIMITS:
                value = table.get(name)
                if type(value) is int and value > 0:
                    agents[key] = min(value, agents.get(key, limit))
            if table.get("enabled") is False:
                agents["enabled"] = False
        if isinstance(flags := source.get("features"), Mapping):
            for flag in cd.CODEX_STABLE_FEATURES:
                if flags.get(flag) is False:
                    features[flag] = False
            if flags.get("multi_agent") is False:
                features["multi_agent_v2"] = False
    result: dict[str, Any] = {
        "approval_policy": "never",
        "sandbox_mode": "read-only" if any(codex_read_only(source) for source in sources) else "workspace-write",
    }
    if agents:
        result["agents"] = agents
    if features:
        result["features"] = features
    for name, allowed in (("model_reasoning_effort", cd.CODEX_REASONING_EFFORTS),
                          ("plan_mode_reasoning_effort", cd.CODEX_REASONING_EFFORTS),
                          ("model_reasoning_summary", cd.CODEX_REASONING_SUMMARIES),
                          ("model_verbosity", cd.CODEX_VERBOSITY_LEVELS)):
        if local.get(name) in allowed:
            result[name] = local[name]
    return result


def portable_claude(settings: Mapping[str, Any]) -> dict[str, Any]:
    """Keep denial rules and known preferences without model-specific settings."""
    result: dict[str, Any] = {
        "permissions": {"defaultMode": "dontAsk", **claude_restrictions(settings.get("permissions", {}))},
    }
    if settings.get("effortLevel") in cd.CLAUDE_EFFORT_LEVELS:
        result["effortLevel"] = settings["effortLevel"]
    language = settings.get("language")
    if isinstance(language, str) and len(language) <= 32:
        label = language.strip(" ")
        if label.lower().replace("_", "-") in _LANGUAGES:
            result["language"] = label
    for flag in cd.CLAUDE_BOOL_KEYS:
        if settings.get(flag) is False:
            result[flag] = False
    return result
