"""Operational helpers for CodexEngine: SDK config, turns, goals, steer, and compact."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10 compatibility (Ubuntu 22.04)
    import tomli as tomllib

from openai_codex import ApprovalMode, CodexConfig, CodexError, Sandbox
from openai_codex._goal import _GoalStreamClosed
from openai_codex.generated.v2_all import (
    ContextCompactedNotification,
    ContextCompactionThreadItem,
    ItemCompletedNotification,
    SortDirection,
    ThreadGoalClearedNotification,
    ThreadGoalSetResponse,
    ThreadGoalStatus,
    ThreadGoalUpdatedNotification,
    ThreadSortKey,
    ThreadSourceKind,
    ThreadTokenUsageUpdatedNotification,
    TurnCompletedNotification,
    TurnStartedNotification,
)
from openai_codex.generated.v2_all import (
    TurnStatus as SdkTurnStatus,
)

from ..config_defaults import (
    CODEX_BASELINE_VERSION,
    DEFAULT_CODEX_EFFORT,
    DEFAULT_CODEX_ENV_KEY,
    DEFAULT_CODEX_MODEL,
    DEFAULT_CODEX_PROVIDER_ID,
    DEFAULT_CODEX_PROVIDER_NAME,
)
from ..credentials import clean_environment, validate_key, validate_url
from ..pre_instructions import PromptStore
from ..storage.goals import GoalStore
from ..storage.sanitize import redact_secret_patterns, sanitize_engine_goal_metadata
from .codex_events import (
    TERMINAL_GOAL_STATUSES,
    MappedNotification,
    breakdown_to_token_usage,
    build_turn_inputs,
    classify_steer_error,
    extract_optional_int,
    inputs_to_wire,
    map_codex_notification,
    map_goal_status,
    map_turn_status,
    parse_reasoning_effort,
    unwrap_thread_item,
)
from .protocol import (
    CompactOutcome,
    CompactResult,
    EngineHealth,
    ErrorEvent,
    ErrorSeverity,
    EventCallback,
    GoalSpec,
    GoalStateEvent,
    GoalStatus,
    SessionHandle,
    SteerOutcome,
    SteerRequest,
    SteerResult,
    TokenUsage,
    TurnCompletedEvent,
    TurnRequest,
    TurnResult,
    TurnStatus,
    dispatch_event,
)

logger = logging.getLogger(__name__)


def _scrub_runtime_text(
    text: str,
    *direct_secrets: str | None,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Redact known runtime API keys and credential patterns from engine errors/logs."""
    found: list[str] = []
    for item in direct_secrets:
        if isinstance(item, str) and len(item) >= 6 and item not in found:
            found.append(item)
    if metadata:
        endpoint = metadata.get("endpoint")
        if isinstance(endpoint, Mapping):
            for key in ("api_key", "auth_token", "token"):
                val = endpoint.get(key)
                if isinstance(val, str) and len(val) >= 6 and val not in found:
                    found.append(val)
    cleaned = text
    for secret in sorted(found, key=len, reverse=True):
        if secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return redact_secret_patterns(cleaned)


@dataclass(slots=True)
class CodexEngineConfig:
    """Configuration for :class:`CodexEngine`."""

    default_model: str = DEFAULT_CODEX_MODEL
    default_effort: str = DEFAULT_CODEX_EFFORT
    plan_reasoning_effort: str | None = None
    endpoint_base_url: str | None = None
    endpoint_api_key: str | None = None
    provider_id: str = DEFAULT_CODEX_PROVIDER_ID
    provider_name: str = DEFAULT_CODEX_PROVIDER_NAME
    provider_env_key: str = DEFAULT_CODEX_ENV_KEY
    codex_home: Path | None = None
    default_cwd: str = "/"
    delivery_mcp: Mapping[str, Any] | None = None
    prompt_store: PromptStore | None = None
    prompt_enabled: bool = False
    auto_compact_token_limit: int | None = None
    compact_timeout_seconds: float = 120.0
    codex_bin: str | None = None
    extra_config_overrides: tuple[str, ...] = ()


@dataclass(slots=True)
class SessionState:
    """Per-session cached thread handle, latest usage, and active goal pointer."""

    handle: SessionHandle
    thread: Any | None = None
    last_usage: TokenUsage | None = None
    cumulative_usage: TokenUsage | None = None
    goal_id: str | None = None


@dataclass(slots=True)
class ActiveRun:
    """In-flight turn or goal execution bound strictly to one workspace and session."""

    workspace_key: str
    session_id: str
    kind: Literal["turn", "goal"]
    turn_id: str
    handle: Any | None = None
    goal_state: Any | None = None
    goal_id: str | None = None
    current_turn_id: str | None = None
    interrupt_requested: bool = False


class CodexRuntimeState:
    """Composed per-engine state shared between CodexEngine and operational helpers."""

    def __init__(
        self,
        config: CodexEngineConfig,
        *,
        goal_store: GoalStore | None = None,
    ) -> None:
        self.config: CodexEngineConfig = config
        self.goal_store: GoalStore | None = goal_store
        self.runs_lock = asyncio.Lock()
        self.sessions: dict[str, SessionState] = {}
        self.active_runs: dict[str, ActiveRun] = {}
        self.active_goals: dict[str, ActiveRun] = {}
        self.active_sessions: dict[str, ActiveRun] = {}
        self.compact_waiters: dict[str, list[asyncio.Future[CompactResult]]] = {}
        self.inflight_compacts: dict[str, asyncio.Future[CompactResult]] = {}

    def get_session_usage(self, session_id: str) -> TokenUsage | None:
        entry = self.sessions.get(session_id)
        return entry.last_usage if entry is not None else None

    def get_cumulative_usage(self, session_id: str) -> TokenUsage | None:
        entry = self.sessions.get(session_id)
        return entry.cumulative_usage if entry is not None else None

    def record_session_usage(
        self,
        session_id: str,
        *,
        last_usage: TokenUsage | None,
        cumulative_usage: TokenUsage | None,
    ) -> None:
        entry = self.sessions.get(session_id)
        if entry is None:
            entry = SessionState(
                handle=SessionHandle(
                    engine_id="codex",
                    session_id=session_id,
                    cwd=self.config.default_cwd,
                    workspace_key="",
                    model=self.config.default_model,
                    effort=self.config.default_effort,
                )
            )
            self.sessions[session_id] = entry
        if last_usage is not None:
            entry.last_usage = last_usage
        if cumulative_usage is not None:
            entry.cumulative_usage = cumulative_usage

    def wake_compact_waiters(self, session_id: str, result: CompactResult) -> None:
        waiters = self.compact_waiters.pop(session_id, None)
        if not waiters:
            return
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(result)

    def fail_compact_waiters_for_session(self, session_id: str, reason: str) -> None:
        waiters = self.compact_waiters.pop(session_id, None)
        if not waiters:
            return
        failed = CompactResult(
            outcome=CompactOutcome.FAILED,
            detail=reason,
            session_id=session_id,
            usage=self.get_session_usage(session_id),
            auto_compact_enabled=True,
        )
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(failed)

    def fail_all_compact_waiters(self, reason: str) -> None:
        for session_id in list(self.compact_waiters):
            self.fail_compact_waiters_for_session(session_id, reason)
        for session_id, inflight in list(self.inflight_compacts.items()):
            if not inflight.done():
                inflight.set_result(
                    CompactResult(
                        outcome=CompactOutcome.FAILED,
                        detail=reason,
                        session_id=session_id,
                        usage=self.get_session_usage(session_id),
                        auto_compact_enabled=True,
                    )
                )
        self.inflight_compacts.clear()

    async def resolve_goal_id(
        self, session_id: str, explicit_goal_id: str | None = None
    ) -> str | None:
        if explicit_goal_id:
            return explicit_goal_id
        active_goal = self.active_goals.get(session_id)
        if active_goal is not None and active_goal.goal_id:
            return active_goal.goal_id
        entry = self.sessions.get(session_id)
        if entry is not None and entry.goal_id:
            return entry.goal_id
        if self.goal_store is not None:
            record = await self.goal_store.aget_active_goal_for_session(
                session_id, include_paused=True
            )
            if record is not None:
                return record.goal_id
        return None

    async def sync_goal_update(
        self,
        *,
        session_id: str,
        goal_id: str | None,
        status: GoalStatus,
        tokens_used: int | None = None,
        token_budget: int | None = None,
        time_used_seconds: int | None = None,
        turns_completed: int | None = None,
        last_turn_id: str | None = None,
        detail: str | None = None,
    ) -> str | None:
        resolved_goal_id = await self.resolve_goal_id(session_id, goal_id)
        if self.goal_store is not None and resolved_goal_id is not None:
            await self.goal_store.aupdate_progress(
                resolved_goal_id,
                status=status,
                tokens_used=tokens_used,
                token_budget=token_budget,
                turns_completed=turns_completed,
                time_used_seconds=time_used_seconds,
                last_turn_id=last_turn_id,
                detail=detail,
            )
        return resolved_goal_id

    async def sync_goal_clear(
        self,
        *,
        session_id: str,
        goal_id: str | None = None,
        detail: str | None = None,
    ) -> str | None:
        resolved_goal_id = await self.resolve_goal_id(session_id, goal_id)
        if self.goal_store is not None:
            await self.goal_store.aclear_goal(session_id, detail=detail)
        entry = self.sessions.get(session_id)
        if entry is not None:
            entry.goal_id = None
        return resolved_goal_id


def _extract_provider_ws_from_override(override: str, provider_id: str) -> bool | None:
    """Parse one Codex ``-c`` override for ``model_providers.<provider_id>.supports_websockets``."""
    stripped = override.strip()
    if not stripped:
        return None
    try:
        parsed: object = tomllib.loads(stripped)
    except (tomllib.TOMLDecodeError, UnicodeError):
        key_part, sep, val_part = stripped.partition("=")
        if not sep:
            return None
        normalized_key = "".join(key_part.split()).replace('"', "").replace("'", "")
        if normalized_key != f"model_providers.{provider_id}.supports_websockets":
            return None
        lowered_val = val_part.strip().lower()
        if lowered_val == "true":
            return True
        if lowered_val == "false":
            return False
        return None

    if not isinstance(parsed, dict):
        return None
    providers = parsed.get("model_providers")
    if not isinstance(providers, dict):
        return None
    provider_cfg = providers.get(provider_id)
    if not isinstance(provider_cfg, dict):
        return None
    ws_val = provider_cfg.get("supports_websockets")
    return ws_val if isinstance(ws_val, bool) else None


def _resolve_websockets_enabled(config: CodexEngineConfig) -> bool:
    """Resolve effective ``supports_websockets`` for ``config.provider_id`` (True only when explicit)."""
    provider_id = config.provider_id.strip() or DEFAULT_CODEX_PROVIDER_ID

    override_setting: bool | None = None
    for extra in config.extra_config_overrides:
        candidate = _extract_provider_ws_from_override(extra, provider_id)
        if candidate is not None:
            override_setting = candidate
    if override_setting is not None:
        return override_setting

    if config.codex_home is None:
        return False
    config_path = config.codex_home / "config.toml"
    if not config_path.is_file():
        return False
    try:
        parsed: object = tomllib.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeError):
        return False
    if not isinstance(parsed, dict):
        return False
    providers = parsed.get("model_providers")
    if not isinstance(providers, dict):
        return False
    provider_cfg = providers.get(provider_id)
    if provider_cfg is None and not config.endpoint_base_url:
        doc_provider = parsed.get("model_provider")
        if isinstance(doc_provider, str) and doc_provider.strip():
            provider_cfg = providers.get(doc_provider.strip())
    if not isinstance(provider_cfg, dict):
        return False
    return provider_cfg.get("supports_websockets") is True


def build_sdk_config(config: CodexEngineConfig) -> CodexConfig:
    """Build a clean :class:`CodexConfig` respecting config.toml transport settings and injecting MCP."""
    env = clean_environment()
    if config.codex_home is not None:
        env["CODEX_HOME"] = str(config.codex_home)
    if config.endpoint_api_key:
        env[config.provider_env_key] = config.endpoint_api_key
    if config.endpoint_base_url:
        env["CODEX_TG_BASE_URL"] = config.endpoint_base_url

    overrides: list[str] = []
    provider_id = config.provider_id.strip() or DEFAULT_CODEX_PROVIDER_ID
    if config.endpoint_base_url:
        provider_settings: dict[str, object] = {
            "name": config.provider_name,
            "base_url": config.endpoint_base_url,
            "env_key": config.provider_env_key,
            "wire_api": "responses",
            "requires_openai_auth": False,
        }
        for key, value in provider_settings.items():
            overrides.append(
                f"model_providers.{provider_id}.{key}={json.dumps(value)}"
            )

    if config.delivery_mcp is not None and config.delivery_mcp.get("command"):
        delivery = config.delivery_mcp
        command = str(delivery["command"])
        raw_args = delivery.get("args", ())
        args_list = (
            [str(arg) for arg in raw_args]
            if isinstance(raw_args, Sequence) and not isinstance(raw_args, str | bytes)
            else []
        )
        required = bool(delivery.get("required", False))
        timeout_sec = int(delivery.get("tool_timeout_sec", 120))
        overrides.extend(
            [
                f"mcp_servers.telegram.command={json.dumps(command)}",
                f"mcp_servers.telegram.args={json.dumps(args_list)}",
                f"mcp_servers.telegram.required={json.dumps(required)}",
                f"mcp_servers.telegram.tool_timeout_sec={timeout_sec}",
            ]
        )
        raw_env = delivery.get("env")
        if isinstance(raw_env, Mapping):
            for env_key, env_value in raw_env.items():
                overrides.append(
                    f"mcp_servers.telegram.env.{env_key}={json.dumps(str(env_value))}"
                )

    if config.auto_compact_token_limit is not None:
        overrides.append(
            f"model_auto_compact_token_limit={int(config.auto_compact_token_limit)}"
        )

    overrides.extend(config.extra_config_overrides)

    return CodexConfig(
        codex_bin=config.codex_bin,
        cwd=config.default_cwd,
        env=env,
        config_overrides=tuple(overrides),
    )


async def apply_mapped_notification(
    runtime: CodexRuntimeState,
    mapped: MappedNotification,
    *,
    goal_id: str | None = None,
    turns_completed: int | None = None,
) -> None:
    """Apply side effects (usage cache, compact waiters, GoalStore) for a mapped notification."""
    if mapped.usage_session_id is not None:
        runtime.record_session_usage(
            mapped.usage_session_id,
            last_usage=mapped.usage,
            cumulative_usage=mapped.cumulative_usage,
        )

    if mapped.compacted_session_id is not None:
        session_id = mapped.compacted_session_id
        runtime.wake_compact_waiters(
            session_id,
            CompactResult(
                outcome=CompactOutcome.COMPACTED,
                detail="Context compacted",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            ),
        )

    if mapped.goal_update is not None:
        info = mapped.goal_update
        resolved_id = await runtime.sync_goal_update(
            session_id=info.session_id,
            goal_id=goal_id,
            status=info.status,
            tokens_used=info.tokens_used,
            token_budget=info.token_budget,
            time_used_seconds=info.time_used_seconds,
            turns_completed=turns_completed,
            last_turn_id=info.turn_id,
        )
        if resolved_id is not None and goal_id is None:
            mapped.events = [
                GoalStateEvent(
                    session_id=evt.session_id,
                    status=evt.status,
                    turn_id=evt.turn_id,
                    objective=evt.objective,
                    goal_id=resolved_id,
                    tokens_used=evt.tokens_used,
                    token_budget=evt.token_budget,
                    time_used_seconds=evt.time_used_seconds,
                    turns_completed=evt.turns_completed,
                    max_turns=evt.max_turns,
                    detail=evt.detail,
                    timestamp=evt.timestamp,
                )
                if isinstance(evt, GoalStateEvent)
                else evt
                for evt in mapped.events
            ]

    if mapped.goal_cleared_session_id is not None:
        resolved_id = await runtime.sync_goal_clear(
            session_id=mapped.goal_cleared_session_id,
            goal_id=goal_id,
        )
        if resolved_id is not None and goal_id is None:
            mapped.events = [
                GoalStateEvent(
                    session_id=evt.session_id,
                    status=evt.status,
                    turn_id=evt.turn_id,
                    objective=evt.objective,
                    goal_id=resolved_id,
                    tokens_used=evt.tokens_used,
                    token_budget=evt.token_budget,
                    time_used_seconds=evt.time_used_seconds,
                    turns_completed=evt.turns_completed,
                    max_turns=evt.max_turns,
                    detail=evt.detail,
                    timestamp=evt.timestamp,
                )
                if isinstance(evt, GoalStateEvent)
                else evt
                for evt in mapped.events
            ]


async def execute_turn(
    runtime: CodexRuntimeState,
    *,
    session: SessionHandle,
    thread: Any,
    request: TurnRequest,
    on_event: EventCallback | None = None,
) -> TurnResult:
    """Execute one workspace-isolated Codex turn and stream unified AgentEvents."""
    started_at = time.time()
    resolved_model = request.model or session.model or runtime.config.default_model
    effort_str = request.effort or session.effort or runtime.config.default_effort
    sdk_effort = parse_reasoning_effort(effort_str)
    inputs = build_turn_inputs(request.prompt, request.attachments)

    handle = await thread.turn(
        inputs,
        approval_mode=ApprovalMode.deny_all,
        cwd=request.session.cwd,
        effort=sdk_effort,
        model=resolved_model,
        sandbox=Sandbox.full_access,
    )
    turn_id = str(handle.id)
    active_run = ActiveRun(
        workspace_key=request.workspace_key,
        session_id=session.session_id,
        kind="turn",
        turn_id=turn_id,
        handle=handle,
        current_turn_id=turn_id,
    )
    async with runtime.runs_lock:
        runtime.active_runs[request.workspace_key] = active_run
        runtime.active_sessions[session.session_id] = active_run

    final_text = ""
    delta_chunks: list[str] = []
    latest_usage: TokenUsage | None = None
    turn_status = TurnStatus.COMPLETED
    error_message: str | None = None

    try:
        async for notification in handle.stream():
            payload: object = notification.payload
            if isinstance(payload, TurnCompletedNotification):
                turn_status = map_turn_status(payload.turn.status)
                if payload.turn.status == SdkTurnStatus.failed:
                    raw_error = (
                        payload.turn.error.message
                        if payload.turn.error is not None
                        else "Codex turn failed"
                    )
                    error_message = _scrub_runtime_text(
                        raw_error,
                        runtime.config.endpoint_api_key,
                        metadata=request.metadata,
                    )
                    await dispatch_event(
                        on_event,
                        ErrorEvent(
                            session_id=session.session_id,
                            message=error_message,
                            turn_id=payload.turn.id,
                            severity=ErrorSeverity.ERROR,
                            recoverable=False,
                        ),
                    )
                continue

            mapped = map_codex_notification(
                notification,
                default_session_id=session.session_id,
                default_turn_id=turn_id,
                latest_usage=runtime.get_session_usage(session.session_id),
            )
            await apply_mapped_notification(runtime, mapped)
            if mapped.final_text is not None:
                final_text = mapped.final_text
            if mapped.assistant_delta:
                delta_chunks.append(mapped.assistant_delta)
            if mapped.usage is not None:
                latest_usage = mapped.usage
            for event in mapped.events:
                await dispatch_event(on_event, event)
    except Exception as exc:
        turn_status = TurnStatus.FAILED
        error_message = _scrub_runtime_text(
            str(exc) or type(exc).__name__,
            runtime.config.endpoint_api_key,
            metadata=request.metadata,
        )
        await dispatch_event(
            on_event,
            ErrorEvent(
                session_id=session.session_id,
                message=error_message,
                turn_id=turn_id,
                severity=ErrorSeverity.ERROR,
                recoverable=False,
            ),
        )
    finally:
        async with runtime.runs_lock:
            if runtime.active_runs.get(request.workspace_key) is active_run:
                runtime.active_runs.pop(request.workspace_key, None)
            if runtime.active_sessions.get(session.session_id) is active_run:
                runtime.active_sessions.pop(session.session_id, None)
            runtime.fail_compact_waiters_for_session(
                session.session_id,
                "活跃运行已结束，未收到上下文压缩确认通知",
            )

    result = TurnResult(
        engine_id="codex",
        session_id=session.session_id,
        turn_id=turn_id,
        status=turn_status,
        final_text=final_text or "".join(delta_chunks),
        usage=latest_usage or runtime.get_session_usage(session.session_id),
        error=error_message,
        started_at=started_at,
        completed_at=time.time(),
    )
    await dispatch_event(
        on_event,
        TurnCompletedEvent(
            session_id=session.session_id,
            result=result,
            turn_id=turn_id,
        ),
    )
    return result


async def _stop_goal_for_guardrail(
    raw_client: Any, session_id: str, goal_state: Any
) -> None:
    cancel_fn = getattr(raw_client, "cancel_goal_operation", None)
    if callable(cancel_fn):
        try:
            await cancel_fn(goal_state)
            return
        except Exception as exc:
            logger.warning(
                "cancel_goal_operation failed during guardrail stop for %s: %s",
                session_id,
                redact_secret_patterns(str(exc) or type(exc).__name__),
            )
    try:
        await raw_client.pause_goal(session_id)
    except Exception as exc:
        logger.warning(
            "pause_goal failed during guardrail stop for %s: %s",
            session_id,
            redact_secret_patterns(str(exc) or type(exc).__name__),
        )


def _cleanup_goal_state(raw_client: Any, goal_state: Any) -> None:
    finish_fn = getattr(goal_state, "finish", None)
    if callable(finish_fn):
        finish_fn()
    wake_fn = getattr(goal_state, "wake_notification_reader", None)
    if callable(wake_fn):
        wake_fn()
    unregister_fn = getattr(raw_client, "unregister_goal_operation", None)
    if callable(unregister_fn):
        unregister_fn(goal_state)


async def _emit_paused_goal(
    runtime: CodexRuntimeState,
    *,
    on_event: EventCallback | None,
    session_id: str,
    goal_id: str,
    objective: str,
    turn_id: str | None,
    tokens_used: int,
    token_budget: int | None,
    time_used_seconds: int,
    turns_completed: int,
    max_turns: int | None,
    detail: str,
) -> None:
    await runtime.sync_goal_update(
        session_id=session_id,
        goal_id=goal_id,
        status=GoalStatus.PAUSED,
        tokens_used=tokens_used,
        token_budget=token_budget,
        turns_completed=turns_completed,
        time_used_seconds=time_used_seconds,
        last_turn_id=turn_id,
        detail=detail,
    )
    await dispatch_event(
        on_event,
        GoalStateEvent(
            session_id=session_id,
            status=GoalStatus.PAUSED,
            turn_id=turn_id,
            objective=objective,
            goal_id=goal_id,
            tokens_used=tokens_used,
            token_budget=token_budget,
            time_used_seconds=time_used_seconds,
            turns_completed=turns_completed,
            max_turns=max_turns,
            detail=detail,
        ),
    )


async def execute_goal(
    runtime: CodexRuntimeState,
    *,
    raw_client: Any,
    request: TurnRequest,
    on_event: EventCallback | None = None,
) -> TurnResult:
    """Execute a native Codex ``ThreadGoal`` with full notification streaming and SQLite sync."""
    started_at = time.time()
    monotonic_start = time.monotonic()
    session = request.session
    session_id = session.session_id
    workspace_key = request.workspace_key
    goal_spec = request.goal or GoalSpec(objective=request.prompt)
    goal_id = goal_spec.goal_id or f"goal-{uuid.uuid4().hex[:12]}"

    chat_id = extract_optional_int(request.metadata, "chat_id") or 0
    topic_id = extract_optional_int(request.metadata, "topic_id")

    entry = runtime.sessions.get(session_id)
    if entry is None:
        entry = SessionState(handle=session)
        runtime.sessions[session_id] = entry
    entry.goal_id = goal_id

    if runtime.goal_store is not None:
        safe_metadata = sanitize_engine_goal_metadata(request.metadata)
        await runtime.goal_store.aupsert_goal(
            goal_id=goal_id,
            workspace_key=workspace_key,
            chat_id=chat_id,
            engine="codex",
            session_id=session_id,
            objective=goal_spec.objective,
            status=GoalStatus.ACTIVE,
            topic_id=topic_id,
            token_budget=goal_spec.token_budget,
            max_turns=goal_spec.max_turns,
            max_budget_usd=goal_spec.max_budget_usd,
            max_runtime_seconds=goal_spec.max_runtime_seconds,
            metadata=safe_metadata,
        )

    goal_state: Any | None = None
    try:
        goal_state, logical_turn_id = await raw_client.start_goal_operation(
            session_id, goal_spec.objective
        )
        if goal_spec.token_budget is not None:
            request_fn = getattr(raw_client, "request", None)
            if callable(request_fn):
                await request_fn(
                    "thread/goal/set",
                    {
                        "threadId": session_id,
                        "objective": goal_spec.objective,
                        "status": ThreadGoalStatus.active.value,
                        "tokenBudget": int(goal_spec.token_budget),
                    },
                    response_model=ThreadGoalSetResponse,
                )
    except BaseException as exc:
        if goal_state is not None:
            try:
                await _stop_goal_for_guardrail(raw_client, session_id, goal_state)
            finally:
                _cleanup_goal_state(raw_client, goal_state)
        if isinstance(exc, asyncio.CancelledError) or not isinstance(exc, Exception):
            raise
        error_detail = _scrub_runtime_text(
            str(exc) or type(exc).__name__,
            runtime.config.endpoint_api_key,
            metadata=request.metadata,
        )
        if runtime.goal_store is not None:
            await runtime.goal_store.aupdate_progress(
                goal_id, status=GoalStatus.FAILED, detail=error_detail
            )
        await dispatch_event(
            on_event,
            ErrorEvent(
                session_id=session_id,
                message=error_detail,
                severity=ErrorSeverity.ERROR,
                recoverable=False,
            ),
        )
        failed = TurnResult(
            engine_id="codex",
            session_id=session_id,
            turn_id="",
            status=TurnStatus.FAILED,
            final_text="",
            usage=runtime.get_session_usage(session_id),
            goal_status=GoalStatus.FAILED,
            error=error_detail,
            started_at=started_at,
            completed_at=time.time(),
            metadata={"goal_id": goal_id},
        )
        await dispatch_event(
            on_event,
            TurnCompletedEvent(session_id=session_id, result=failed, turn_id=None),
        )
        return failed

    initial_turn_id = getattr(goal_state, "current_turn_id", None) or logical_turn_id
    active_run = ActiveRun(
        workspace_key=workspace_key,
        session_id=session_id,
        kind="goal",
        turn_id=logical_turn_id,
        goal_state=goal_state,
        goal_id=goal_id,
        current_turn_id=initial_turn_id,
    )
    async with runtime.runs_lock:
        runtime.active_runs[workspace_key] = active_run
        runtime.active_goals[session_id] = active_run
        runtime.active_sessions[session_id] = active_run

    goal_status = GoalStatus.ACTIVE
    final_turn_status = TurnStatus.COMPLETED
    final_text = ""
    delta_chunks: list[str] = []
    latest_usage: TokenUsage | None = None
    last_error: str | None = None
    guardrail_detail: str | None = None
    turns_completed = 0
    tokens_used = 0
    token_budget = goal_spec.token_budget
    time_used_seconds = 0
    current_physical_turn_id: str | None = initial_turn_id
    last_completed_turn_id: str | None = None
    has_completed_turn = False
    saw_goal_started = False

    try:
        while True:
            if goal_spec.max_runtime_seconds is not None:
                remaining = goal_spec.max_runtime_seconds - (
                    time.monotonic() - monotonic_start
                )
                try:
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    notification = await asyncio.wait_for(
                        raw_client.next_goal_notification(goal_state),
                        timeout=remaining,
                    )
                except (asyncio.TimeoutError, TimeoutError):
                    guardrail_detail = (
                        f"Goal reached max_runtime_seconds ({goal_spec.max_runtime_seconds}s); paused"
                    )
                    await _stop_goal_for_guardrail(raw_client, session_id, goal_state)
                    goal_status = GoalStatus.PAUSED
                    final_turn_status = TurnStatus.INTERRUPTED
                    elapsed_now = max(
                        time_used_seconds, int(time.monotonic() - monotonic_start)
                    )
                    time_used_seconds = elapsed_now
                    await _emit_paused_goal(
                        runtime,
                        on_event=on_event,
                        session_id=session_id,
                        goal_id=goal_id,
                        objective=goal_spec.objective,
                        turn_id=current_physical_turn_id or logical_turn_id,
                        tokens_used=tokens_used,
                        token_budget=token_budget,
                        time_used_seconds=time_used_seconds,
                        turns_completed=turns_completed,
                        max_turns=goal_spec.max_turns,
                        detail=guardrail_detail,
                    )
                    break
            else:
                notification = await raw_client.next_goal_notification(goal_state)

            payload: object = notification.payload

            if isinstance(payload, TurnStartedNotification):
                saw_goal_started = True
                current_physical_turn_id = payload.turn.id
                active_run.current_turn_id = payload.turn.id
                delta_chunks.clear()
                continue

            if isinstance(payload, ThreadGoalClearedNotification):
                if not saw_goal_started:
                    continue
                goal_status = GoalStatus.CLEARED
                mapped = map_codex_notification(
                    notification,
                    default_session_id=session_id,
                    default_turn_id=current_physical_turn_id or logical_turn_id,
                    latest_usage=runtime.get_session_usage(session_id),
                    goal_id=goal_id,
                    turns_completed=turns_completed,
                    max_turns=goal_spec.max_turns,
                )
                await apply_mapped_notification(
                    runtime, mapped, goal_id=goal_id, turns_completed=turns_completed
                )
                for event in mapped.events:
                    await dispatch_event(on_event, event)
                if current_physical_turn_id is None:
                    break
                continue

            if isinstance(payload, ThreadGoalUpdatedNotification):
                saw_goal_started = True
                goal_status = map_goal_status(payload.goal.status)
                tokens_used = int(payload.goal.tokens_used)
                token_budget = payload.goal.token_budget
                time_used_seconds = int(payload.goal.time_used_seconds)
                mapped = map_codex_notification(
                    notification,
                    default_session_id=session_id,
                    default_turn_id=current_physical_turn_id or logical_turn_id,
                    latest_usage=runtime.get_session_usage(session_id),
                    goal_id=goal_id,
                    turns_completed=turns_completed,
                    max_turns=goal_spec.max_turns,
                )
                await apply_mapped_notification(
                    runtime, mapped, goal_id=goal_id, turns_completed=turns_completed
                )
                for event in mapped.events:
                    await dispatch_event(on_event, event)
                if (
                    current_physical_turn_id is None
                    and has_completed_turn
                    and goal_status in TERMINAL_GOAL_STATUSES
                ):
                    break
                continue

            if isinstance(payload, TurnCompletedNotification):
                saw_goal_started = True
                turns_completed += 1
                has_completed_turn = True
                last_completed_turn_id = payload.turn.id
                current_physical_turn_id = None
                active_run.current_turn_id = None
                final_turn_status = map_turn_status(payload.turn.status)
                if payload.turn.status == SdkTurnStatus.failed:
                    raw_goal_err = (
                        payload.turn.error.message
                        if payload.turn.error is not None
                        else "Codex goal turn failed"
                    )
                    last_error = _scrub_runtime_text(
                        raw_goal_err,
                        runtime.config.endpoint_api_key,
                        metadata=request.metadata,
                    )
                    await dispatch_event(
                        on_event,
                        ErrorEvent(
                            session_id=session_id,
                            message=last_error,
                            turn_id=payload.turn.id,
                            severity=ErrorSeverity.ERROR,
                            recoverable=False,
                        ),
                    )

                await runtime.sync_goal_update(
                    session_id=session_id,
                    goal_id=goal_id,
                    status=goal_status,
                    tokens_used=tokens_used,
                    token_budget=token_budget,
                    turns_completed=turns_completed,
                    time_used_seconds=time_used_seconds,
                    last_turn_id=last_completed_turn_id,
                )

                if active_run.interrupt_requested and goal_status == GoalStatus.ACTIVE:
                    goal_status = GoalStatus.PAUSED
                    guardrail_detail = "Goal interrupted by user"
                    await _emit_paused_goal(
                        runtime,
                        on_event=on_event,
                        session_id=session_id,
                        goal_id=goal_id,
                        objective=goal_spec.objective,
                        turn_id=last_completed_turn_id,
                        tokens_used=tokens_used,
                        token_budget=token_budget,
                        time_used_seconds=time_used_seconds,
                        turns_completed=turns_completed,
                        max_turns=goal_spec.max_turns,
                        detail=guardrail_detail,
                    )
                    break

                if (
                    goal_spec.max_turns is not None
                    and turns_completed >= goal_spec.max_turns
                    and goal_status == GoalStatus.ACTIVE
                ):
                    guardrail_detail = (
                        f"Goal reached max_turns ({goal_spec.max_turns}); paused"
                    )
                    try:
                        await raw_client.pause_goal(session_id)
                    except Exception as exc:
                        logger.warning(
                            "Failed to pause Codex goal %s after reaching max_turns: %s",
                            session_id,
                            _scrub_runtime_text(
                                str(exc) or type(exc).__name__,
                                runtime.config.endpoint_api_key,
                                metadata=request.metadata,
                            ),
                        )
                    goal_status = GoalStatus.PAUSED
                    await _emit_paused_goal(
                        runtime,
                        on_event=on_event,
                        session_id=session_id,
                        goal_id=goal_id,
                        objective=goal_spec.objective,
                        turn_id=last_completed_turn_id,
                        tokens_used=tokens_used,
                        token_budget=token_budget,
                        time_used_seconds=time_used_seconds,
                        turns_completed=turns_completed,
                        max_turns=goal_spec.max_turns,
                        detail=guardrail_detail,
                    )
                    break

                if goal_status in TERMINAL_GOAL_STATUSES:
                    break
                continue

            mapped = map_codex_notification(
                notification,
                default_session_id=session_id,
                default_turn_id=current_physical_turn_id or logical_turn_id,
                latest_usage=runtime.get_session_usage(session_id),
                goal_id=goal_id,
                turns_completed=turns_completed,
                max_turns=goal_spec.max_turns,
            )
            await apply_mapped_notification(
                runtime, mapped, goal_id=goal_id, turns_completed=turns_completed
            )
            if mapped.final_text is not None:
                final_text = mapped.final_text
            if mapped.assistant_delta:
                delta_chunks.append(mapped.assistant_delta)
            if mapped.usage is not None:
                latest_usage = mapped.usage
            for event in mapped.events:
                await dispatch_event(on_event, event)
    except _GoalStreamClosed:
        if active_run.interrupt_requested and goal_status == GoalStatus.ACTIVE:
            goal_status = GoalStatus.PAUSED
            final_turn_status = TurnStatus.INTERRUPTED
    except Exception as exc:
        final_turn_status = TurnStatus.FAILED
        goal_status = GoalStatus.FAILED
        last_error = _scrub_runtime_text(
            str(exc) or type(exc).__name__,
            runtime.config.endpoint_api_key,
            metadata=request.metadata,
        )
        await dispatch_event(
            on_event,
            ErrorEvent(
                session_id=session_id,
                message=last_error,
                turn_id=current_physical_turn_id or logical_turn_id,
                severity=ErrorSeverity.ERROR,
                recoverable=False,
            ),
        )
    finally:
        _cleanup_goal_state(raw_client, goal_state)
        async with runtime.runs_lock:
            if runtime.active_runs.get(workspace_key) is active_run:
                runtime.active_runs.pop(workspace_key, None)
            if runtime.active_goals.get(session_id) is active_run:
                runtime.active_goals.pop(session_id, None)
            if runtime.active_sessions.get(session_id) is active_run:
                runtime.active_sessions.pop(session_id, None)
            runtime.fail_compact_waiters_for_session(
                session_id,
                "活跃运行已结束，未收到上下文压缩确认通知",
            )

    if runtime.goal_store is not None:
        if goal_status == GoalStatus.CLEARED:
            await runtime.goal_store.aclear_goal(
                session_id, detail=guardrail_detail or last_error
            )
        else:
            await runtime.goal_store.aupdate_progress(
                goal_id,
                status=goal_status,
                tokens_used=tokens_used,
                token_budget=token_budget,
                turns_completed=turns_completed,
                time_used_seconds=time_used_seconds,
                last_turn_id=last_completed_turn_id or logical_turn_id,
                detail=guardrail_detail or last_error,
            )

    result = TurnResult(
        engine_id="codex",
        session_id=session_id,
        turn_id=logical_turn_id,
        status=final_turn_status,
        final_text=final_text or "".join(delta_chunks),
        usage=latest_usage or runtime.get_session_usage(session_id),
        goal_status=goal_status,
        error=last_error,
        started_at=started_at,
        completed_at=time.time(),
        metadata={
            "goal_id": goal_id,
            "turns_completed": turns_completed,
            "tokens_used": tokens_used,
            "token_budget": token_budget,
            "time_used_seconds": time_used_seconds,
        },
    )
    await dispatch_event(
        on_event,
        TurnCompletedEvent(
            session_id=session_id, result=result, turn_id=logical_turn_id
        ),
    )
    return result


async def execute_steer(
    runtime: CodexRuntimeState,
    *,
    raw_client_getter: Any,
    request: SteerRequest,
) -> SteerResult:
    """Inject a mid-turn steering instruction into an active Codex turn or goal."""
    async with runtime.runs_lock:
        active_run = runtime.active_runs.get(request.workspace_key)
        if active_run is None or (
            request.session_id and active_run.session_id != request.session_id
        ):
            active_run = runtime.active_sessions.get(request.session_id)

    if active_run is None:
        return SteerResult(
            outcome=SteerOutcome.NO_ACTIVE_TURN,
            detail="No active Codex turn for this workspace or session.",
            session_id=request.session_id,
            turn_id=request.turn_id,
            can_queue=True,
            can_interrupt_and_rerun=True,
        )

    inputs = build_turn_inputs(request.instruction, request.attachments)

    if active_run.kind == "turn" and active_run.handle is not None:
        target_turn_id = request.turn_id or str(
            getattr(active_run.handle, "id", active_run.turn_id)
        )
        try:
            response = await active_run.handle.steer(inputs)
            steered_turn_id = str(getattr(response, "turn_id", target_turn_id))
            return SteerResult(
                outcome=SteerOutcome.INJECTED,
                detail="Steer instruction injected into active Codex turn.",
                session_id=active_run.session_id,
                turn_id=steered_turn_id,
                can_queue=True,
                can_interrupt_and_rerun=True,
            )
        except Exception as exc:
            return classify_steer_error(
                exc, session_id=active_run.session_id, turn_id=target_turn_id
            )

    physical_turn_id = request.turn_id or active_run.current_turn_id
    if physical_turn_id is None and active_run.goal_state is not None:
        current_turn_fn = getattr(active_run.goal_state, "current_turn", None)
        if callable(current_turn_fn):
            candidate = current_turn_fn()
            if isinstance(candidate, str) and candidate:
                physical_turn_id = candidate

    if not physical_turn_id:
        return SteerResult(
            outcome=SteerOutcome.NO_ACTIVE_TURN,
            detail="Active goal is between physical turns; no steerable turn is currently running.",
            session_id=active_run.session_id,
            turn_id=None,
            can_queue=True,
            can_interrupt_and_rerun=True,
        )

    try:
        raw_client = raw_client_getter()
        response = await raw_client.turn_steer(
            active_run.session_id,
            physical_turn_id,
            inputs_to_wire(inputs),
        )
        steered_turn_id = str(getattr(response, "turn_id", physical_turn_id))
        return SteerResult(
            outcome=SteerOutcome.INJECTED,
            detail="Steer instruction injected into active Codex goal turn.",
            session_id=active_run.session_id,
            turn_id=steered_turn_id,
            can_queue=True,
            can_interrupt_and_rerun=True,
        )
    except Exception as exc:
        return classify_steer_error(
            exc, session_id=active_run.session_id, turn_id=physical_turn_id
        )


async def execute_interrupt(
    runtime: CodexRuntimeState,
    *,
    raw_client_getter: Any,
    workspace_key: str,
    session_id: str | None = None,
    turn_id: str | None = None,
) -> bool:
    """Interrupt the active turn or goal running in ``workspace_key``."""
    async with runtime.runs_lock:
        active_run = runtime.active_runs.get(workspace_key)
        if active_run is None and session_id is not None:
            active_run = runtime.active_sessions.get(session_id)
        if active_run is None:
            return False
        if (
            turn_id is not None
            and active_run.turn_id != turn_id
            and active_run.current_turn_id != turn_id
        ):
            return False
        active_run.interrupt_requested = True

    if active_run.kind == "turn" and active_run.handle is not None:
        await active_run.handle.interrupt()
        return True

    if active_run.kind == "goal":
        raw_client = raw_client_getter()
        cancel_fn = getattr(raw_client, "cancel_goal_operation", None)
        if active_run.goal_state is not None and callable(cancel_fn):
            await cancel_fn(active_run.goal_state)
        else:
            try:
                await raw_client.pause_goal(active_run.session_id)
            finally:
                if active_run.current_turn_id:
                    await raw_client.turn_interrupt(
                        active_run.session_id, active_run.current_turn_id
                    )
        return True

    return False


async def execute_pause_goal(
    runtime: CodexRuntimeState,
    *,
    raw_client: Any,
    session_id: str,
) -> GoalStateEvent:
    """Pause a persisted Codex ``ThreadGoal`` via ``thread/goal/set`` and sync ``GoalStore``."""
    response = await raw_client.pause_goal(session_id)
    goal = getattr(response, "goal", None)
    if goal is not None:
        status = map_goal_status(goal.status)
        objective: str | None = goal.objective
        tokens_used: int | None = int(goal.tokens_used)
        token_budget: int | None = goal.token_budget
        time_used_seconds: int | None = int(goal.time_used_seconds)
    else:
        status = GoalStatus.PAUSED
        objective = None
        tokens_used = None
        token_budget = None
        time_used_seconds = None

    goal_id = await runtime.sync_goal_update(
        session_id=session_id,
        goal_id=None,
        status=status,
        tokens_used=tokens_used,
        token_budget=token_budget,
        time_used_seconds=time_used_seconds,
    )
    return GoalStateEvent(
        session_id=session_id,
        status=status,
        objective=objective,
        goal_id=goal_id,
        tokens_used=tokens_used,
        token_budget=token_budget,
        time_used_seconds=time_used_seconds,
    )


async def execute_clear_goal(
    runtime: CodexRuntimeState,
    *,
    raw_client: Any,
    session_id: str,
) -> GoalStateEvent:
    """Clear a persisted Codex ``ThreadGoal`` via ``thread/goal/clear`` and sync ``GoalStore``."""
    response = await raw_client.thread_goal_clear(session_id)
    cleared = bool(getattr(response, "cleared", True))
    detail = "Goal cleared" if cleared else "No persisted goal to clear"
    goal_id = await runtime.sync_goal_clear(session_id=session_id, detail=detail)
    return GoalStateEvent(
        session_id=session_id,
        status=GoalStatus.CLEARED,
        goal_id=goal_id,
        detail=detail,
    )


_COMPACT_POST_ITEM_GRACE_SECONDS: float = 1.0


async def _wait_for_idle_compact(
    runtime: CodexRuntimeState,
    *,
    raw_client: Any,
    goal_state: Any,
    session_id: str,
    timeout: float,
) -> CompactResult:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    saw_compaction_item = False
    grace_deadline: float | None = None

    def _compacted() -> CompactResult:
        return CompactResult(
            outcome=CompactOutcome.COMPACTED,
            detail="Context compacted",
            session_id=session_id,
            usage=runtime.get_session_usage(session_id),
            auto_compact_enabled=True,
        )

    while True:
        now = loop.time()
        remaining = deadline - now
        if grace_deadline is not None:
            grace_remaining = grace_deadline - now
            if grace_remaining <= 0:
                return _compacted()
            wait_timeout = min(remaining, grace_remaining)
        else:
            wait_timeout = remaining

        if wait_timeout <= 0:
            if saw_compaction_item:
                return _compacted()
            return CompactResult(
                outcome=CompactOutcome.FAILED,
                detail=f"Context compaction timed out after {timeout:.1f}s",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )
        try:
            notification = await asyncio.wait_for(
                raw_client.next_goal_notification(goal_state),
                timeout=wait_timeout,
            )
        except (asyncio.TimeoutError, TimeoutError):
            if saw_compaction_item:
                return _compacted()
            return CompactResult(
                outcome=CompactOutcome.FAILED,
                detail=f"Context compaction timed out after {timeout:.1f}s",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )
        except _GoalStreamClosed:
            if saw_compaction_item:
                return _compacted()
            return CompactResult(
                outcome=CompactOutcome.FAILED,
                detail="Compaction event stream closed before confirmation",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )

        payload: object = notification.payload
        if (
            isinstance(payload, ThreadTokenUsageUpdatedNotification)
            and payload.thread_id == session_id
        ):
            window = payload.token_usage.model_context_window
            runtime.record_session_usage(
                session_id,
                last_usage=breakdown_to_token_usage(
                    payload.token_usage.last, context_window=window
                ),
                cumulative_usage=breakdown_to_token_usage(
                    payload.token_usage.total, context_window=window
                ),
            )
            continue

        if (
            isinstance(payload, ContextCompactedNotification)
            and payload.thread_id == session_id
        ):
            return _compacted()

        if (
            isinstance(payload, ItemCompletedNotification)
            and payload.thread_id == session_id
            and isinstance(unwrap_thread_item(payload.item), ContextCompactionThreadItem)
        ):
            saw_compaction_item = True
            if grace_deadline is None:
                grace_deadline = loop.time() + max(0.0, float(_COMPACT_POST_ITEM_GRACE_SECONDS))
            continue

        if (
            isinstance(payload, TurnCompletedNotification)
            and payload.thread_id == session_id
        ):
            if payload.turn.status == SdkTurnStatus.failed:
                err = (
                    payload.turn.error.message
                    if payload.turn.error is not None
                    else "Compaction turn failed"
                )
                return CompactResult(
                    outcome=CompactOutcome.FAILED,
                    detail=err,
                    session_id=session_id,
                    usage=runtime.get_session_usage(session_id),
                    auto_compact_enabled=True,
                )
            if payload.turn.status == SdkTurnStatus.interrupted:
                return CompactResult(
                    outcome=CompactOutcome.FAILED,
                    detail="Context compaction interrupted",
                    session_id=session_id,
                    usage=runtime.get_session_usage(session_id),
                    auto_compact_enabled=True,
                )
            if payload.turn.status == SdkTurnStatus.completed:
                return _compacted()


async def execute_compact(
    runtime: CodexRuntimeState,
    *,
    raw_client: Any,
    session_id: str,
    ensure_session: Callable[[bool], Awaitable[None]] | None = None,
) -> CompactResult:
    """Trigger native ``thread/compact/start`` and wait via event routing for confirmation."""
    timeout = max(0.05, float(runtime.config.compact_timeout_seconds))
    loop = asyncio.get_running_loop()

    goal_waiter: asyncio.Future[CompactResult] | None = None
    existing_inflight: asyncio.Future[CompactResult] | None = None
    owned_inflight: asyncio.Future[CompactResult] | None = None

    async with runtime.runs_lock:
        active_run = runtime.active_sessions.get(session_id)
        if active_run is not None:
            if active_run.kind == "turn":
                return CompactResult(
                    outcome=CompactOutcome.FAILED,
                    detail="当前会话有运行中的普通轮次，请等待本轮结束或先 /stop 后再执行 /compact。",
                    session_id=session_id,
                    usage=runtime.get_session_usage(session_id),
                    auto_compact_enabled=True,
                )
            goal_waiter = loop.create_future()
            runtime.compact_waiters.setdefault(session_id, []).append(goal_waiter)
        else:
            existing = runtime.inflight_compacts.get(session_id)
            if existing is not None and not existing.done():
                existing_inflight = existing
            else:
                owned_inflight = loop.create_future()
                runtime.inflight_compacts[session_id] = owned_inflight

    if goal_waiter is not None:
        try:
            await raw_client.thread_compact(session_id)
            return await asyncio.wait_for(goal_waiter, timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            return CompactResult(
                outcome=CompactOutcome.FAILED,
                detail=f"Context compaction timed out after {timeout:.1f}s",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )
        except Exception as exc:
            return CompactResult(
                outcome=CompactOutcome.FAILED,
                detail=f"Context compaction failed: {exc}",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )
        finally:
            async with runtime.runs_lock:
                waiters = runtime.compact_waiters.get(session_id)
                if waiters is not None:
                    with contextlib.suppress(ValueError):
                        waiters.remove(goal_waiter)
                    if not waiters:
                        runtime.compact_waiters.pop(session_id, None)

    if existing_inflight is not None:
        try:
            return await asyncio.wait_for(
                asyncio.shield(existing_inflight), timeout=timeout
            )
        except (asyncio.TimeoutError, TimeoutError):
            return CompactResult(
                outcome=CompactOutcome.FAILED,
                detail=f"Context compaction timed out after {timeout:.1f}s",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )

    assert owned_inflight is not None
    goal_state: Any | None = None
    result: CompactResult | None = None
    try:
        if ensure_session is not None:
            await ensure_session(False)
        goal_state = raw_client.register_goal_operation(session_id)
        try:
            await raw_client.thread_compact(session_id)
        except CodexError as exc:
            if ensure_session is None or "thread not found" not in str(exc).lower():
                raise
            _cleanup_goal_state(raw_client, goal_state)
            goal_state = None
            await ensure_session(True)
            goal_state = raw_client.register_goal_operation(session_id)
            await raw_client.thread_compact(session_id)
        result = await _wait_for_idle_compact(
            runtime,
            raw_client=raw_client,
            goal_state=goal_state,
            session_id=session_id,
            timeout=timeout,
        )
    except CodexError as exc:
        result = CompactResult(
            outcome=CompactOutcome.FAILED,
            detail=f"Context compaction RPC error: {exc}",
            session_id=session_id,
            usage=runtime.get_session_usage(session_id),
            auto_compact_enabled=True,
        )
    except Exception as exc:
        result = CompactResult(
            outcome=CompactOutcome.FAILED,
            detail=f"Context compaction failed: {exc}",
            session_id=session_id,
            usage=runtime.get_session_usage(session_id),
            auto_compact_enabled=True,
        )
    finally:
        if goal_state is not None:
            _cleanup_goal_state(raw_client, goal_state)
        final_result = (
            result
            if result is not None
            else CompactResult(
                outcome=CompactOutcome.FAILED,
                detail="Context compaction cancelled",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )
        )
        async with runtime.runs_lock:
            if runtime.inflight_compacts.get(session_id) is owned_inflight:
                runtime.inflight_compacts.pop(session_id, None)
        if not owned_inflight.done():
            owned_inflight.set_result(final_result)
    return final_result


def check_codex_health(
    state: CodexRuntimeState,
    *,
    started: bool,
    client: Any | None,
) -> EngineHealth:
    """Verify Codex app-server initialization state and version metadata."""
    if not started or client is None:
        return EngineHealth(
            healthy=False,
            detail="Codex engine is not started",
            version=None,
            metadata={"started": False, "baseline_version": CODEX_BASELINE_VERSION},
        )
    try:
        metadata = client.metadata
        server_info = getattr(metadata, "serverInfo", None)
        server_version = getattr(server_info, "version", None)
        server_name = getattr(server_info, "name", None)
        user_agent = getattr(metadata, "userAgent", None)
        resolved_version = str(server_version) if server_version else CODEX_BASELINE_VERSION
        return EngineHealth(
            healthy=True,
            detail="Codex app-server ready",
            version=resolved_version,
            metadata={
                "started": True,
                "baseline_version": CODEX_BASELINE_VERSION,
                "server_name": server_name,
                "user_agent": user_agent,
                "websockets_enabled": _resolve_websockets_enabled(state.config),
                "active_runs": len(state.active_runs),
                "cached_sessions": len(state.sessions),
            },
        )
    except Exception as exc:
        return EngineHealth(
            healthy=False,
            detail=f"Codex app-server unhealthy: {exc}",
            version=None,
            metadata={
                "started": started,
                "baseline_version": CODEX_BASELINE_VERSION,
                "error_type": type(exc).__name__,
            },
        )


async def list_codex_sessions(
    client: Any | None,
    config: CodexEngineConfig,
    *,
    page: int = 0,
    limit: int = 8,
) -> dict[str, Any]:
    """List persisted Codex sessions via SDK ``thread_list`` with graceful degradation."""
    safe_page = max(0, min(int(page), 50))
    safe_limit = max(1, min(int(limit), 50))
    empty: dict[str, Any] = {
        "items": [],
        "page": safe_page,
        "has_previous": safe_page > 0,
        "has_next": False,
    }
    if client is None:
        return empty
    thread_list_fn = getattr(client, "thread_list", None)
    if not callable(thread_list_fn):
        return empty

    source_kinds = [
        ThreadSourceKind.cli,
        ThreadSourceKind.vscode,
        ThreadSourceKind.exec,
        ThreadSourceKind.app_server,
        ThreadSourceKind.unknown,
    ]
    model_providers = [config.provider_id] if config.endpoint_base_url else None
    cursor: str | None = None
    response: Any = None
    try:
        for index in range(safe_page + 1):
            response = await thread_list_fn(
                cursor=cursor,
                limit=safe_limit,
                model_providers=model_providers,
                sort_direction=SortDirection.desc,
                sort_key=ThreadSortKey.updated_at,
                source_kinds=source_kinds,
            )
            if index < safe_page:
                next_cursor = getattr(response, "next_cursor", None)
                if not next_cursor:
                    return empty
                cursor = str(next_cursor)
    except Exception as exc:
        logger.warning(
            "Codex thread_list failed; degrading to empty session page: %s",
            _scrub_runtime_text(str(exc) or type(exc).__name__, config.endpoint_api_key),
        )
        return {
            "items": [],
            "page": safe_page,
            "has_previous": False,
            "has_next": False,
        }

    if response is None:
        return empty
    raw_items = getattr(response, "data", None) or []
    items: list[dict[str, Any]] = []
    for item in raw_items:
        if getattr(item, "ephemeral", False) or getattr(item, "parent_thread_id", None) is not None:
            continue
        item_id = str(getattr(item, "id", "") or "").strip()
        if not item_id:
            continue
        raw_title = getattr(item, "name", None) or getattr(item, "preview", None) or "未命名会话"
        title = " ".join(str(raw_title).split())[:200] or "未命名会话"
        updated_at = int(getattr(item, "updated_at", 0) or 0)
        items.append({"id": item_id, "title": title, "updated_at": updated_at})

    return {
        "items": items,
        "page": safe_page,
        "has_previous": safe_page > 0,
        "has_next": getattr(response, "next_cursor", None) is not None,
    }


def _scrub_probe_text(text: str, secret: str) -> str:
    cleaned = text.replace(secret, "[REDACTED]") if secret else text
    return redact_secret_patterns(cleaned).strip()[:400]


async def probe_codex_endpoint(
    config: CodexEngineConfig,
    client_factory: Callable[[CodexConfig], Any],
    base_url: str,
    api_key: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    timeout_seconds: float = 60.0,
) -> tuple[bool, str, str]:
    """Probe a Codex endpoint using an isolated ephemeral read-only thread."""
    try:
        validated_url = validate_url(base_url)
        validated_key = validate_key(api_key)
    except ValueError as exc:
        return False, _scrub_probe_text(str(exc), api_key), "api_key"

    resolved_model = model or config.default_model
    resolved_effort = effort or config.default_effort
    probe_cfg = CodexEngineConfig(
        default_model=resolved_model,
        default_effort=resolved_effort,
        plan_reasoning_effort=config.plan_reasoning_effort,
        endpoint_base_url=validated_url,
        endpoint_api_key=validated_key,
        provider_id=config.provider_id,
        provider_name=config.provider_name,
        provider_env_key=config.provider_env_key,
        codex_home=config.codex_home,
        default_cwd=config.default_cwd,
        delivery_mcp=None,
        prompt_store=None,
        prompt_enabled=False,
        auto_compact_token_limit=config.auto_compact_token_limit,
        compact_timeout_seconds=config.compact_timeout_seconds,
        codex_bin=config.codex_bin,
        extra_config_overrides=config.extra_config_overrides,
    )

    client: Any | None = None
    try:
        sdk_config = build_sdk_config(probe_cfg)
        client = client_factory(sdk_config)
        enter = getattr(client, "__aenter__", None)
        if callable(enter):
            await enter()
        else:
            start_fn = getattr(client, "start", None)
            if callable(start_fn):
                await start_fn()

        thread = await asyncio.wait_for(
            client.thread_start(
                approval_mode=ApprovalMode.deny_all,
                cwd=probe_cfg.default_cwd,
                ephemeral=True,
                model=resolved_model,
                model_provider=probe_cfg.provider_id,
                sandbox=Sandbox.read_only,
            ),
            timeout=timeout_seconds,
        )
        probe_prompt = (
            "Please confirm that this model endpoint is reachable by replying with "
            "one concise natural-language sentence. Do not use tools."
        )
        sdk_effort = parse_reasoning_effort(resolved_effort)
        run_fn = getattr(thread, "run", None)
        if callable(run_fn):
            result = await asyncio.wait_for(
                run_fn(
                    probe_prompt,
                    approval_mode=ApprovalMode.deny_all,
                    effort=sdk_effort,
                    model=resolved_model,
                    sandbox=Sandbox.read_only,
                ),
                timeout=timeout_seconds,
            )
            status_obj = getattr(result, "status", None)
            status_val = getattr(status_obj, "value", str(status_obj or ""))
            if status_val == "completed":
                return True, "Codex 模型调用成功", "api_key"
            return False, f"模型探测结束状态异常：{status_val}", "api_key"

        handle = await asyncio.wait_for(
            thread.turn(
                build_turn_inputs(probe_prompt),
                approval_mode=ApprovalMode.deny_all,
                cwd=probe_cfg.default_cwd,
                effort=sdk_effort,
                model=resolved_model,
                sandbox=Sandbox.read_only,
            ),
            timeout=timeout_seconds,
        )
        completed_ok = False
        failure_msg = ""

        async def _consume() -> None:
            nonlocal completed_ok, failure_msg
            async for notification in handle.stream():
                payload = getattr(notification, "payload", None)
                if isinstance(payload, TurnCompletedNotification):
                    if payload.turn.status == SdkTurnStatus.completed:
                        completed_ok = True
                    else:
                        failure_msg = (
                            payload.turn.error.message
                            if payload.turn.error is not None
                            else f"turn ended with {payload.turn.status.value}"
                        )
                    break

        await asyncio.wait_for(_consume(), timeout=timeout_seconds)
        if completed_ok:
            return True, "Codex 模型调用成功", "api_key"
        return (
            False,
            _scrub_probe_text(failure_msg or "Codex 模型探测未完成", validated_key),
            "api_key",
        )
    except (asyncio.TimeoutError, TimeoutError):
        return False, "Codex 中转站探测超时", "api_key"
    except Exception as exc:
        detail = _scrub_probe_text(str(exc) or type(exc).__name__, validated_key)
        return False, detail, "api_key"
    finally:
        if client is not None:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    await close_fn()
