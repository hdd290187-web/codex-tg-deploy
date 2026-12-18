"""Per-workspace concurrent task scheduler with live steer, fallback, compact, and goals."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from ..activity import acquire_activity
from ..boundaries import checked_upload
from ..context_history import record_compaction
from ..credentials import Credentials
from ..engine.protocol import (
    AttachmentRef,
    CompactEvent,
    CompactOutcome,
    CompactResult,
    GoalSpec,
    SteerOutcome,
    SteerRequest,
    TokenUsage,
)
from ..engine.registry import EngineRegistry
from ..i18n import t
from ..operations import DeliveryService
from ..storage import ChatSettingsRecord, UnifiedStorage, WorkspaceRecord
from ..telegram import split_text
from ..ui.edit_gate import ChatEditGateRegistry
from ..ui.formatters import Sanitizer, humanize_error
from ..workspace.manager import WorkspaceManager
from ._recovery import retry_task
from ._runner import (
    attachments_to_raw,
    run_workspace_worker,
    thread_kwargs,
)
from ._types import (
    CompactDispatchResult,
    FallbackApplyResult,
    RunningTask,
    SteerDispatchResult,
    SteerFallbackEntry,
    SubmitResult,
)

logger = logging.getLogger(__name__)


class TaskScheduler:
    """Dynamic per-workspace worker orchestrator with true multi-Topic parallelism."""

    def __init__(
        self,
        *,
        storage: UnifiedStorage,
        registry: EngineRegistry,
        workspace_manager: WorkspaceManager,
        telegram: Any,
        sanitizer: Sanitizer,
        delivery_service: DeliveryService | None = None,
        credentials: Credentials | None = None,
        prompt_provider: Callable[..., tuple[str | None, str]] | None = None,
        stop_event: asyncio.Event | None = None,
        board_min_edit_interval: float = 2.0,
        board_heartbeat_interval: float = 5.0,
        board_clock: Callable[[], float] | None = None,
        board_sleeper: Callable[[float], Awaitable[None]] | None = None,
        board_heartbeat_sleeper: Callable[[float], Awaitable[None]] | None = None,
        edit_gate_registry: ChatEditGateRegistry | None = None,
        fallback_ttl_seconds: float = 600.0,
        worker_idle_timeout: float = 5.0,
        max_detail_history: int = 64,
    ) -> None:
        self.storage = storage
        self.registry = registry
        self.workspace_manager = workspace_manager
        self.telegram = telegram
        self.sanitizer = sanitizer
        self.delivery_service = delivery_service
        self.credentials = credentials
        self._prompt_provider = prompt_provider
        self.stop_event = stop_event if stop_event is not None else asyncio.Event()
        self._board_min_edit_interval = board_min_edit_interval
        self._board_heartbeat_interval = max(0.0, float(board_heartbeat_interval))
        self._board_clock = board_clock
        self._board_sleeper = board_sleeper
        self._board_heartbeat_sleeper = board_heartbeat_sleeper
        self.edit_gate_registry: ChatEditGateRegistry = (
            edit_gate_registry
            if edit_gate_registry is not None
            else ChatEditGateRegistry(clock=board_clock)
        )
        self._fallback_ttl_seconds = max(30.0, float(fallback_ttl_seconds))
        self._worker_idle_timeout = max(0.05, float(worker_idle_timeout))
        self._max_detail_history = max(8, int(max_detail_history))

        self._endpoint_locks: dict[str, asyncio.Lock] = {}
        self._endpoint_users: dict[str, dict[int, Mapping[str, Any]]] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._worker_events: dict[str, asyncio.Event] = {}
        self._inflight_tasks: dict[str, tuple[int, str]] = {}
        self._active_runs: dict[str, RunningTask] = {}
        self._card_to_workspace: dict[tuple[int, int], str] = {}
        self._latest_usage: dict[tuple[str, str], tuple[str, TokenUsage | None]] = {}
        self._pending_compacts: set[str] = set()
        self._steer_fallbacks: dict[str, SteerFallbackEntry] = {}
        self._task_details: OrderedDict[int, str] = OrderedDict()

    def endpoint_lock(self, engine_id: str) -> asyncio.Lock:
        return self._endpoint_locks.setdefault(engine_id, asyncio.Lock())

    async def reserve_endpoint(self, engine_id: str, task_id: int, endpoint: Mapping[str, Any]) -> None:
        """Share an engine process only across identical credential bindings."""
        async with self.endpoint_lock(engine_id):
            users = self._endpoint_users.setdefault(engine_id, {})
            if users and next(iter(users.values())) != endpoint:
                raise ValueError(t("runtime.credential_busy"))
            if not users:
                engine = self.registry.require(engine_id)
                active = getattr(engine, "has_active_runs", None)
                if callable(active) and active():
                    raise ValueError(t("runtime.credential_busy"))
                apply = getattr(engine, "apply_endpoint", None)
                if callable(apply):
                    await apply(endpoint["base_url"], endpoint["api_key"], endpoint["auth"])
            users[task_id] = endpoint

    async def release_endpoint(self, engine_id: str, task_id: int) -> None:
        async with self.endpoint_lock(engine_id):
            users = self._endpoint_users.get(engine_id, {})
            previous = users.pop(task_id, None)
            if users:
                return
            engine = self.registry.require(engine_id)
            try:
                # A queued task can use an older, immutable credential revision.
                # Do not let it become the default for subsequent engine commands.
                current = self.credentials.get(engine_id) if self.credentials is not None else {}
                configure = getattr(engine, "configure_endpoint", None)
                if previous and current and current != previous and callable(configure):
                    configure(current["base_url"], current["api_key"], current["auth"])
                flush = getattr(engine, "flush_pending_reload", None)
                if callable(flush):
                    await flush()
            except Exception as exc:
                logger.warning("Deferred engine reload failed for %s: %s", engine_id, type(exc).__name__)

    def active_runs(self) -> dict[str, RunningTask]:
        return dict(self._active_runs)

    def active_run(self, workspace_key: str) -> RunningTask | None:
        return self._active_runs.get(workspace_key)

    def is_workspace_inflight(self, workspace_key: str) -> bool:
        return workspace_key in self._inflight_tasks or workspace_key in self._active_runs

    def has_active_engine_run(
        self, engine_id: str, *, exclude_workspace: str | None = None
    ) -> bool:
        for ws_key, run in self._active_runs.items():
            if ws_key != exclude_workspace and run.engine_id == engine_id:
                return True
        for ws_key, (_tid, eng_id) in self._inflight_tasks.items():
            if ws_key != exclude_workspace and eng_id == engine_id:
                return True
        return False

    def active_count(self) -> int:
        return len(set(self._inflight_tasks) | set(self._active_runs))

    def latest_usage(
        self, workspace_key: str, engine_id: str | None = None
    ) -> TokenUsage | None:
        """Return context usage only for the workspace's selected engine and session."""
        ws = self.workspace_manager.get_workspace(workspace_key)
        if ws is None or not ws.session_id or (engine_id is not None and engine_id != ws.engine):
            return None
        cached = self._latest_usage.get((workspace_key, ws.engine))
        if cached is not None and cached[0] == ws.session_id:
            return cached[1]
        engine = self.registry.get(ws.engine)
        usage_fn = getattr(engine, "latest_usage", None)
        if callable(usage_fn):
            fetched = usage_fn(ws.session_id)
            if isinstance(fetched, TokenUsage):
                return fetched
        return None

    def resolve_reply_workspace(
        self, chat_id: int, reply_to_message_id: int | None
    ) -> str | None:
        """Map a reply to an active ProgressBoard message back to its ``workspace_key``."""
        if reply_to_message_id is None:
            return None
        return self._card_to_workspace.get((int(chat_id), int(reply_to_message_id)))

    def detail_for_task(self, task_id: int) -> str | None:
        """Return live or recently cached sanitized detail snapshot for ``task_id``."""
        tid = int(task_id)
        for run in self._active_runs.values():
            if run.task_id == tid:
                return run.board.render_detail()
        return self._task_details.get(tid)

    def _record_usage(self, workspace_key: str, engine_id: str, session_id: str, usage: TokenUsage | None) -> None:
        self._latest_usage[(workspace_key, engine_id)] = (session_id, usage)

    async def _record_compaction(
        self, workspace_key: str, engine_id: str, session_id: str, event: CompactEvent | CompactResult
    ) -> None:
        if event.usage is not None or event.outcome == CompactOutcome.COMPACTED:
            # Keep explicit None so the engine fallback cannot revive a pre-compaction sample.
            self._record_usage(workspace_key, engine_id, event.session_id or session_id, event.usage)
        await record_compaction(self.storage, workspace_key, engine_id, event)

    def _record_detail(self, task_id: int, detail: str) -> None:
        tid = int(task_id)
        self._task_details[tid] = detail
        self._task_details.move_to_end(tid)
        while len(self._task_details) > self._max_detail_history:
            self._task_details.popitem(last=False)

    def ensure_worker(self, workspace_key: str) -> None:
        """Ensure an active worker coroutine exists and is awake for ``workspace_key``."""
        event = self._worker_events.get(workspace_key)
        if event is None:
            event = asyncio.Event()
            self._worker_events[workspace_key] = event
        event.set()
        existing = self._workers.get(workspace_key)
        if existing is None or existing.done():
            self._workers[workspace_key] = asyncio.create_task(
                self._workspace_worker(workspace_key),
                name=f"workspace-worker:{workspace_key}",
            )

    async def start_pending_workers(self) -> int:
        """Spawn workers for any workspaces that have queued tasks after restart."""
        keys = await self.storage.db.run(self.storage.tasks.pending_workspaces)
        for ws_key in keys:
            self.ensure_worker(ws_key)
        return len(keys)

    async def shutdown(self) -> None:
        """Stop all active runs and await clean termination of all workspace workers."""
        self.stop_event.set()
        for ws_key in list(self._active_runs):
            with contextlib.suppress(Exception):
                await self.stop_workspace(ws_key)
        for ev in self._worker_events.values():
            ev.set()
        tasks = [t for t in self._workers.values() if not t.done()]
        for worker in tasks:
            worker.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._workers.clear()

    async def retry_task(
        self, workspace: WorkspaceRecord, task_id: int, *, user_id: int
    ) -> SubmitResult:
        return await retry_task(self, workspace, task_id, user_id)

    async def submit_task(
        self,
        workspace: WorkspaceRecord,
        *,
        user_id: int,
        text: str,
        attachments: Sequence[Mapping[str, Any]] = (),
        source_ref: str | None = None,
        batch_id: int | None = None,
    ) -> SubmitResult:
        """Enqueue a regular task for ``workspace`` without interrupting active work."""
        return await self._enqueue_work(
            workspace,
            user_id=user_id,
            text=text,
            attachments=attachments,
            kind="task",
            goal_spec=None,
            source_ref=source_ref,
            batch_id=batch_id,
        )

    async def submit_goal(
        self,
        workspace: WorkspaceRecord,
        *,
        user_id: int,
        goal_spec: GoalSpec,
        attachments: Sequence[Mapping[str, Any]] = (),
    ) -> SubmitResult:
        """Enqueue a ``/goal`` run for ``workspace``."""
        return await self._enqueue_work(
            workspace,
            user_id=user_id,
            text=goal_spec.objective,
            attachments=attachments,
            kind="goal",
            goal_spec=goal_spec,
            source_ref=None,
            batch_id=None,
        )

    async def _enqueue_work(
        self,
        workspace: WorkspaceRecord,
        *,
        user_id: int,
        text: str,
        attachments: Sequence[Mapping[str, Any]],
        kind: str,
        goal_spec: GoalSpec | None,
        source_ref: str | None,
        batch_id: int | None,
    ) -> SubmitResult:
        engine = self.registry.require(workspace.engine)
        model_val = workspace.model or "default"
        effort_val = workspace.effort or "medium"
        plan_val = workspace.plan_effort or effort_val
        settings = ChatSettingsRecord(
            model=model_val,
            reasoning_effort=effort_val,
            plan_reasoning_effort=plan_val,
            active_engine=engine.engine_id,
            claude_model=model_val,
            claude_effort=effort_val,
        )
        endpoint_ref = (
            self.credentials.current_ref(engine.engine_id) if self.credentials is not None else None
        )
        prompt_ref = self._prompt_provider(engine.engine_id)[1] if self._prompt_provider else ""
        raw_attachments = [
            {str(k): str(v) for k, v in item.items() if v is not None} for item in attachments
        ]
        thread_key = workspace.session_id or f"pending:{workspace.workspace_key}"
        queued_behind = self.is_workspace_inflight(workspace.workspace_key)
        await self.storage.sessions.aensure_chat(int(user_id), workspace.chat_id, settings)
        task_id, position, thread_number = await self.storage.tasks.aenqueue(
            int(user_id),
            workspace.chat_id,
            thread_key,
            text,
            raw_attachments,
            settings=settings,
            engine=engine.engine_id,
            session_id=workspace.session_id,
            endpoint_ref=endpoint_ref or None,
            codex_prompt_ref=prompt_ref or None,
            cwd=workspace.cwd,
            kind=kind,
            source_ref=source_ref,
            batch_id=batch_id,
            workspace_key=workspace.workspace_key,
            topic_id=workspace.topic_id,
            goal_spec_json=json.dumps(asdict(goal_spec)) if goal_spec is not None else None,
        )
        self.ensure_worker(workspace.workspace_key)
        return SubmitResult(
            task_id=task_id,
            queue_position=position,
            thread_task_number=thread_number,
            workspace_key=workspace.workspace_key,
            queued_behind_active=queued_behind,
        )

    def _prune_fallbacks(self) -> None:
        now = time.monotonic()
        for tok in [token for token, entry in self._steer_fallbacks.items() if entry.expires_at <= now]:
            self._steer_fallbacks.pop(tok, None)

    async def steer(
        self,
        workspace_key: str,
        instruction: str,
        attachments: Sequence[AttachmentRef] = (),
        *,
        user_id: int | None = None,
    ) -> SteerDispatchResult:
        """Inject a mid-turn instruction or stash a fallback token on UNSUPPORTED/FAILED."""
        self._prune_fallbacks()
        run = self._active_runs.get(workspace_key)
        if run is None:
            return SteerDispatchResult(
                outcome=SteerOutcome.NO_ACTIVE_TURN,
                detail=t("runtime.not_running"),
                workspace_key=workspace_key,
            )
        config = self.workspace_manager.config
        if ((user_id is not None and user_id != config.allowed_user_id)
                or (run.chat_id != config.allowed_chat_id and not self.workspace_manager.is_group_authorized(run.chat_id))):
            return SteerDispatchResult(outcome=SteerOutcome.FAILED, detail=t("runtime.revoked"), workspace_key=workspace_key)
        if config.workspace_root is not None:
            for attachment in attachments:
                checked_upload(Path(attachment.path), config.upload_dir, run.chat_id, config.max_upload_bytes)
        engine = self.registry.require(run.engine_id)
        result = await engine.steer(
            SteerRequest(
                workspace_key=workspace_key,
                session_id=run.session_id,
                instruction=instruction,
                turn_id=run.turn_id,
                attachments=tuple(attachments),
            )
        )
        safe_detail = self.sanitizer.sanitize(result.detail)
        if result.outcome in {SteerOutcome.UNSUPPORTED, SteerOutcome.FAILED}:
            token = uuid.uuid4().hex[:12]
            now = time.monotonic()
            self._steer_fallbacks[token] = SteerFallbackEntry(
                token=token,
                workspace_key=workspace_key,
                chat_id=run.chat_id,
                topic_id=run.topic_id,
                user_id=(
                    user_id
                    if user_id is not None
                    else self.workspace_manager.config.allowed_user_id
                ),
                instruction=instruction,
                attachments=tuple(attachments),
                created_at=now,
                expires_at=now + self._fallback_ttl_seconds,
                task_id=run.task_id, cwd=run.cwd, engine_id=run.engine_id,
            )
            return SteerDispatchResult(
                outcome=result.outcome,
                detail=safe_detail,
                workspace_key=workspace_key,
                session_id=result.session_id or run.session_id,
                turn_id=result.turn_id or run.turn_id,
                fallback_token=token,
                can_queue=result.can_queue,
                can_interrupt_and_rerun=result.can_interrupt_and_rerun,
            )
        return SteerDispatchResult(
            outcome=result.outcome,
            detail=safe_detail,
            workspace_key=workspace_key,
            session_id=result.session_id or run.session_id,
            turn_id=result.turn_id or run.turn_id,
        )

    async def apply_steer_fallback(
        self,
        token: str,
        action: Literal["queue", "rerun"],
        *,
        user_id: int | None = None,
        chat_id: int | None = None,
        workspace_key: str | None = None,
    ) -> FallbackApplyResult:
        """Apply a pending steer fallback as either ``queue`` or ``rerun``."""
        self._prune_fallbacks()
        entry = self._steer_fallbacks.get(token)
        if entry is None:
            return FallbackApplyResult(
                applied=False, action=action, detail=t("runtime.expired")
            )
        if (chat_id is not None and entry.chat_id != int(chat_id)) or (
            workspace_key is not None and entry.workspace_key != workspace_key
        ):
            return FallbackApplyResult(
                applied=False, action=action, detail=t("runtime.invalid_steer")
            )
        if user_id is not None and entry.user_id != user_id:
            return FallbackApplyResult(applied=False, action=action, detail=t("runtime.invalid_steer"))
        self._steer_fallbacks.pop(token, None)
        workspace = self.workspace_manager.get_workspace(entry.workspace_key)
        if workspace is None:
            return FallbackApplyResult(applied=False, action=action, detail=t("runtime.no_workspace"))
        live = self.active_run(entry.workspace_key)
        if (workspace.cwd != entry.cwd or workspace.engine != entry.engine_id
                or (action == "rerun" and (live is None or live.task_id != entry.task_id))):
            return FallbackApplyResult(applied=False, action=action, detail=t("runtime.expired"))
        effective_user = user_id if user_id is not None else entry.user_id
        raw_attachments = attachments_to_raw(entry.attachments)
        if action == "rerun":
            await self.stop_workspace(entry.workspace_key)
            submitted = await self.submit_task(
                workspace, user_id=effective_user, text=entry.instruction, attachments=raw_attachments
            )
            return FallbackApplyResult(
                applied=True,
                action="rerun",
                detail=t("runtime.restart_steer", number=submitted.task_id),
                task_id=submitted.task_id,
                queue_position=submitted.queue_position,
            )
        submitted = await self.submit_task(
            workspace, user_id=effective_user, text=entry.instruction, attachments=raw_attachments
        )
        return FallbackApplyResult(
            applied=True,
            action="queue",
            detail=t("runtime.queue_steer", position=submitted.queue_position, number=submitted.task_id),
            task_id=submitted.task_id,
            queue_position=submitted.queue_position,
        )

    async def stop_workspace(self, workspace_key: str) -> bool:
        """Gracefully interrupt the active task or goal in ``workspace_key``."""
        run = self._active_runs.get(workspace_key)
        if run is None:
            return False
        run.stop_requested = True
        await self.storage.tasks.aset_stopping(run.task_id)
        engine = self.registry.require(run.engine_id)
        await engine.interrupt(workspace_key, session_id=run.session_id, turn_id=run.turn_id)
        return True

    async def stop_task(self, task_id: int) -> bool:
        """Gracefully interrupt the active run matching ``task_id``."""
        tid = int(task_id)
        for run in list(self._active_runs.values()):
            if run.task_id == tid:
                return await self.stop_workspace(run.workspace_key)
        return False

    async def request_compact(self, workspace_key: str) -> CompactDispatchResult:
        """Compact immediately when idle, or defer until the active turn completes."""
        if self.is_workspace_inflight(workspace_key):
            self._pending_compacts.add(workspace_key)
            return CompactDispatchResult(
                deferred=True,
                result=None,
                detail=t("runtime.compact_later"),
            )
        workspace = self.workspace_manager.get_workspace(workspace_key)
        if workspace is None or not workspace.session_id:
            return CompactDispatchResult(
                deferred=False, result=None, detail=t("runtime.compact_empty")
            )
        if (workspace.chat_id != self.workspace_manager.config.allowed_chat_id
                and not self.workspace_manager.is_group_authorized(workspace.chat_id)):
            raise ValueError(t("runtime.revoked"))
        engine = self.registry.require(workspace.engine)
        cwd = self.workspace_manager.checked_directory(workspace.cwd, workspace=workspace)
        activity = acquire_activity(self.storage.db.path.parent)
        if activity is None:
            raise ValueError(t("update.maintenance"))
        with activity:
            res = await engine.compact(workspace.session_id, cwd=cwd)
            await self._record_compaction(workspace_key, engine.engine_id, workspace.session_id, res)
        return CompactDispatchResult(
            deferred=False, result=res, detail=self.sanitizer.sanitize(res.detail)
        )

    async def _send_text(self, chat_id: int, text: str, topic_id: int | None = None) -> None:
        safe = self.sanitizer.sanitize(text)
        kwargs = thread_kwargs(self.telegram.send, topic_id)
        for part in split_text(safe):
            if (chat_id != self.workspace_manager.config.allowed_chat_id
                    and not self.workspace_manager.is_group_authorized(chat_id)):
                return
            await self.telegram.send(chat_id, part, **kwargs)

    async def _run_deferred_compact(
        self, workspace_key: str, chat_id: int, topic_id: int | None
    ) -> None:
        try:
            dispatch = await self.request_compact(workspace_key)
            with contextlib.suppress(Exception):
                await self._send_text(chat_id, t("runtime.compact", detail=dispatch.detail), topic_id)
        except Exception as exc:
            with contextlib.suppress(Exception):
                await self._send_text(
                    chat_id,
                    t("runtime.compact_error", error=humanize_error(exc, self.sanitizer)),
                    topic_id,
                )

    async def _workspace_worker(self, workspace_key: str) -> None:
        await run_workspace_worker(
            self,
            workspace_key=workspace_key,
            running_task_cls=RunningTask,
            logger=logger,
        )


__all__ = [
    "CompactDispatchResult",
    "FallbackApplyResult",
    "RunningTask",
    "SteerDispatchResult",
    "SteerFallbackEntry",
    "SubmitResult",
    "TaskScheduler",
]
