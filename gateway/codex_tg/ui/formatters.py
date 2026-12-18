"""Strict full-pipeline sanitization, error humanization, and Telegram UI formatters."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from ..engine.protocol import GoalStateEvent, GoalStatus, TokenUsage
from ..i18n import current_timezone, local_datetime, localize_internal, t
from ..storage.goals import GoalRecord

_ENV_SECRET_MARKERS: tuple[str, ...] = ("TOKEN", "KEY", "SECRET", "PASSWORD")
_ENV_NON_SECRET_SUFFIXES: tuple[str, ...] = (
    "_PATH",
    "_FILE",
    "_DIR",
    "_PUBLIC_KEY",
    "_ENV_KEY",
    "_KEY_NAME",
)

# Careful pattern wording avoids self-matching scripts/secret_scan.py literals.
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"
    r"[\s\S]*?"
    r"-----END (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"
)
_PEM_HEADER_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"
)
_PEM_END_RE = re.compile(
    r"-----END (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"
)
_PEM_UNCLOSED_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----[ \t]*"
    r"(?:\r?\n(?:"
    r"[ \t]*(?:Proc-Type|DEK-Info):[^\r\n]*"
    r"|[ \t]*[A-Za-z0-9+/=]{16,}[ \t]*(?=\r?\n|\Z)"
    r"|[ \t]*[A-Za-z0-9+/]+={1,2}[ \t]*(?=\r?\n|\Z)"
    r"|[ \t]*(?=\r?\n|\Z)"
    r"))*"
    r"(?:\r?\n[ \t]*[A-Za-z0-9+/=]+[ \t]*\Z)?"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*(?:bearer|basic)\s+)[^\s'\",;)}\]]+"
)
_BEARER_BASIC_RE = re.compile(
    r"(?i)\b((?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{10,}"
)
_BOT_TOKEN_RE = re.compile(r"(?<![0-9])[0-9]{6,15}:[A-Za-z0-9_-]{20,}")
_API_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9._-])"
    r"(?:sk-ant-|sk-proj-|sk-|xai-|gsk_|tvly-)[A-Za-z0-9._-]{12,}"
    r"(?![A-Za-z0-9._-])"
)
_GITHUB_AWS_KEY_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16})\b"
)

_SENSITIVE_PATH_RE = re.compile(
    r"(?:"
    r"/etc/codex-tg\.env\b"
    r"|(?:[A-Za-z]:)?(?:[/\\][^\s'\"`<>|(){}\[\],;/\\]+)*[/\\]?"
    r"(?:credentials\.json|inbox\.key|backup\.key|delivery-context\.json)\b"
    r"|(?:[A-Za-z]:)?(?:[/\\][^\s'\"`<>|(){}\[\],;/\\]+)*[/\\]?[^\s'\"`<>|(){}\[\],;/\\]+\.pem\b"
    r"|(?:/root|/home/[^/\s'\"`]+|~)/\.ssh(?:/[^\s'\"`<>|(){}\[\],;]*)?"
    r")"
)

_PROBABLE_SECRET_RE = re.compile(
    r"^(?:"
    r"(?:tvly-|sk-ant-|sk-proj-|sk-|xai-|gsk_)[A-Za-z0-9._-]{12,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[A-Z0-9]{16}"
    r"|\d{6,15}:[A-Za-z0-9_-]{20,}"
    r")$"
)

_GOAL_STATUS_LABELS: dict[str, str] = {
    GoalStatus.ACTIVE.value: "goal.state.active",
    GoalStatus.PAUSED.value: "goal.state.paused",
    GoalStatus.BLOCKED.value: "goal.state.blocked",
    GoalStatus.USAGE_LIMITED.value: "goal.state.usage_limited",
    GoalStatus.BUDGET_LIMITED.value: "goal.state.budget_limited",
    GoalStatus.COMPLETED.value: "goal.state.completed",
    GoalStatus.CLEARED.value: "goal.state.cleared",
    GoalStatus.FAILED.value: "goal.state.failed",
}


def _collect_env_secrets() -> list[str]:
    found: list[str] = []
    for key, value in os.environ.items():
        upper = key.upper()
        if not any(marker in upper for marker in _ENV_SECRET_MARKERS):
            continue
        if upper.endswith(_ENV_NON_SECRET_SUFFIXES):
            continue
        cleaned = value.strip()
        if len(cleaned) < 8:
            continue
        if cleaned.startswith(("/", "\\")) or cleaned.endswith((".pub", ".json", ".toml", ".db")):
            continue
        found.append(cleaned)
    return found


class Sanitizer:
    """Full-pipeline text redactor for tokens, API keys, private keys, paths, and prompts."""

    def __init__(
        self,
        *,
        secrets_provider: Callable[[], Iterable[str]] | None = None,
        static_secrets: Iterable[str] = (),
        instructions_provider: Callable[[], Iterable[str]] | None = None,
        include_env_secrets: bool = True,
    ) -> None:
        self._secrets_provider = secrets_provider
        self._static_secrets: list[str] = [s for s in static_secrets if isinstance(s, str) and s]
        self._instructions_provider = instructions_provider
        self._include_env_secrets = include_env_secrets

    def add_secret(self, secret: str | None) -> None:
        if secret and secret not in self._static_secrets:
            self._static_secrets.append(secret)

    def add_secrets(self, secrets: Iterable[str]) -> None:
        for item in secrets:
            self.add_secret(item)

    def set_instructions_provider(
        self, provider: Callable[[], Iterable[str]] | None
    ) -> None:
        self._instructions_provider = provider

    def _gather_instructions(self) -> list[str]:
        if self._instructions_provider is None:
            return []
        collected: set[str] = set()
        try:
            items = self._instructions_provider()
        except Exception:
            return []
        for item in items:
            if isinstance(item, str) and item.strip():
                collected.add(item)
        return sorted(collected, key=len, reverse=True)

    def _gather_secrets(self) -> list[str]:
        collected: set[str] = set()
        for value in self._static_secrets:
            if len(value) >= 6:
                collected.add(value)
        if self._secrets_provider is not None:
            try:
                provided = self._secrets_provider()
            except Exception:
                provided = ()
            for value in provided:
                if isinstance(value, str) and len(value) >= 6:
                    collected.add(value)
        if self._include_env_secrets:
            for value in _collect_env_secrets():
                collected.add(value)
        return sorted(collected, key=len, reverse=True)

    def preview(self, text: str, max_len: int) -> str:
        """Redact complete values before a preview can split a secret at its length limit."""
        return truncate_line(self.sanitize(text), max_len)

    def sanitize(self, text: str) -> str:
        """Redact pre-instructions, explicit secrets, key patterns, and sensitive paths."""
        if not text:
            return ""
        result = str(text)

        for prompt in self._gather_instructions():
            for representation in (
                prompt,
                json.dumps(prompt, ensure_ascii=False)[1:-1],
                json.dumps(prompt)[1:-1],
            ):
                if representation and representation in result:
                    result = result.replace(representation, "[INSTRUCTIONS_REDACTED]")

        for secret in self._gather_secrets():
            if secret in result:
                result = result.replace(secret, "[REDACTED]")

        result = _PEM_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", result)
        result = _PEM_UNCLOSED_RE.sub("[REDACTED_PRIVATE_KEY]", result)
        result = _PEM_HEADER_RE.sub("[REDACTED_PRIVATE_KEY]", result)
        result = _PEM_END_RE.sub("[REDACTED_PRIVATE_KEY]", result)
        result = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", result)
        result = _BEARER_BASIC_RE.sub(r"\1[REDACTED]", result)
        result = _BOT_TOKEN_RE.sub("[REDACTED_BOT_TOKEN]", result)
        result = _API_KEY_RE.sub("[REDACTED_API_KEY]", result)
        result = _GITHUB_AWS_KEY_RE.sub("[REDACTED_API_KEY]", result)
        result = _SENSITIVE_PATH_RE.sub("[REDACTED_PATH]", result)
        return result


def humanize_error(
    exc_or_text: BaseException | str,
    sanitizer: Sanitizer | None = None,
) -> str:
    """Translate technical/relay errors into actionable explanations with strict redaction."""
    active_sanitizer = sanitizer if sanitizer is not None else Sanitizer()
    raw = str(exc_or_text) if isinstance(exc_or_text, str) else (str(exc_or_text) or type(exc_or_text).__name__)
    cleaned = localize_internal(active_sanitizer.sanitize(raw).strip())
    exc_type_name = "" if isinstance(exc_or_text, str) else type(exc_or_text).__name__.lower()
    lowered = f"{exc_type_name} {cleaned.lower()}".strip() if exc_type_name else cleaned.lower()

    if "illegal short-input distillation" in lowered or "heartbeat probing" in lowered:
        msg = t("error.short_request")
    elif any(
        marker in lowered
        for marker in (
            "401",
            "403",
            "unauthorized",
            "authentication",
            "invalid api key",
            "incorrect api key",
            "invalid x-api-key",
            "forbidden",
        )
    ):
        msg = t("error.auth")
    elif any(
        marker in lowered
        for marker in (
            "429",
            "rate limit",
            "rate_limit",
            "too many requests",
            "insufficient_quota",
            "quota exceeded",
        )
    ):
        msg = t("error.rate")
    elif any(marker in lowered for marker in ("timed out", "timeout", "readtimeout", "connecttimeout", "超时")):
        msg = t("error.timeout")
    elif "no rollout found for thread id" in lowered:
        msg = t("error.session")
    elif any(
        marker in lowered
        for marker in (
            "目录不存在",
            "notadirectoryerror",
            "no such file or directory",
            "cannot find the path",
            "filenotfounderror",
        )
    ):
        msg = t("error.path")
    elif any(
        marker in lowered
        for marker in (
            "model not found",
            "model_not_found",
            "unsupported model",
            "invalid model",
            "model_not_supported",
        )
    ):
        msg = t("error.model")
    elif any(
        marker in lowered
        for marker in (
            "connection refused",
            "connecterror",
            "name or service not known",
            "nodename nor servname",
            "network is unreachable",
            "connection reset",
        )
    ):
        msg = t("error.connection")
    elif any(
        marker in lowered
        for marker in (
            "exit code",
            "returncode",
            "exited with",
            "terminated",
            "brokenpipe",
            "claude code failed",
            "app-server",
            "process exited",
        )
    ):
        detail_tail = truncate_line(cleaned, 180)
        msg = t("error.process", detail=detail_tail)
    else:
        msg = truncate_line(cleaned, 500) if cleaned else t("error.generic")

    return active_sanitizer.sanitize(msg)


def mask_secret(secret: str | None) -> str:
    """Return a masked representation that never leaks the full secret."""
    if not secret:
        return t("common.unconfigured")
    cleaned = str(secret)
    if len(cleaned) <= 4:
        return "****"
    stars = "*" * max(4, min(12, len(cleaned) - 4))
    return f"{stars}{cleaned[-4:]}"


def is_probable_secret(text: str) -> bool:
    """Detect whether a single input message looks like a raw API key, token, or private key."""
    stripped = text.strip()
    if not stripped:
        return False
    return any(pattern.search(stripped) for pattern in (
        _PEM_HEADER_RE, _BOT_TOKEN_RE, _PROBABLE_SECRET_RE, _API_KEY_RE, _AUTH_HEADER_RE, _GITHUB_AWS_KEY_RE,
    ))


def format_token_usage(usage: TokenUsage | None) -> str:
    """Format normalized Codex/Claude TokenUsage including context ratio, cache breakdown, and cost."""
    if usage is None:
        return t("usage.empty")

    total = usage.effective_total_tokens
    ratio = usage.context_utilization_ratio
    if usage.context_window is not None and usage.context_window > 0 and ratio is not None:
        headline = f"{total:,} / {usage.context_window:,} ({ratio * 100.0:.1f}%)"
    else:
        headline = f"{total:,} tokens"

    details: list[str] = [
        t("usage.input", tokens=usage.input_tokens),
        t("usage.output", tokens=usage.output_tokens),
    ]
    if usage.cached_input_tokens > 0:
        details.append(t("usage.cache_read", tokens=usage.cached_input_tokens))
    if usage.cache_creation_input_tokens > 0:
        details.append(t("usage.cache_write", tokens=usage.cache_creation_input_tokens))
    if usage.reasoning_output_tokens > 0:
        details.append(t("usage.reasoning", tokens=usage.reasoning_output_tokens))
    if usage.total_cost_usd is not None:
        details.append(t("usage.cost", cost=usage.total_cost_usd))

    return t("usage.summary", headline=headline, details=" · ".join(details))


def format_goal_summary(
    goal: GoalRecord | GoalStateEvent | Mapping[str, Any],
    *,
    sanitizer: Sanitizer | None = None,
) -> str:
    """Render a concise multi-line summary for a /goal record or event."""
    turns_completed: int | None
    tokens_used: int | None
    time_used: int | None
    if isinstance(goal, GoalRecord):
        status_val = goal.status
        objective = goal.objective
        turns_completed = goal.turns_completed
        max_turns = goal.max_turns
        tokens_used = goal.tokens_used
        token_budget = goal.token_budget
        time_used = goal.time_used_seconds
        detail = goal.detail
    elif isinstance(goal, GoalStateEvent):
        status_val = goal.status.value
        objective = goal.objective or ""
        turns_completed = goal.turns_completed
        max_turns = goal.max_turns
        tokens_used = goal.tokens_used
        token_budget = goal.token_budget
        time_used = goal.time_used_seconds
        detail = goal.detail
    else:
        raw_status = goal.get("status", "active")
        status_val = raw_status.value if isinstance(raw_status, GoalStatus) else str(raw_status)
        objective = str(goal.get("objective") or "")
        turns_completed = (
            int(goal["turns_completed"]) if goal.get("turns_completed") is not None else None
        )
        max_turns = int(goal["max_turns"]) if goal.get("max_turns") is not None else None
        tokens_used = int(goal["tokens_used"]) if goal.get("tokens_used") is not None else None
        token_budget = int(goal["token_budget"]) if goal.get("token_budget") is not None else None
        time_used = (
            int(goal["time_used_seconds"]) if goal.get("time_used_seconds") is not None else None
        )
        detail = str(goal["detail"]) if goal.get("detail") else None

    if sanitizer is not None:
        objective = sanitizer.sanitize(objective)
        detail = sanitizer.sanitize(detail) if detail else None
    label = t(_GOAL_STATUS_LABELS[status_val]) if status_val in _GOAL_STATUS_LABELS else status_val
    parts: list[str] = [t("goal.state", state=label)]
    if objective:
        parts.append(t("goal.objective", objective=truncate_line(objective, 160)))

    metrics: list[str] = []
    if turns_completed is not None:
        if max_turns is not None:
            metrics.append(t("goal.turn_limit", done=turns_completed, limit=max_turns))
        else:
            metrics.append(t("goal.turns", done=turns_completed))
    if tokens_used is not None:
        if token_budget is not None:
            metrics.append(f"Token {tokens_used:,}/{token_budget:,}")
        else:
            metrics.append(f"Token {tokens_used:,}")
    if time_used is not None and time_used > 0:
        metrics.append(t("goal.elapsed", elapsed=format_duration(time_used)))
    if metrics:
        parts.append(t("goal.progress") + " · ".join(metrics))
    if detail:
        parts.append(t("goal.detail", detail=truncate_line(localize_internal(detail), 180)))

    rendered = "\n".join(parts)
    return sanitizer.sanitize(rendered) if sanitizer is not None else rendered


def format_short_id(value: str | None, length: int = 8) -> str:
    """Shorten a UUID or thread/session id for compact display."""
    if not value:
        return t("common.none")
    cleaned = value.strip()
    if not cleaned:
        return t("common.none")
    limit = max(4, int(length))
    return cleaned[:limit] if len(cleaned) > limit else cleaned


def format_duration(seconds: float | int | None) -> str:
    """Format elapsed duration in seconds into a readable short string."""
    if seconds is None:
        return "0s"
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m"
    if minutes > 0:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def format_timestamp_utc(ts: float | int | None) -> str:
    """Display a POSIX timestamp in the workspace zone. Default to UTC outside a scope."""
    if not ts:
        return t("common.never")
    try:
        return f"{local_datetime(float(ts)):%Y-%m-%d %H:%M} {current_timezone()}"
    except (ValueError, OSError, OverflowError):
        return t("common.unknown")


def truncate_line(text: str, max_len: int = 120) -> str:
    """Collapse whitespace to a single line and truncate with ellipsis if needed."""
    cleaned = " ".join(str(text).split())
    limit = max(4, int(max_len))
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


__all__ = [
    "Sanitizer",
    "format_duration",
    "format_goal_summary",
    "format_short_id",
    "format_timestamp_utc",
    "format_token_usage",
    "humanize_error",
    "is_probable_secret",
    "mask_secret",
    "truncate_line",
]
