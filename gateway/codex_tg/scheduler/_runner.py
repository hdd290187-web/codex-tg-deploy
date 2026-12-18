"""Per-task execution runner helper composed by :class:`TaskScheduler`."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from ..activity import acquire_activity
from ..boundaries import checked_upload
from ..credentials import endpoint_ready
from ..engine.protocol import (
    AgentEvent,
    AttachmentRef,
    CompactEvent,
    EngineId,
    TokenUsage,
    TurnRequest,
    TurnResult,
    TurnStatus,
    UsageEvent,
)
from ..i18n import t, workspace_scope
from ..storage import WorkspaceRecord
from ..ui.formatters import humanize_error
from ..ui.progress_board import ProgressBoard
from ._recovery import authorized_task, deliver_reply, goal_from_task, retry_hint


def attachments_from_raw(raw: Sequence[Mapping[str, Any]]) -> tuple[AttachmentRef, ...]:
    refs: list[AttachmentRef] = []
    for item in raw:
        path = str(item.get("path") or "").strip()
        if not path:
            continue
        filename = str(item.get("filename") or item.get("name") or path.rsplit("/", 1)[-1])
        mime_type = str(item["mime_type"]) if item.get("mime_type") else None
        raw_size = item.get("size_bytes") if item.get("size_bytes") is not None else item.get("size")
        size_bytes = int(raw_size) if raw_size is not None else None
        caption = str(item["caption"]) if item.get("caption") else None
        refs.append(
            AttachmentRef(
                path=path,
                filename=filename,
                mime_type=mime_type,
                size_bytes=size_bytes,
                caption=caption,
            )
        )
    return tuple(refs)


def attachments_to_raw(refs: Sequence[AttachmentRef]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for ref in refs:
        row: dict[str, str] = {"path": ref.path, "name": ref.filename}
        if ref.mime_type:
            row["mime_type"] = ref.mime_type
        if ref.caption:
            row["caption"] = ref.caption
        rows.append(row)
    return rows


def _accepts_kwarg(fn: Any, kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg_name:
            return True
    return False


def thread_kwargs(fn: Any, topic_id: int | None) -> dict[str, Any]:
    if topic_id is None or int(topic_id) == 0:
        return {}
    if _accepts_kwarg(fn, "message_thread_id"):
        return {"message_thread_id": int(topic_id)}
    return {}


async def execute_scheduled_task(
    *,
    scheduler: Any,
    running_task_cls: type[Any],
    workspace_key: str,
    task: dict[str, Any],
    record_usage: Callable[[str, str, str, TokenUsage], None],
    record_detail: Callable[[int, str], None],
) -> None:
    """Execute one claimed task or goal end-to-end with ProgressBoard and delivery hooks."""
    task_id = int(task["id"])
    chat_id = int(task["chat_id"])
    raw_topic = task.get("topic_id")
    topic_id = int(raw_topic) if raw_topic is not None else None
    chat_type = "supergroup" if topic_id is not None else "private"
    workspace = scheduler.workspace_manager.get_workspace(
        workspace_key
    ) or scheduler.workspace_manager.resolve_workspace(chat_id, topic_id, chat_type=chat_type)

    engine_id = cast(EngineId, str(task.get("engine") or workspace.engine))
    engine = scheduler.registry.require(engine_id)
    display_number = int(task.get("thread_task_number") or task_id)
    kind = str(task.get("kind") or "task")
    model = str(task.get("model") or workspace.model or "") or None
    effort = str(task.get("effort") or workspace.effort or "") or None
    raw_cwd = str(task.get("cwd") or workspace.cwd or "/")
    unsupported_budget = False

    async def _alert(alert_text: str) -> None:
        if authorized_task(scheduler, task):
            await scheduler._send_text(chat_id, alert_text, topic_id)

    def _log_event(ev_kind: str, summary: str) -> None:
        with contextlib.suppress(Exception):
            scheduler.storage.tasks.add_event(ev_kind, summary, task_id)

    board = ProgressBoard(
        scheduler.telegram,
        chat_id=chat_id,
        task_id=task_id,
        engine_name=engine.capabilities.display_name,
        workspace_label=workspace_key,
        cwd=raw_cwd,
        model=model or "",
        effort=effort or "",
        topic_id=topic_id,
        display_number=display_number,
        sanitizer=scheduler.sanitizer,
        min_edit_interval=scheduler._board_min_edit_interval,
        clock=scheduler._board_clock,
        sleeper=scheduler._board_sleeper,
        can_deliver=lambda: authorized_task(scheduler, task),
        alert_callback=_alert,
        on_event_logged=_log_event,
        edit_gate=scheduler.edit_gate_registry.get_gate(chat_id),
        heartbeat_interval=scheduler._board_heartbeat_interval,
        heartbeat_sleeper=scheduler._board_heartbeat_sleeper,
    )

    card_msg_id: int | None = None
    running: Any = None
    committed = False
    try:
        # A goal admitted by an older version may predate the chat-side check.
        # Reject it before loading a provider, creating a session or starting a turn.
        resolved_goal = goal_from_task(task)
        if resolved_goal and resolved_goal.max_budget_usd is not None and engine_id != "claude":
            unsupported_budget = True
            raise ValueError(t("goal.codex_usd"))
        cwd = scheduler.workspace_manager.checked_directory(raw_cwd, workspace=workspace)
        policy = scheduler.workspace_manager.config
        if policy.workspace_root is not None:
            for attachment in task.get("attachments") or ():
                checked_upload(Path(attachment["path"]), policy.upload_dir, chat_id, policy.max_upload_bytes)
        board.cwd = cwd
        card_msg_id = await board.start(t("runtime.preparing"))

        dev_instructions: str | None = None
        if scheduler._prompt_provider is not None:
            prompt_ref = str(task.get("codex_prompt_ref") or "").strip()
            if prompt_ref and _accepts_kwarg(scheduler._prompt_provider, "revision"):
                dev_instructions, _ = scheduler._prompt_provider(engine_id, revision=prompt_ref)
            else:
                dev_instructions, _ = scheduler._prompt_provider(engine_id)

        endpoint_meta: dict[str, Any] = {}
        if scheduler.credentials is not None:
            endpoint = scheduler.credentials.get(engine_id, task.get("endpoint_ref"))
            if task.get("endpoint_ref") and not endpoint_ready(endpoint):
                raise ValueError(t("runtime.missing_revision"))
            if endpoint_ready(endpoint):
                endpoint_meta["endpoint"] = endpoint
                await scheduler.reserve_endpoint(engine_id, task_id, endpoint)

        explicit_session_id = str(task["session_id"]).strip() if task.get("session_id") else None
        resolved_session_id = (
            explicit_session_id
            if explicit_session_id
            else scheduler.workspace_manager.resolve_session_for_context(workspace, engine_id, cwd)
        )
        task_ws = WorkspaceRecord(
            workspace_key=workspace.workspace_key,
            chat_id=workspace.chat_id,
            topic_id=workspace.topic_id,
            mode=workspace.mode,
            cwd=cwd,
            engine=engine_id,
            model=model,
            effort=effort,
            plan_effort=workspace.plan_effort,
            session_id=resolved_session_id,
            metadata=dict(workspace.metadata),
        )

        _, session_handle = await scheduler.workspace_manager.ensure_session(
            task_ws,
            scheduler.registry,
            developer_instructions=dev_instructions,
        )
        task_ws = WorkspaceRecord(
            workspace_key=task_ws.workspace_key,
            chat_id=task_ws.chat_id,
            topic_id=task_ws.topic_id,
            mode=task_ws.mode,
            cwd=task_ws.cwd,
            engine=task_ws.engine,
            model=task_ws.model,
            effort=task_ws.effort,
            plan_effort=task_ws.plan_effort,
            session_id=session_handle.session_id,
            metadata=dict(task_ws.metadata),
        )
        attachments = attachments_from_raw(task.get("attachments") or ())
        running = running_task_cls(
            task_id=task_id,
            workspace_key=workspace_key,
            chat_id=chat_id,
            topic_id=topic_id,
            engine_id=engine_id,
            session_id=session_handle.session_id,
            cwd=cwd,
            kind=kind,
            prompt=str(task["text"]),
            model=model,
            effort=effort,
            attachments=attachments,
            board=board,
            started_at=time.monotonic(),
            goal_spec=resolved_goal,
        )
        scheduler._active_runs[workspace_key] = running
        scheduler._card_to_workspace[(chat_id, card_msg_id)] = workspace_key
        if scheduler.delivery_service is not None:
            scheduler.delivery_service.register_active_task(
                task_id,
                engine=engine_id,
                chat_id=chat_id,
                workspace_key=workspace_key,
                topic_id=topic_id,
                cwd=cwd,
            )

        turn_request = TurnRequest(
            session=session_handle,
            prompt=str(task["text"]),
            workspace_key=workspace_key,
            model=model,
            effort=effort,
            attachments=attachments,
            goal=resolved_goal,
            developer_instructions=dev_instructions,
            metadata={"chat_id": chat_id, "topic_id": topic_id, "task_id": task_id, **endpoint_meta},
        )

        async def _on_event(event: AgentEvent) -> None:
            ev_turn = getattr(event, "turn_id", None)
            if isinstance(ev_turn, str) and ev_turn:
                running.turn_id = ev_turn
            if isinstance(event, UsageEvent) and not event.is_cumulative:
                record_usage(workspace_key, engine_id, event.session_id or session_handle.session_id, event.usage)
            if isinstance(event, CompactEvent):
                await scheduler._record_compaction(workspace_key, engine_id, session_handle.session_id, event)
            await board.handle_event(event)

        await board.set_status(t("runtime.waiting"))
        # Session initialization and sending the progress card can both yield to
        # a revocation. Check again immediately before dispatching any user work.
        if not authorized_task(scheduler, task):
            await scheduler.storage.tasks.afail(task_id, t("runtime.revoked"), interrupted=True)
            await scheduler.storage.tasks.aacknowledge_reply(task_id)
            return
        scheduler.workspace_manager.checked_directory(cwd, workspace=workspace)
        result: TurnResult = (
            await engine.run_goal(turn_request, on_event=_on_event)
            if kind == "goal"
            else await engine.run_turn(turn_request, on_event=_on_event)
        )
        context_usage = result.context_usage or (result.usage if engine_id == "codex" else None)
        if context_usage is not None:
            record_usage(workspace_key, engine_id, result.session_id or session_handle.session_id, context_usage)
        if result.session_id and result.session_id != task_ws.session_id:
            scheduler.workspace_manager.persist_session_id(task_ws, result.session_id)

        record_detail(task_id, board.render_detail())
        if result.status == TurnStatus.INTERRUPTED:
            await scheduler.storage.tasks.afail(task_id, "Interrupted by user", interrupted=True)
            committed = True
            await scheduler.storage.tasks.aadd_event("INTERRUPTED", "Task interrupted", task_id)
            await board.finish(status=TurnStatus.INTERRUPTED, summary=t("runtime.task_interrupted"))
            await scheduler.storage.tasks.aacknowledge_reply(task_id)
        elif result.status == TurnStatus.FAILED:
            err_msg = humanize_error(result.error or t("runtime.execution_failed"), scheduler.sanitizer)
            await scheduler.storage.tasks.afail(task_id, err_msg)
            committed = True
            await scheduler.storage.tasks.aadd_event("ERROR", err_msg[:300], task_id)
            await board.finish(status=TurnStatus.FAILED, summary=err_msg)
            await deliver_reply(
                scheduler, task,
                t("runtime.task_error", engine=engine.capabilities.display_name, number=display_number, error=err_msg, hint=retry_hint(task_id)),
            )
        else:
            reply = scheduler.sanitizer.sanitize(result.final_text or t("runtime.complete"))
            await scheduler.storage.tasks.acomplete(task_id, reply)
            committed = True
            await scheduler.storage.tasks.aadd_event("DONE", "Task completed", task_id)
            if scheduler.delivery_service is not None:
                scheduler.delivery_service.notify_delivery_available()
            await board.finish(status=TurnStatus.COMPLETED, summary=t("runtime.execution_done"))
            await deliver_reply(scheduler, task, reply)
    except Exception as exc:
        if committed:
            _log_event("REPLY_PENDING", "Terminal response deferred")
            return
        err_msg = humanize_error(exc, scheduler.sanitizer)
        await scheduler.storage.tasks.afail(task_id, err_msg)
        await scheduler.storage.tasks.aadd_event("ERROR", err_msg[:300], task_id)
        record_detail(task_id, board.render_detail())
        with contextlib.suppress(Exception):
            await board.finish(status=TurnStatus.FAILED, summary=err_msg)
        with contextlib.suppress(Exception):
            await deliver_reply(
                scheduler, task,
                t("runtime.task_error", engine=engine.capabilities.display_name, number=display_number, error=err_msg,
                  hint="" if unsupported_budget else retry_hint(task_id)),
            )
    finally:
        await board.close()
        if scheduler.delivery_service is not None:
            scheduler.delivery_service.unregister_active_task(task_id)
        if card_msg_id is not None:
            scheduler._card_to_workspace.pop((chat_id, card_msg_id), None)
        if running is not None:
            if scheduler._active_runs.get(workspace_key) is running:
                scheduler._active_runs.pop(workspace_key, None)
            running.done_event.set()
        await scheduler.release_endpoint(engine_id, task_id)


async def run_workspace_worker(
    scheduler: Any,
    *,
    workspace_key: str,
    running_task_cls: type[Any],
    logger: logging.Logger,
) -> None:
    """Per-workspace queue worker loop owned by :class:`TaskScheduler`."""
    event = scheduler._worker_events.setdefault(workspace_key, asyncio.Event())
    try:
        while not scheduler.stop_event.is_set():
            if scheduler.delivery_service is not None and scheduler.delivery_service.updating():
                with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                    await asyncio.wait_for(scheduler.stop_event.wait(), 1.0)
                continue

            # Keep maintenance out from the instant of claiming through terminal
            # persistence, delivery and any follow-up compaction. Separate shared
            # descriptors allow other Topics to run concurrently.
            activity = acquire_activity(scheduler.storage.db.path.parent)
            if activity is None:
                with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                    await asyncio.wait_for(scheduler.stop_event.wait(), 0.25)
                continue
            with activity:
                task = await scheduler.storage.tasks.aclaim_next(workspace_key=workspace_key)
                if task is not None:
                    await _run_claimed_task(scheduler, workspace_key, running_task_cls, logger, task)
                    continue

            # Never hold the shared lock while waiting on an idle queue.
            event.clear()
            if await scheduler.storage.tasks.aqueue_count(workspace_key=workspace_key) > 0:
                continue
            try:
                await asyncio.wait_for(event.wait(), timeout=scheduler._worker_idle_timeout)
            except (asyncio.TimeoutError, TimeoutError):
                if (
                    not scheduler.is_workspace_inflight(workspace_key)
                    and workspace_key not in scheduler._pending_compacts
                    and await scheduler.storage.tasks.aqueue_count(workspace_key=workspace_key)
                    == 0
                ):
                    return
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error(
            "Workspace worker crashed for %s: %s",
            workspace_key,
            scheduler.sanitizer.sanitize(str(exc) or type(exc).__name__),
        )
    finally:
        if scheduler._workers.get(workspace_key) is asyncio.current_task():
            scheduler._workers.pop(workspace_key, None)


async def _run_claimed_task(
    scheduler: Any, workspace_key: str, running_task_cls: type[Any], logger: logging.Logger,
    task: dict[str, Any],
) -> None:
    tid = int(task["id"])
    ws_engine = str(task.get("engine") or "")
    if not ws_engine:
        ws_rec = scheduler.workspace_manager.get_workspace(workspace_key)
        ws_engine = ws_rec.engine if ws_rec is not None else ""
    scheduler._inflight_tasks[workspace_key] = (tid, ws_engine)
    try:
        with workspace_scope(scheduler.storage, workspace_key):
            if not authorized_task(scheduler, task):
                await scheduler.storage.tasks.afail(tid, t("runtime.revoked"), interrupted=True)
                return
            if not scheduler.registry.get(ws_engine):
                await scheduler.storage.tasks.afail(tid, t("runtime.missing_engine"), interrupted=True)
                return
            await execute_scheduled_task(
                scheduler=scheduler,
                running_task_cls=running_task_cls,
                workspace_key=workspace_key,
                task=task,
                record_usage=scheduler._record_usage,
                record_detail=scheduler._record_detail,
            )
    except Exception as exc:
        # Early setup errors must not strand a RUNNING claim and block the entire lane.
        await scheduler.storage.tasks.afail(tid, humanize_error(exc, scheduler.sanitizer))
        logger.warning("Task %s setup failed: %s", tid, type(exc).__name__)
    finally:
        scheduler._inflight_tasks.pop(workspace_key, None)
    if workspace_key in scheduler._pending_compacts:
        scheduler._pending_compacts.discard(workspace_key)
        raw_topic = task.get("topic_id")
        topic_id = int(raw_topic) if raw_topic is not None else None
        if not authorized_task(scheduler, task):
            return
        with workspace_scope(scheduler.storage, workspace_key):
            await scheduler._run_deferred_compact(workspace_key, int(task["chat_id"]), topic_id)
