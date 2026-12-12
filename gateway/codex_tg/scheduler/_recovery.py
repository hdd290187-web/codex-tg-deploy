"""Recover durable tasks and replies without replaying an uncertain turn."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..engine.protocol import GoalSpec
from ..storage import WorkspaceRecord
from ..storage.tasks import decode_task_attachments
from ._types import SubmitResult

if TYPE_CHECKING:
    from .task_scheduler import TaskScheduler

LOG = logging.getLogger(__name__)


def goal_from_task(task: dict[str, Any]) -> GoalSpec | None:
    if task["kind"] != "goal":
        return None
    if not task.get("goal_spec_json"):
        raise ValueError("缺少 Goal 执行限制，请使用 /goal 重新提交。")
    return GoalSpec(**json.loads(task["goal_spec_json"]))


def authorized_task(scheduler: TaskScheduler, task: dict[str, Any]) -> bool:
    manager = scheduler.workspace_manager
    chat_id = int(task["chat_id"])
    if int(task["user_id"]) != manager.config.allowed_user_id:
        return False
    if chat_id == manager.config.allowed_chat_id:
        return task["topic_id"] is None
    return manager.is_group_authorized(chat_id)


async def retry_task(
    scheduler: TaskScheduler, workspace: WorkspaceRecord, task_id: int, user_id: int
) -> SubmitResult:
    row = await scheduler.storage.tasks.atask(task_id, workspace.chat_id)
    if (
        not row
        or row["user_id"] != user_id
        or row["workspace_key"] != workspace.workspace_key
        or row["topic_id"] != workspace.topic_id
        or not authorized_task(scheduler, row)
    ):
        raise ValueError("当前工作区没有该任务。")
    if row["status"] not in {"INTERRUPTED", "ERROR"}:
        raise ValueError("只能手动重试失败或中断的任务，已完成的任务不会重复执行。")
    if row["cwd"] != workspace.cwd or row["engine"] != workspace.engine:
        raise ValueError("工作目录或引擎已更改，请切回原目录和引擎再重试。")
    attachments = decode_task_attachments(row["attachments_json"])
    if any(not Path(a["path"]).is_file() for a in attachments):
        raise ValueError("原附件已不可用，请重新上传并提交任务。")
    # Source references are deduplicated inside the same transaction as enqueue.
    return await scheduler._enqueue_work(
        workspace, user_id=user_id, text=row["text"], attachments=attachments,
        kind=row["kind"], goal_spec=goal_from_task(row), source_ref=f"retry:{task_id}", batch_id=None,
    )


def retry_hint(task_id: int) -> str:
    return f"部分操作可能已执行。核对后如需重试，请发送 /retry {task_id}。"


async def deliver_reply(scheduler: TaskScheduler, task: dict[str, Any], text: str) -> bool:
    """Check the original recipient again after execution, including during recovery."""
    store = scheduler.storage.tasks
    tid = int(task["id"])
    if not authorized_task(scheduler, task):
        await store.aacknowledge_reply(tid)
        await store.aadd_event("REPLY_BLOCKED", "Original recipient is no longer authorized", tid)
        return False
    await scheduler._send_text(task["chat_id"], text, task["topic_id"])
    await store.aacknowledge_reply(tid)
    return True


async def drain_replies(scheduler: TaskScheduler) -> int:
    """Deliver committed results, never run tools. Skip the runner's live delivery."""
    store = scheduler.storage.tasks
    after_id = 0
    sent = 0
    while not scheduler.stop_event.is_set():
        # A live worker can acknowledge its reply while we send an earlier row from this page.
        live_ids = {tid for tid, _ in scheduler._inflight_tasks.values()}
        rows = await store.db.run(store.pending_replies, after_id=after_id)
        if not rows:
            break
        for row in rows:
            tid = after_id = int(row["id"])
            if tid in live_ids:
                continue
            if row["status"] == "DONE":
                text = f"任务 #{tid} 已完成，补发结果：\n{row['final_response']}"
            else:
                reason = "已中断" if row["status"] == "INTERRUPTED" else f"失败：{row['error']}"
                text = f"任务 #{tid} {reason}，未自动重试。\n{retry_hint(tid)}"
            try:
                if await deliver_reply(scheduler, row, text):
                    sent += 1
            except Exception as exc:
                LOG.warning("Task %s reply deferred: %s", tid, type(exc).__name__)
    return sent


async def monitor_recovery(scheduler: TaskScheduler) -> None:
    while not scheduler.stop_event.is_set():
        try:
            await scheduler.start_pending_workers()
            await drain_replies(scheduler)
        except Exception:
            LOG.exception("Queue recovery pass failed")
        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(scheduler.stop_event.wait(), timeout=30.0)
