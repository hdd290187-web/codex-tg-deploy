"""Persistence-boundary metadata filtering and secret-pattern redaction helpers.

This leaf module has zero internal dependencies so storage repositories,
schema migrations, backup restore, and engine operational layers can all
enforce identical defense-in-depth scrubbing without circular imports.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

_MAX_SANITIZE_DEPTH: int = 32

_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_NON_ALNUM_RE = re.compile(r"[^a-zA-Z0-9]+")

# Careful regex wording avoids self-matching scripts/secret_scan.py and
# tests/test_static_security.py literals.
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]{1,32} )?PRIVATE KEY-----"
    r"(?:(?!-----BEGIN )[\s\S])*?"
    r"-----END (?:[A-Z0-9 ]{1,32} )?PRIVATE KEY-----"
)
_PEM_HEADER_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]{1,32} )?PRIVATE KEY-----"
    r"(?:[ \t]*\r?\n[ \t]*[A-Za-z0-9+/=]{16,})*"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization['\"]?\s*[:=]\s*['\"]?(?:bearer|basic|token|apikey)\s+)"
    r"(?!\[REDACTED(?:_[A-Z_]+)?\](?:[\s'\",;)}\]]|$))"
    r"[^\s'\",;)}\]]+"
)
_X_API_KEY_HEADER_RE = re.compile(
    r"(?i)(x-api-key['\"]?\s*[:=]\s*['\"]?)"
    r"(?!\[REDACTED(?:_[A-Z_]+)?\](?:[\s'\",;)}\]]|$))"
    r"[^\s'\",;)}\]]+"
)
_BEARER_RE = re.compile(
    r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"
)
_BASIC_AUTH_RE = re.compile(
    r"\b(Basic\s+)(?=[A-Za-z0-9+/=]*[0-9+/=])[A-Za-z0-9+/=]{12,}(?![A-Za-z0-9+/=])"
)
_BOT_URL_TOKEN_RE = re.compile(
    r"(?i)(/bot)\d{6,15}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"
)
_BOT_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])\d{6,15}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"
)
_API_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9._-])"
    r"(?:sk-ant-|sk-proj-|sk-|xai-|gsk_|tvly-)[A-Za-z0-9._-]{10,}"
    r"(?![A-Za-z0-9._-])"
)
_GITHUB_AWS_KEY_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16})\b"
)
_URL_CREDS_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]{1,15}://)([^\s/@?#'\"<>]+)@"
)

# Explicit safe allowlist enforced by engine layers before persisting TurnRequest
# metadata into GoalStore (fail-closed defense-in-depth).
SAFE_ENGINE_GOAL_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "chat_id",
        "topic_id",
        "task_id",
        "thread_id",
        "session_id",
        "workspace_key",
        "cwd",
        "model",
        "effort",
        "plan_effort",
        "mode",
        "phase",
        "source",
        "source_ref",
        "auto_compact",
        "token_budget",
        "tokens_used",
        "max_tokens",
        "context_tokens",
        "token_count",
    }
)

_SENSITIVE_EXACT_TOKENS: frozenset[str] = frozenset(
    {
        "endpoint",
        "endpoints",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "passphrase",
        "pwd",
        "authorization",
        "auth",
        "headers",
        "header",
        "credential",
        "credentials",
        "creds",
        "bearer",
        "cookie",
        "cookies",
        "jwt",
        "apikey",
        "apikeys",
        "privatekey",
        "secretkey",
        "accesskey",
        "signingkey",
        "encryptionkey",
        "masterkey",
        "sshkey",
        "authtoken",
        "bottoken",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "apitoken",
        "bearertoken",
        "sessiontoken",
        "csrftoken",
        "xsrftoken",
        "oauthtoken",
        "deliverytoken",
        "telegramtoken",
    }
)

_SENSITIVE_COMPACT_SUBSTRINGS: tuple[str, ...] = (
    "apikey",
    "secret",
    "password",
    "passwd",
    "passphrase",
    "authorization",
    "credential",
    "privatekey",
    "secretkey",
    "accesskey",
    "signingkey",
    "encryptionkey",
    "masterkey",
    "sshkey",
    "endpoint",
    "bearer",
    "cookie",
    "headers",
    "authtoken",
    "bottoken",
    "accesstoken",
    "refreshtoken",
    "apitoken",
    "bearertoken",
    "sessiontoken",
    "csrftoken",
    "xsrftoken",
    "oauthtoken",
    "deliverytoken",
    "telegramtoken",
)

_SENSITIVE_KEY_QUALIFIERS: frozenset[str] = frozenset(
    {
        "api",
        "auth",
        "private",
        "priv",
        "secret",
        "access",
        "signing",
        "sign",
        "encrypt",
        "encryption",
        "decrypt",
        "decryption",
        "master",
        "ssh",
        "tls",
        "ssl",
        "pem",
        "client",
        "service",
        "bot",
        "openai",
        "anthropic",
        "claude",
        "codex",
        "telegram",
        "aws",
        "github",
        "bearer",
        "hmac",
        "aes",
        "rsa",
        "ed25519",
        "x",
    }
)

_TOKEN_CREDENTIAL_QUALIFIERS: frozenset[str] = frozenset(
    {
        "auth",
        "api",
        "bot",
        "access",
        "refresh",
        "id",
        "bearer",
        "secret",
        "private",
        "session",
        "csrf",
        "xsrf",
        "oauth",
        "jwt",
        "delivery",
        "telegram",
        "user",
        "client",
        "service",
        "webhook",
        "verify",
        "reset",
        "invite",
        "personal",
        "pat",
        "github",
        "gitlab",
        "openai",
        "anthropic",
        "claude",
        "codex",
        "x",
    }
)

_TOKEN_METRIC_WORDS: frozenset[str] = frozenset(
    {
        "budget",
        "used",
        "usage",
        "max",
        "min",
        "limit",
        "count",
        "total",
        "context",
        "window",
        "input",
        "output",
        "prompt",
        "completion",
        "cached",
        "cache",
        "reasoning",
        "remaining",
        "consumed",
        "spent",
        "rate",
        "ratio",
        "stats",
        "threshold",
        "target",
        "quota",
        "allowance",
        "compact",
        "effective",
    }
)

_SAFE_COMPACT_TOKEN_KEYS: frozenset[str] = frozenset(
    {
        "tokenbudget",
        "tokensused",
        "maxtokens",
        "mintokens",
        "contexttokens",
        "tokencount",
        "tokenscount",
        "tokenlimit",
        "tokenusage",
        "totaltokens",
        "inputtokens",
        "outputtokens",
        "prompttokens",
        "completiontokens",
        "cachedtokens",
        "cachedinputtokens",
        "cachecreationinputtokens",
        "reasoningoutputtokens",
        "remainingtokens",
        "tokensremaining",
        "autocompacttokenlimit",
        "effectivetotaltokens",
    }
)


def _split_key_tokens(key: str) -> tuple[str, ...]:
    spaced = _CAMEL_BOUNDARY_RE.sub("_", key)
    return tuple(part.lower() for part in _NON_ALNUM_RE.split(spaced) if part)


def is_sensitive_metadata_key(key: str) -> bool:
    """Return ``True`` when ``key`` names a secret/credential/endpoint field.

    Preserves legitimate LLM token-accounting keys (``token_budget``,
    ``tokens_used``, ``max_tokens``, ``context_tokens``, ``token_count``, etc.)
    and structural identifiers such as ``workspace_key``.
    """
    tokens = _split_key_tokens(key)
    if not tokens:
        return False
    token_set = set(tokens)
    compact = "".join(tokens)

    if token_set & _SENSITIVE_EXACT_TOKENS:
        return True
    if any(marker in compact for marker in _SENSITIVE_COMPACT_SUBSTRINGS):
        return True

    if "key" in token_set or "keys" in token_set:
        if len(tokens) == 1:
            return True
        if token_set & _SENSITIVE_KEY_QUALIFIERS:
            return True

    if "token" in compact:
        if token_set & _TOKEN_CREDENTIAL_QUALIFIERS:
            return True
        if compact in _SAFE_COMPACT_TOKEN_KEYS:
            return False
        return not (
            ("token" in token_set or "tokens" in token_set)
            and bool(token_set & _TOKEN_METRIC_WORDS)
        )

    return False


def redact_secret_patterns(text: str) -> str:
    """Redact credential patterns in free text while preserving normal prose."""
    if not text:
        return ""
    result = text
    if "-----BEGIN " in result:
        result = _PEM_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", result)
        result = _PEM_HEADER_RE.sub("[REDACTED_PRIVATE_KEY]", result)
    result = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", result)
    result = _X_API_KEY_HEADER_RE.sub(r"\1[REDACTED]", result)
    result = _BEARER_RE.sub(r"\1[REDACTED]", result)
    result = _BASIC_AUTH_RE.sub(r"\1[REDACTED]", result)
    result = _URL_CREDS_RE.sub(r"\1[REDACTED]@", result)
    result = _BOT_URL_TOKEN_RE.sub(r"\1[REDACTED_BOT_TOKEN]", result)
    result = _BOT_TOKEN_RE.sub("[REDACTED_BOT_TOKEN]", result)
    result = _API_KEY_RE.sub("[REDACTED_API_KEY]", result)
    result = _GITHUB_AWS_KEY_RE.sub("[REDACTED_API_KEY]", result)
    return result


def _sanitize_value(value: Any, *, depth: int) -> Any:
    if depth > _MAX_SANITIZE_DEPTH:
        return "[TRUNCATED]"
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for raw_key, nested in value.items():
            key_str = str(raw_key)
            if is_sensitive_metadata_key(key_str):
                continue
            cleaned[key_str] = _sanitize_value(nested, depth=depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, depth=depth + 1) for item in value]
    if isinstance(value, str):
        return redact_secret_patterns(value)
    return value


def sanitize_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """Recursively strip sensitive keys and redact secret patterns in ``metadata``."""
    if metadata is None:
        return {}
    cleaned = _sanitize_value(metadata, depth=0)
    return cleaned if isinstance(cleaned, dict) else {}


def sanitize_engine_goal_metadata(
    metadata: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Fail-closed engine-layer filter for ``TurnRequest.metadata`` before GoalStore writes.

    Returns ``None`` when ``metadata`` is empty/absent so existing persisted
    metadata is preserved on resume; otherwise retains only allowlisted safe
    keys after recursive key stripping and secret-pattern redaction.
    """
    if not metadata:
        return None
    allowlisted: dict[str, Any] = {}
    for raw_key, value in metadata.items():
        key_str = str(raw_key)
        if key_str.lower() not in SAFE_ENGINE_GOAL_METADATA_KEYS:
            continue
        if is_sensitive_metadata_key(key_str):
            continue
        allowlisted[key_str] = value
    return sanitize_metadata(allowlisted)


def sanitize_metadata_json(raw: object) -> str:
    """Sanitize a persisted JSON metadata string deterministically and idempotently.

    Handles valid JSON objects, non-dict JSON values, empty/NULL values, and
    malformed non-JSON text without raising. Non-dict and invalid payloads
    normalize to ``"{}"`` matching ``GoalStore``'s read contract.
    """
    if not isinstance(raw, str) or not raw.strip():
        return "{}"
    try:
        parsed: object = json.loads(raw)
    except ValueError:
        return "{}"
    if not isinstance(parsed, dict):
        return "{}"
    return json.dumps(sanitize_metadata(parsed), ensure_ascii=False)


def sanitize_goal_detail(detail: str | None) -> str | None:
    """Redact credential patterns from an optional ``goals.detail`` string."""
    if detail is None:
        return None
    return redact_secret_patterns(detail)


__all__ = [
    "SAFE_ENGINE_GOAL_METADATA_KEYS",
    "is_sensitive_metadata_key",
    "redact_secret_patterns",
    "sanitize_engine_goal_metadata",
    "sanitize_goal_detail",
    "sanitize_metadata",
    "sanitize_metadata_json",
]
