"""Per-workspace concurrent task scheduler with live steer, fallback, compact, and goals."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from ..credentials import Credentials
from ..engine.protocol import (
    AttachmentRef,
    CompactResult,
    EngineId,
    GoalSpec,
    SteerOutcome,
    SteerRequest,
    TokenUsage,
)
from ..engine.registry import EngineRegistry
from ..operations import DeliveryService
from ..storage import ChatSettingsRecord, UnifiedStorage, WorkspaceRecord
from ..ui.formatters import Sanitizer, humanize_error
from ..ui.progress_board import ProgressBoard
from ..workspace.manager import WorkspaceManager
from ._runner import attachments_to_raw, execute_scheduled_task, thread_kwargs

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RunningTask:
    """In-flight task execution state tracked per workspace."""

    task_id: int
    workspace_key: str
    chat_id: int
    topic_id: int | None
    engine_id: EngineId
    session_id: str
    cwd: str
    kind: str
    prompt: str
    model: str | None
    effort: str | None
    attachments: tuple[AttachmentRef, ...]
    board: ProgressBoard
    started_at: float
    goal_spec: GoalSpec | None = None
    turn_id: str | None = None
    stop_requested: bool = False
    done_event: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True, slots=True)
class SteerFallbackEntry:
    """Short-lived pending steer instruction offered for queue or interrupt-and-rerun."""

    token: str
    workspace_key: str
    chat_id: int
    topic_id: int | None
    user_id: int
    instruction: str
    attachments: tuple[AttachmentRef, ...]
    created_at: float
    expires_at: float


@dataclass(frozen=True, slots=True)
class SteerDispatchResult:
    """Result returned by :meth:`TaskScheduler.steer`."""

    outcome: SteerOutcome
    detail: str
    workspace_key: str
    session_id: str | None = None
    turn_id: str | None = None
    fallback_token: str | None = None
    can_queue: bool = False
    can_interrupt_and_rerun: bool = False


@dataclass(frozen=True, slots=True)
class SubmitResult:
    """Structured enqueue confirmation for tasks and goals."""

    task_id: int
    queue_position: int
    thread_task_number: int
    workspace_key: str
    queued_behind_active: bool


@dataclass(frozen=True, slots=True)
class CompactDispatchResult:
    """Result returned by :meth:`TaskScheduler.request_compact`."""

    deferred: bool
    result: CompactResult | None
    detail: str


@dataclass(frozen=True, slots=True)
class FallbackApplyResult:
    """Result returned by :meth:`TaskScheduler.apply_steer_fallback`."""

    applied: bool
    action: Literal["queue", "rerun"]
    detail: str
    task_id: int | None = None
    queue_position: int | None = None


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
        board_min_edit_interval: float = 1.5,
        board_clock: Callable[[], float] | None = None,
        board_sleeper: Callable[[float], Awaitable[None]] | None = None,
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
        self._board_clock = board_clock
        self._board_sleeper = board_sleeper
        self._fallback_ttl_seconds = max(30.0, float(fallback_ttl_seconds))
        self._worker_idle_timeout = max(0.05, float(worker_idle_timeout))
        self._max_detail_history = max(8, int(max_detail_history))

        self._workers: dict[str, asyncio.Task[None]] = {}
        self._worker_events: dict[str, asyncio.Event] = {}
        self._inflight_tasks: dict[str, tuple[int, str]] = {}
        self._active_runs: dict[str, RunningTask] = {}
        self._card_to_workspace: dict[tuple[int, int], str] = {}
        self._latest_usage: dict[tuple[str, str], TokenUsage] = {}
        self._pending_compacts: set[str] = set()
        self._steer_fallbacks: dict[str, SteerFallbackEntry] = {}
        self._task_details: OrderedDict[int, str] = OrderedDict()
        self._goal_specs: dict[int, GoalSpec] = {}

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
        """Return latest context TokenUsage for ``(workspace_key, engine_id)``."""
        ws = self.workspace_manager.get_workspace(workspace_key)
        resolved_engine = engine_id or (ws.engine if ws is not None else None)
        if resolved_engine is None:
            return None
        cached = self._latest_usage.get((workspace_key, resolved_engine))
        if cached is not None:
            return cached
        if ws is not None and ws.session_id:
            engine = self.registry.get(resolved_engine)
            usage_fn = getattr(engine, "latest_usage", None) if engine is not None else None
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

    def _record_usage(self, workspace_key: str, engine_id: str, usage: TokenUsage) -> None:
        self._latest_usage[(workspace_key, engine_id)] = usage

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
        queued = await self.storage.tasks.aqueued_tasks(limit=200)
        keys = {str(row["workspace_key"]) for row in queued if row.get("workspace_key")}
        for ws_key in sorted(keys):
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
        )
        if goal_spec is not None:
            self._goal_specs[task_id] = goal_spec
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
        for tok in [t for t, entry in self._steer_fallbacks.items() if entry.expires_at <= now]:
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
                detail="当前工作区没有正在执行的任务。",
                workspace_key=workspace_key,
            )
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
                applied=False, action=action, detail="该引导操作已过期或已处理，请重新发送。"
            )
        if (chat_id is not None and entry.chat_id != int(chat_id)) or (
            workspace_key is not None and entry.workspace_key != workspace_key
        ):
            return FallbackApplyResult(
                applied=False, action=action, detail="该引导操作不属于当前工作区，已拒绝执行。"
            )
        self._steer_fallbacks.pop(token, None)
        workspace = self.workspace_manager.get_workspace(entry.workspace_key)
        if workspace is None:
            return FallbackApplyResult(applied=False, action=action, detail="目标工作区不存在。")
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
                detail=f"已中断当前任务并提交重跑（任务 #{submitted.task_id}）。",
                task_id=submitted.task_id,
                queue_position=submitted.queue_position,
            )
        submitted = await self.submit_task(
            workspace, user_id=effective_user, text=entry.instruction, attachments=raw_attachments
        )
        return FallbackApplyResult(
            applied=True,
            action="queue",
            detail=f"已加入工作区队列（第 {submitted.queue_position} 位，任务 #{submitted.task_id}）。",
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
                detail="当前工作区正在执行任务，已登记待压缩标记，本轮结束后将自动执行压缩。",
            )
        workspace = self.workspace_manager.get_workspace(workspace_key)
        if workspace is None or not workspace.session_id:
            return CompactDispatchResult(
                deferred=False, result=None, detail="当前工作区尚无活跃会话，无需压缩。"
            )
        engine = self.registry.require(workspace.engine)
        res = await engine.compact(workspace.session_id, cwd=workspace.cwd)
        if res.usage is not None:
            self._record_usage(workspace_key, engine.engine_id, res.usage)
        return CompactDispatchResult(
            deferred=False, result=res, detail=self.sanitizer.sanitize(res.detail)
        )

    async def _send_text(self, chat_id: int, text: str, topic_id: int | None = None) -> None:
        safe = self.sanitizer.sanitize(text)
        kwargs = thread_kwargs(self.telegram.send, topic_id)
        await self.telegram.send(chat_id, safe, **kwargs)

    async def _run_deferred_compact(
        self, workspace_key: str, chat_id: int, topic_id: int | None
    ) -> None:
        try:
            dispatch = await self.request_compact(workspace_key)
            with contextlib.suppress(Exception):
                await self._send_text(chat_id, f"🗜️ 延迟上下文压缩结果：{dispatch.detail}", topic_id)
        except Exception as exc:
            with contextlib.suppress(Exception):
                await self._send_text(
                    chat_id,
                    f"🗜️ 延迟上下文压缩失败：{humanize_error(exc, self.sanitizer)}",
                    topic_id,
                )

    async def _workspace_worker(self, workspace_key: str) -> None:
        event = self._worker_events.setdefault(workspace_key, asyncio.Event())
        try:
            while not self.stop_event.is_set():
                if self.delivery_service is not None and self.delivery_service.updating():
                    with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                        await asyncio.wait_for(self.stop_event.wait(), 1.0)
                    continue

                task = await self.storage.tasks.aclaim_next(workspace_key=workspace_key)
                if task is None:
                    event.clear()
                    if await self.storage.tasks.aqueue_count(workspace_key=workspace_key) > 0:
                        continue
                    try:
                        await asyncio.wait_for(event.wait(), timeout=self._worker_idle_timeout)
                    except (asyncio.TimeoutError, TimeoutError):
                        if (
                            not self.is_workspace_inflight(workspace_key)
                            and workspace_key not in self._pending_compacts
                            and await self.storage.tasks.aqueue_count(workspace_key=workspace_key) == 0
                        ):
                            return
                    continue

                tid = int(task["id"])
                ws_engine = str(task.get("engine") or "")
                if not ws_engine:
                    ws_rec = self.workspace_manager.get_workspace(workspace_key)
                    ws_engine = ws_rec.engine if ws_rec is not None else ""
                self._inflight_tasks[workspace_key] = (tid, ws_engine)
                try:
                    await execute_scheduled_task(
                        scheduler=self,
                        running_task_cls=RunningTask,
                        workspace_key=workspace_key,
                        task=task,
                        goal_spec=self._goal_specs.pop(tid, None),
                        send_text=self._send_text,
                        record_usage=self._record_usage,
                        record_detail=self._record_detail,
                    )
                finally:
                    self._inflight_tasks.pop(workspace_key, None)
                if workspace_key in self._pending_compacts:
                    self._pending_compacts.discard(workspace_key)
                    raw_topic = task.get("topic_id")
                    topic_id = int(raw_topic) if raw_topic is not None else None
                    await self._run_deferred_compact(workspace_key, int(task["chat_id"]), topic_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "Workspace worker crashed for %s: %s",
                workspace_key,
                self.sanitizer.sanitize(str(exc) or type(exc).__name__),
            )
        finally:
            if self._workers.get(workspace_key) is asyncio.current_task():
                self._workers.pop(workspace_key, None)


__all__ = [
    "CompactDispatchResult",
    "FallbackApplyResult",
    "RunningTask",
    "SteerDispatchResult",
    "SteerFallbackEntry",
    "SubmitResult",
    "TaskScheduler",
]
