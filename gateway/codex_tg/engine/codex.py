"""Codex 0.173.0 AgentEngine implementation over native openai_codex SDK.

Composed from:
- :mod:`codex_tg.engine.codex_events`: pure Notification -> AgentEvent mapping,
  usage parsing, and status/error conversions;
- :mod:`codex_tg.engine.codex_ops`: SDK config construction, turn/goal loops,
  steer/interrupt routing, and event-driven compaction.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from openai_codex import ApprovalMode, AsyncCodex, CodexConfig

from ..config_defaults import CODEX_BASELINE_VERSION, CODEX_REASONING_EFFORTS
from ..credentials import checked_workspace, endpoint_ready, normalized_endpoint
from ..i18n import t
from ..pre_instructions import compose_developer_instructions, sync_agents_md
from ..storage.goals import GoalRecord, GoalStore
from ._codex_goal import (
    execute_goal,
)
from ._codex_inspect import (
    check_codex_health,
    list_codex_sessions,
    probe_codex_endpoint,
)
from ._codex_runtime import (
    CodexEngineConfig,
    CodexRuntimeState,
    SessionState,
    execution_sandbox,
    sdk_model,
)
from ._codex_sdk import (
    build_sdk_config,
)
from ._codex_turn import (
    execute_turn,
)
from .codex_ops import (
    execute_clear_goal,
    execute_compact,
    execute_interrupt,
    execute_pause_goal,
    execute_steer,
)
from .protocol import (
    CompactResult,
    EngineCapabilities,
    EngineHealth,
    EngineId,
    EventCallback,
    GoalStateEvent,
    GoalStatus,
    SessionHandle,
    SteerRequest,
    SteerResult,
    TokenUsage,
    TurnRequest,
    TurnResult,
)

logger = logging.getLogger(__name__)


class CodexEngine:
    """Unified :class:`AgentEngine` implementation backed by ``openai_codex`` 0.173.0."""

    def __init__(
        self,
        config: CodexEngineConfig | None = None,
        *,
        goal_store: GoalStore | None = None,
        client_factory: Callable[[CodexConfig], Any] | None = None,
    ) -> None:
        self.config: CodexEngineConfig = config or CodexEngineConfig()
        self._state = CodexRuntimeState(self.config, goal_store=goal_store)
        self._client_factory: Callable[[CodexConfig], Any] = (
            client_factory if client_factory is not None else AsyncCodex
        )
        self._client: Any | None = None
        self._sdk_config: CodexConfig | None = None
        self._started: bool = False
        self._endpoint_dirty: bool = False
        self._lifecycle_lock = asyncio.Lock()
        self._dispatches = 0

    @property
    def engine_id(self) -> EngineId:
        return "codex"

    @property
    def capabilities(self) -> EngineCapabilities:
        return EngineCapabilities(
            engine_id="codex",
            display_name="Codex",
            baseline_version=CODEX_BASELINE_VERSION,
            supports_native_goal=True,
            supports_live_steer=True,
            supports_native_compact=True,
            supports_auto_compact=True,
            supports_subagent_tracking=True,
            supports_plan_steps=True,
            supports_websockets=True,
            supports_mcp=True,
            supported_efforts=CODEX_REASONING_EFFORTS,
        )

    @property
    def sdk_config(self) -> CodexConfig | None:
        """Last :class:`CodexConfig` built for starting the SDK client."""
        return self._sdk_config

    def build_sdk_config(self) -> CodexConfig:
        """Build a clean :class:`CodexConfig` respecting config.toml transport settings and injecting MCP."""
        return build_sdk_config(self.config)

    def sync_pre_instructions(
        self,
        *,
        enabled: bool | None = None,
        instructions: str | None = None,
    ) -> Path | None:
        """Synchronize the managed pre-instructions block in ``$CODEX_HOME/AGENTS.md``."""
        if self.config.codex_home is None:
            return None
        effective_enabled = (
            self.config.prompt_enabled if enabled is None else enabled
        )
        if instructions is not None:
            text = instructions
        elif self.config.prompt_store is not None:
            text = self.config.prompt_store.read()
        else:
            text = ""
        return sync_agents_md(
            self.config.codex_home,
            text,
            enabled=effective_enabled,
        )

    def _resolve_developer_instructions(
        self,
        extra_instructions: str | None = None,
        *,
        revision: str | None = None,
    ) -> str | None:
        return compose_developer_instructions(
            self.config.prompt_store,
            enabled=self.config.prompt_enabled,
            revision=revision,
            extra_instructions=extra_instructions,
        )

    def _require_client(self) -> Any:
        if not self._started or self._client is None:
            raise RuntimeError(
                "CodexEngine is not started; call await engine.start() first"
            )
        return self._client

    def _raw_client(self) -> Any:
        client = self._require_client()
        raw = getattr(client, "_client", None)
        return raw if raw is not None else client

    def get_session_usage(self, session_id: str) -> TokenUsage | None:
        """Return the latest per-turn context window :class:`TokenUsage` for a session."""
        return self._state.get_session_usage(session_id)

    def latest_usage(self, session_id: str) -> TokenUsage | None:
        """Unified alias for :meth:`get_session_usage`."""
        return self.get_session_usage(session_id)

    def get_cumulative_usage(self, session_id: str) -> TokenUsage | None:
        """Return the latest cumulative :class:`TokenUsage` for a session."""
        return self._state.get_cumulative_usage(session_id)

    def has_active_runs(self) -> bool:
        """Return ``True`` while any Codex turn or goal is in flight across any workspace."""
        return self._dispatches > 0 or bool(self._state.active_runs)

    @contextmanager
    def _hold_client(self) -> Iterator[None]:
        # A task is already using the current binding while the SDK is waiting
        # for a thread/turn id, before it appears in active_runs.
        self._dispatches += 1
        try:
            yield
        finally:
            self._dispatches -= 1

    def configure_endpoint(
        self,
        base_url: str | None,
        api_key: str | None,
        auth: str = "api_key",
    ) -> None:
        """Update Codex endpoint settings, marking the running client for reload if changed."""
        if base_url or api_key or auth == "login":
            ep = normalized_endpoint("codex", base_url or "", api_key or "", auth)
            base_url, api_key = ep["base_url"], ep["api_key"]
        changed = (
            self.config.endpoint_auth != auth
            or self.config.endpoint_base_url != base_url
            or self.config.endpoint_api_key != api_key
        )
        self.config.endpoint_auth = auth
        self.config.endpoint_base_url = base_url
        self.config.endpoint_api_key = api_key
        if changed and (self._started or self._lifecycle_lock.locked()):
            self._endpoint_dirty = True

    async def apply_endpoint(
        self,
        base_url: str | None,
        api_key: str | None,
        auth: str = "api_key",
    ) -> None:
        """Update endpoint settings and restart app-server only when no runs are active."""
        self.configure_endpoint(base_url, api_key, auth)
        if self._started and self._endpoint_dirty and not self.has_active_runs():
            await self.reload_config()

    async def flush_pending_reload(self) -> bool:
        """Reload app-server if an endpoint/MCP change was deferred and engine is now idle."""
        if self._started and self._endpoint_dirty and not self.has_active_runs():
            await self.reload_config()
            return True
        return False

    def set_delivery_mcp(self, delivery_mcp: Mapping[str, Any] | None) -> None:
        """Update Telegram delivery MCP configuration for future client starts."""
        updated = dict(delivery_mcp) if delivery_mcp is not None else None
        if self.config.delivery_mcp != updated and (self._started or self._lifecycle_lock.locked()):
            self._endpoint_dirty = True
        self.config.delivery_mcp = updated

    async def reload_config(self) -> None:
        """Restart the Codex app-server client while preserving persisted threads."""
        await self.close()
        await self.start()

    async def list_sessions(self, page: int = 0, limit: int = 8) -> dict[str, Any]:
        """List persisted Codex sessions with unified pagination shape."""
        return await list_codex_sessions(
            self._client if self._started else None,
            self.config,
            page=page,
            limit=limit,
        )

    async def probe_endpoint(
        self,
        base_url: str,
        api_key: str,
        *,
        model: str | None = None,
        effort: str | None = None,
    ) -> tuple[bool, str, str]:
        """Probe endpoint reachability and model availability without mutating live state."""
        return await probe_codex_endpoint(
            self.config,
            self._client_factory,
            base_url,
            api_key,
            model=model,
            effort=effort,
        )

    async def start(self) -> None:
        """Start the Codex app-server client and sync managed ``AGENTS.md``."""
        async with self._lifecycle_lock:
            if self._started and self._client is not None:
                return
            if (
                self.config.codex_home is not None
                and self.config.prompt_store is not None
            ):
                self.sync_pre_instructions()
            # A binding may change while the SDK is awaiting its initialize response.
            # Only changes made before this snapshot are included in this process.
            self._endpoint_dirty = False
            sdk_config = self.build_sdk_config()
            client = self._client_factory(sdk_config)
            enter = getattr(client, "__aenter__", None)
            if callable(enter):
                await enter()
            else:
                start_fn = getattr(client, "start", None)
                if callable(start_fn):
                    await start_fn()
            self._sdk_config = sdk_config
            self._client = client
            self._started = True

    async def close(self) -> None:
        """Close the Codex app-server client and clear in-memory session caches."""
        async with self._lifecycle_lock:
            self._started = False
            self._state.fail_all_compact_waiters(
                "CodexEngine closed while waiting for compaction"
            )
            self._state.sessions.clear()
            client = self._client
            self._client = None
            if client is not None:
                close_fn = getattr(client, "close", None)
                if callable(close_fn):
                    await close_fn()

    async def _signed_in(self) -> bool:
        try:
            with self._hold_client():
                result = await asyncio.wait_for(self._require_client().account(refresh_token=False), timeout=5)
            return result.account is not None and result.account.root.type == "chatgpt"
        except Exception:
            return False

    async def health_check(self) -> EngineHealth:
        """Report app-server health separately from the owner's local sign-in state."""
        status = check_codex_health(self._state, started=self._started, client=self._client)
        if status.healthy and self.config.endpoint_auth == "login":
            signed_in = await self._signed_in()
            return EngineHealth(
                healthy=True, version=status.version,
                detail=status.detail if signed_in else t("auth.codex_login_required"),
                metadata={**status.metadata, "login_required": not signed_in},
            )
        return status

    async def _require_login(self) -> None:
        if self.config.endpoint_auth == "login" and not await self._signed_in():
            raise RuntimeError(t("auth.codex_login_required"))

    def _check_dispatch(self, cwd: str) -> None:
        if self._endpoint_dirty:
            raise RuntimeError("Codex endpoint change pending. Retry after the active run finishes.")
        if not self.config.endpoint_api_key and self.config.endpoint_auth != "login":
            raise RuntimeError("Configure a Codex API key or CLI login before submitting a task")
        if checked_workspace(cwd) != cwd:
            raise ValueError("Codex requires a canonical working directory")

    def _check_request(self, request: TurnRequest) -> None:
        if request.session.engine_id != self.engine_id or request.workspace_key != request.session.workspace_key:
            raise ValueError("Codex request and session workspace mismatch")
        if "endpoint" not in request.metadata:
            return
        ep = request.metadata["endpoint"]
        if not isinstance(ep, Mapping) or ep.get("engine", "codex") != "codex" or not endpoint_ready(ep):
            raise ValueError("Incomplete or mismatched Codex endpoint revision")
        requested = normalized_endpoint("codex", ep.get("base_url") or "", ep.get("api_key") or "", ep.get("auth", "api_key"))
        current = normalized_endpoint(
            "codex", self.config.endpoint_base_url or "", self.config.endpoint_api_key or "", self.config.endpoint_auth,
        )
        if requested != current:
            raise RuntimeError("Codex endpoint changed before task dispatch. Retry with the bound revision.")

    def _thread_config_payload(self) -> dict[str, Any] | None:
        if self.config.plan_reasoning_effort:
            return {"plan_mode_reasoning_effort": self.config.plan_reasoning_effort}
        return None

    async def create_session(
        self,
        *,
        cwd: str,
        workspace_key: str,
        model: str | None = None,
        effort: str | None = None,
        developer_instructions: str | None = None,
    ) -> SessionHandle:
        """Create a new workspace-isolated Codex thread."""
        await self._require_login()
        self._check_dispatch(cwd)
        client = self._require_client()
        resolved_model = model or self.config.default_model
        resolved_effort = effort or self.config.default_effort
        resolved_instructions = self._resolve_developer_instructions(
            developer_instructions
        )
        model_provider = self.config.active_provider_id
        with self._hold_client():
            thread = await client.thread_start(
                approval_mode=ApprovalMode.deny_all,
                cwd=cwd,
                model=sdk_model(resolved_model),
                model_provider=model_provider,
                sandbox=execution_sandbox(self.config),
                developer_instructions=resolved_instructions,
                config=self._thread_config_payload(),
            )
        session_id = str(thread.id)
        metadata: dict[str, Any] = {}
        if model_provider:
            metadata["model_provider"] = model_provider
        handle = SessionHandle(
            engine_id="codex",
            session_id=session_id,
            cwd=cwd,
            workspace_key=workspace_key,
            model=resolved_model,
            effort=resolved_effort,
            metadata=metadata,
        )
        self._state.sessions[session_id] = SessionState(handle=handle, thread=thread)
        return handle

    async def resume_session(
        self,
        session_id: str,
        *,
        cwd: str,
        workspace_key: str,
        model: str | None = None,
        effort: str | None = None,
        developer_instructions: str | None = None,
    ) -> SessionHandle:
        """Resume an existing Codex thread, falling back cleanly if rollout is missing."""
        await self._require_login()
        self._check_dispatch(cwd)
        client = self._require_client()
        resolved_model = model or self.config.default_model
        resolved_effort = effort or self.config.default_effort
        resolved_instructions = self._resolve_developer_instructions(
            developer_instructions
        )
        model_provider = self.config.active_provider_id
        try:
            with self._hold_client():
                thread = await client.thread_resume(
                    session_id,
                    approval_mode=ApprovalMode.deny_all,
                    cwd=cwd,
                    model=sdk_model(resolved_model),
                    model_provider=model_provider,
                    sandbox=execution_sandbox(self.config),
                    developer_instructions=resolved_instructions,
                    config=self._thread_config_payload(),
                )
        except Exception as exc:
            if "no rollout found for thread id" not in str(exc).lower():
                raise
            logger.warning(
                "Codex rollout missing for session %s in workspace %s; creating fresh session",
                session_id,
                workspace_key,
            )
            self._state.sessions.pop(session_id, None)
            fresh = await self.create_session(
                cwd=cwd,
                workspace_key=workspace_key,
                model=resolved_model,
                effort=resolved_effort,
                developer_instructions=developer_instructions,
            )
            fallback_meta = dict(fresh.metadata)
            fallback_meta["resumed_fallback_from"] = session_id
            updated = SessionHandle(
                engine_id=fresh.engine_id,
                session_id=fresh.session_id,
                cwd=fresh.cwd,
                workspace_key=fresh.workspace_key,
                model=fresh.model,
                effort=fresh.effort,
                created_at=fresh.created_at,
                metadata=fallback_meta,
            )
            cached = self._state.sessions.get(updated.session_id)
            if cached is not None:
                cached.handle = updated
            return updated

        resumed_id = str(thread.id)
        previous = self._state.sessions.get(resumed_id)
        metadata: dict[str, Any] = {}
        if model_provider:
            metadata["model_provider"] = model_provider
        handle = SessionHandle(
            engine_id="codex",
            session_id=resumed_id,
            cwd=cwd,
            workspace_key=workspace_key,
            model=resolved_model,
            effort=resolved_effort,
            metadata=metadata,
        )
        self._state.sessions[resumed_id] = SessionState(
            handle=handle,
            thread=thread,
            last_usage=previous.last_usage if previous is not None else None,
            cumulative_usage=previous.cumulative_usage if previous is not None else None,
            goal_id=previous.goal_id if previous is not None else None,
        )
        return handle

    async def _ensure_thread(
        self,
        session: SessionHandle,
        *,
        model: str | None = None,
        developer_instructions: str | None = None,
    ) -> tuple[SessionHandle, Any]:
        self._check_dispatch(session.cwd)
        cached = self._state.sessions.get(session.session_id)
        if cached is not None and cached.thread is not None:
            await self._require_login()
            if cached.handle.workspace_key != session.workspace_key or cached.handle.cwd != session.cwd:
                raise ValueError("Codex session workspace mismatch")
            return session, cached.thread
        resumed = await self.resume_session(
            session.session_id,
            cwd=session.cwd,
            workspace_key=session.workspace_key,
            model=model or session.model,
            effort=session.effort,
            developer_instructions=developer_instructions,
        )
        entry = self._state.sessions[resumed.session_id]
        assert entry.thread is not None
        return resumed, entry.thread

    async def run_turn(
        self,
        request: TurnRequest,
        *,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        """Execute a single Codex turn bound to ``request.workspace_key`` and ``request.session.cwd``."""
        await self.flush_pending_reload()
        self._check_request(request)
        session, thread = await self._ensure_thread(
            request.session,
            model=request.model,
            developer_instructions=request.developer_instructions,
        )
        self._check_request(request)
        self._check_dispatch(session.cwd)
        with self._hold_client():
            return await execute_turn(
                self._state,
                session=session,
                thread=thread,
                request=request,
                on_event=on_event,
            )

    async def run_goal(
        self,
        request: TurnRequest,
        *,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        """Execute a native Codex ``ThreadGoal`` with full goal streaming and SQLite persistence."""
        if request.goal is not None and request.goal.max_budget_usd is not None:
            raise ValueError(t("goal.codex_usd"))
        await self.flush_pending_reload()
        self._check_request(request)
        session, _thread = await self._ensure_thread(
            request.session,
            model=request.model,
            developer_instructions=request.developer_instructions,
        )
        self._check_request(request)
        self._check_dispatch(session.cwd)
        effective_request = (
            request
            if session is request.session
            and session.session_id == request.session.session_id
            else TurnRequest(
                session=session,
                prompt=request.prompt,
                workspace_key=request.workspace_key,
                model=request.model,
                effort=request.effort,
                attachments=request.attachments,
                goal=request.goal,
                developer_instructions=request.developer_instructions,
                metadata=request.metadata,
            )
        )
        with self._hold_client():
            return await execute_goal(
                self._state,
                raw_client=self._raw_client(),
                request=effective_request,
                on_event=on_event,
            )

    async def steer(self, request: SteerRequest) -> SteerResult:
        """Inject a mid-turn steering instruction into an active Codex turn or goal."""
        return await execute_steer(
            self._state,
            raw_client_getter=self._raw_client,
            request=request,
        )

    async def interrupt(
        self,
        workspace_key: str,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
    ) -> bool:
        """Interrupt the active turn or goal running in ``workspace_key``."""
        return await execute_interrupt(
            self._state,
            raw_client_getter=self._raw_client,
            workspace_key=workspace_key,
            session_id=session_id,
            turn_id=turn_id,
        )

    async def pause_goal(self, session_id: str) -> GoalStateEvent:
        """Pause a persisted Codex ``ThreadGoal`` via ``thread/goal/set`` and sync ``GoalStore``."""
        return await execute_pause_goal(
            self._state,
            raw_client=self._raw_client(),
            session_id=session_id,
        )

    async def clear_goal(self, session_id: str) -> GoalStateEvent:
        """Clear a persisted Codex ``ThreadGoal`` via ``thread/goal/clear`` and sync ``GoalStore``."""
        return await execute_clear_goal(
            self._state,
            raw_client=self._raw_client(),
            session_id=session_id,
        )

    async def recover_goals(
        self,
        reason: str = "Gateway restarted while goal was active; paused for recovery.",
    ) -> list[GoalRecord]:
        """Transition interrupted active goals to paused and return recoverable Codex goals."""
        if self._state.goal_store is None:
            return []
        await self._state.goal_store.arecover_interrupted_goals(reason=reason)
        paused = await self._state.goal_store.alist_goals(
            status=GoalStatus.PAUSED, limit=100
        )
        return [record for record in paused if record.engine == "codex"]

    async def _ensure_thread_loaded_for_compact(
        self,
        session_id: str,
        *,
        cwd: str | None = None,
        force_resume: bool = False,
    ) -> None:
        """Ensure ``session_id`` is loaded in Codex app-server before ``thread/compact/start``.

        Never falls back to ``create_session()`` when the rollout is missing so compacting
        an unknown/expired thread fails honestly without creating an orphan empty session.
        """
        previous = self._state.sessions.get(session_id)
        if previous is not None:
            if cwd and cwd != previous.handle.cwd:
                raise ValueError("Codex compact workspace mismatch")
            if not force_resume and previous.thread is not None:
                self._check_dispatch(previous.handle.cwd)
                return

        client = self._require_client()
        resolved_cwd = (
            cwd
            or (previous.handle.cwd if previous is not None else None)
            or self.config.default_cwd
        )
        self._check_dispatch(resolved_cwd)
        resolved_model = (
            previous.handle.model
            if previous is not None and previous.handle.model
            else self.config.default_model
        )
        resolved_effort = (
            previous.handle.effort
            if previous is not None and previous.handle.effort
            else self.config.default_effort
        )
        resolved_workspace_key = (
            previous.handle.workspace_key if previous is not None else ""
        )
        resolved_instructions = self._resolve_developer_instructions(None)
        model_provider = self.config.active_provider_id
        with self._hold_client():
            thread = await client.thread_resume(
                session_id,
                approval_mode=ApprovalMode.deny_all,
                cwd=resolved_cwd,
                model=sdk_model(resolved_model),
                model_provider=model_provider,
                sandbox=execution_sandbox(self.config),
                developer_instructions=resolved_instructions,
                config=self._thread_config_payload(),
            )
        resumed_id = str(thread.id)
        existing = self._state.sessions.get(resumed_id) or previous
        metadata: dict[str, Any] = {}
        if model_provider:
            metadata["model_provider"] = model_provider
        handle = SessionHandle(
            engine_id="codex",
            session_id=resumed_id,
            cwd=resolved_cwd,
            workspace_key=resolved_workspace_key,
            model=resolved_model,
            effort=resolved_effort,
            metadata=metadata,
        )
        self._state.sessions[resumed_id] = SessionState(
            handle=handle,
            thread=thread,
            last_usage=existing.last_usage if existing is not None else None,
            cumulative_usage=(
                existing.cumulative_usage if existing is not None else None
            ),
            goal_id=existing.goal_id if existing is not None else None,
        )

    async def compact(
        self,
        session_id: str,
        *,
        cwd: str | None = None,
    ) -> CompactResult:
        """Trigger native ``thread/compact/start`` and wait via event routing for confirmation."""
        await self.flush_pending_reload()

        await self._require_login()
        cached = self._state.sessions.get(session_id)
        if cached is not None:
            if cwd and cwd != cached.handle.cwd:
                raise ValueError("Codex compact workspace mismatch")
            self._check_dispatch(cached.handle.cwd)

        async def _ensure_loaded(force_resume: bool) -> None:
            await self._ensure_thread_loaded_for_compact(
                session_id,
                cwd=cwd,
                force_resume=force_resume,
            )

        with self._hold_client():
            return await execute_compact(
                self._state,
                raw_client=self._raw_client(),
                session_id=session_id,
                ensure_session=_ensure_loaded,
            )


__all__ = [
    "CodexEngine",
    "CodexEngineConfig",
]
