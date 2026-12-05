"""Strict full-pipeline sanitization, error humanization, and Telegram UI formatters."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from ..engine.protocol import GoalStateEvent, GoalStatus, TokenUsage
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
_BOT_TOKEN_RE = re.compile(r"\b\d{6,15}:[A-Za-z0-9_-]{20,}\b")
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
    GoalStatus.ACTIVE.value: "🎯 进行中",
    GoalStatus.PAUSED.value: "⏸️ 已暂停",
    GoalStatus.BLOCKED.value: "⛔ 已阻塞",
    GoalStatus.USAGE_LIMITED.value: "⚠️ 达到用量上限",
    GoalStatus.BUDGET_LIMITED.value: "⚠️ 达到预算上限",
    GoalStatus.COMPLETED.value: "✅ 已完成",
    GoalStatus.CLEARED.value: "🧹 已清除",
    GoalStatus.FAILED.value: "❌ 失败",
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
    """Translate technical/relay errors into concise Chinese explanations with strict redaction."""
    active_sanitizer = sanitizer if sanitizer is not None else Sanitizer()
    raw = str(exc_or_text) if isinstance(exc_or_text, str) else (str(exc_or_text) or type(exc_or_text).__name__)
    cleaned = active_sanitizer.sanitize(raw).strip()
    exc_type_name = "" if isinstance(exc_or_text, str) else type(exc_or_text).__name__.lower()
    lowered = f"{exc_type_name} {cleaned.lower()}".strip() if exc_type_name else cleaned.lower()

    if "illegal short-input distillation" in lowered or "heartbeat probing" in lowered:
        msg = (
            "当前中转站拒绝了短输入或探测请求（Gateway 不会主动发送心跳探测）。"
            "请重试一次；如仍失败，请在 /settings 中更换中转站。"
        )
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
        msg = "中转站鉴权失败（HTTP 401/403），请检查 /settings 中的 API Key、Base URL 与认证方式。"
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
        msg = "中转站触发限流或额度不足（HTTP 429），请稍后重试或切换模型/中转站。"
    elif any(
        marker in lowered
        for marker in ("timed out", "timeout", "readtimeout", "connecttimeout", "超时")
    ):
        msg = "请求超时，请检查 VPS 网络或中转站连通性后重试。"
    elif "no rollout found for thread id" in lowered:
        msg = "历史会话记录已缺失，无法继续恢复该会话；请使用 /new 创建新会话。"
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
        msg = "工作目录或目标路径不存在，请使用 /cd 查看当前目录并切换到有效目录。"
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
        msg = "当前所选模型不被该中转站支持，请在 /settings 中重新选择模型。"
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
        msg = "无法连接到目标服务或中转站，请检查地址与网络连接。"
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
        msg = f"Agent 子进程异常退出，请重试或运行 /diagnose 检查环境（{detail_tail}）。"
    else:
        msg = truncate_line(cleaned, 500) if cleaned else "执行失败，请稍后重试或查看 /tasks。"

    return active_sanitizer.sanitize(msg)


def mask_secret(secret: str | None) -> str:
    """Return a masked representation that never leaks the full secret."""
    if not secret:
        return "未配置"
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
    if _PEM_HEADER_RE.search(stripped):
        return True
    return bool(_PROBABLE_SECRET_RE.fullmatch(stripped))


def format_token_usage(usage: TokenUsage | None) -> str:
    """Format normalized Codex/Claude TokenUsage including context ratio, cache breakdown, and cost."""
    if usage is None:
        return "暂无上下文用量统计"

    total = usage.effective_total_tokens
    ratio = usage.context_utilization_ratio
    if usage.context_window is not None and usage.context_window > 0 and ratio is not None:
        headline = f"{total:,} / {usage.context_window:,} ({ratio * 100.0:.1f}%)"
    else:
        headline = f"{total:,} tokens"

    details: list[str] = [
        f"输入 {usage.input_tokens:,}",
        f"输出 {usage.output_tokens:,}",
    ]
    if usage.cached_input_tokens > 0:
        details.append(f"缓存读取 {usage.cached_input_tokens:,}")
    if usage.cache_creation_input_tokens > 0:
        details.append(f"缓存写入 {usage.cache_creation_input_tokens:,}")
    if usage.reasoning_output_tokens > 0:
        details.append(f"推理 {usage.reasoning_output_tokens:,}")
    if usage.total_cost_usd is not None:
        details.append(f"费用 ${usage.total_cost_usd:.4f}")

    return f"{headline}（{' · '.join(details)}）"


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

    label = _GOAL_STATUS_LABELS.get(status_val, status_val)
    parts: list[str] = [f"目标状态：{label}"]
    if objective:
        parts.append(f"目标：{truncate_line(objective, 160)}")

    metrics: list[str] = []
    if turns_completed is not None:
        if max_turns is not None:
            metrics.append(f"轮次 {turns_completed}/{max_turns}")
        else:
            metrics.append(f"轮次 {turns_completed}")
    if tokens_used is not None:
        if token_budget is not None:
            metrics.append(f"Token {tokens_used:,}/{token_budget:,}")
        else:
            metrics.append(f"Token {tokens_used:,}")
    if time_used is not None and time_used > 0:
        metrics.append(f"耗时 {format_duration(time_used)}")
    if metrics:
        parts.append("进度：" + " · ".join(metrics))
    if detail:
        parts.append(f"说明：{truncate_line(detail, 180)}")

    rendered = "\n".join(parts)
    return sanitizer.sanitize(rendered) if sanitizer is not None else rendered


def format_short_id(value: str | None, length: int = 8) -> str:
    """Shorten a UUID or thread/session id for compact display."""
    if not value:
        return "无"
    cleaned = value.strip()
    if not cleaned:
        return "无"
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
    """Format a POSIX timestamp in UTC (Python 3.10+ compatible)."""
    if not ts:
        return "从未"
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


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
