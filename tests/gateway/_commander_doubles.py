"""Shared high-fidelity fakes for Gateway v3.0 end-to-end commander and router tests."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from codex_tg.config import Config
from codex_tg.config_defaults import CLAUDE_EFFORT_LEVELS, CODEX_REASONING_EFFORTS
from codex_tg.engine import (
    CompactOutcome,
    CompactResult,
    EngineCapabilities,
    EngineHealth,
    EngineId,
    EventCallback,
    GoalStateEvent,
    GoalStatus,
    PlanStep,
    PlanStepEvent,
    PlanStepStatus,
    SessionHandle,
    SteerOutcome,
    SteerRequest,
    SteerResult,
    SubAgentEvent,
    SubAgentStatus,
    TokenUsage,
    ToolActivityEvent,
    ToolActivityKind,
    ToolActivityStatus,
    TurnCompletedEvent,
    TurnRequest,
    TurnResult,
    TurnStatus,
    UsageEvent,
    dispatch_event,
)
from codex_tg.models import ModelCatalog, ProviderModel
from codex_tg.pre_instructions import sync_agents_md


def make_test_config(
    tmp_path: Path,
    *,
    user_id: int = 1001,
    chat_id: int = 2002,
    release_base_url: str = "https://example.invalid/releases",
) -> Config:
    return Config(
        telegram_token="987654321:" + "FakeTelegramBotTokenAbCdEf12345",
        allowed_user_id=user_id,
        allowed_chat_id=chat_id,
        model="gpt-6.2-sol",
        reasoning_effort="high",
        plan_reasoning_effort="high",
        release_base_url=release_base_url,
        release_public_key_path=tmp_path / "release.pub",
        database_path=tmp_path / "data" / "gateway.db",
        upload_dir=tmp_path / "data" / "uploads",
        log_dir=tmp_path / "logs",
        health_port=0,
        version="3.0.0-test",
        max_upload_bytes=10 * 1024 * 1024,
        upload_retention_days=7,
        claude_model="sonnet",
        claude_effort="high",
        environment_file=tmp_path / "codex-tg.env",
        config_public_key_path=tmp_path / "config.pub",
    )


def make_message(
    text: str = "",
    *,
    user_id: int = 1001,
    language_code: str | None = "zh-CN",
    chat_id: int = 2002,
    chat_type: str = "private",
    chat_title: str = "",
    message_id: int = 1,
    topic_id: int | None = None,
    reply_to_message_id: int | None = None,
    document: dict[str, Any] | None = None,
    photo: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    chat: dict[str, Any] = {"id": chat_id, "type": chat_type}
    if chat_title:
        chat["title"] = chat_title
    msg: dict[str, Any] = {
        "message_id": message_id,
        "from": {"id": user_id, **({"language_code": language_code} if language_code is not None else {})},
        "chat": chat,
    }
    if document is not None:
        msg["document"] = document
        if text:
            msg["caption"] = text
    elif photo is not None:
        msg["photo"] = photo
        if text:
            msg["caption"] = text
    else:
        msg["text"] = text
    if topic_id is not None:
        msg["message_thread_id"] = topic_id
    if reply_to_message_id is not None:
        msg["reply_to_message"] = {"message_id": reply_to_message_id}
    return msg


def make_callback(
    data: str,
    *,
    callback_id: str = "cb-1",
    user_id: int = 1001,
    language_code: str | None = "zh-CN",
    chat_id: int = 2002,
    chat_type: str = "private",
    message_id: int = 500,
    topic_id: int | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": message_id,
        "chat": {"id": chat_id, "type": chat_type},
    }
    if topic_id is not None:
        msg["message_thread_id"] = topic_id
    return {
        "id": callback_id,
        "from": {"id": user_id, **({"language_code": language_code} if language_code is not None else {})},
        "data": data,
        "message": msg,
    }


class FakeTelegram:
    """In-memory Telegram API recorder with topic, keyboard, file, and delete tracking."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.keyboards: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []
        self.deleted: list[tuple[int, int]] = []
        self.documents: list[dict[str, Any]] = []
        self.commands_set: list[list[tuple[str, str]]] = []
        self.download_payloads: dict[str, bytes] = {}
        self.webhook_info: dict[str, Any] = {"url": "", "pending_update_count": 0}
        self.command_languages: list[str] = []
        self.webhook_deleted: bool = False
        self.closed: bool = False
        self._next_mid: int = 100

    def _alloc_mid(self) -> int:
        self._next_mid += 1
        return self._next_mid

    async def get_me(self) -> dict[str, Any]:
        return {"id": 999999, "username": "codex_tg_test_bot"}

    async def get_webhook_info(self) -> dict[str, Any]:
        return dict(self.webhook_info)

    async def delete_webhook(self) -> None:
        self.webhook_deleted = True

    async def set_my_commands(
        self, commands: Sequence[tuple[str, str]] | Sequence[Mapping[str, str]], *, language_code: str = ""
    ) -> None:
        normalized: list[tuple[str, str]] = []
        for entry in commands:
            if isinstance(entry, Mapping):
                normalized.append((str(entry["command"]), str(entry["description"])))
            else:
                normalized.append((str(entry[0]), str(entry[1])))
        self.commands_set.append(normalized)
        self.command_languages.append(language_code)

    async def network_status(self) -> dict[str, str]:
        return {"network": "DIRECT", "state": "正常"}

    async def send(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> list[int]:
        mid = self._alloc_mid()
        self.sent.append(
            {
                "message_id": mid,
                "chat_id": chat_id,
                "text": text,
                "message_thread_id": message_thread_id,
                "reply_to_message_id": reply_to_message_id,
            }
        )
        return [mid]

    async def send_keyboard(
        self,
        chat_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]],
        *,
        message_thread_id: int | None = None,
    ) -> int:
        mid = self._alloc_mid()
        rec = {
            "message_id": mid,
            "chat_id": chat_id,
            "text": text,
            "keyboard": keyboard,
            "message_thread_id": message_thread_id,
        }
        self.keyboards.append(rec)
        return mid

    async def edit(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        raise_on_rate_limit: bool = False,
    ) -> None:
        _ = raise_on_rate_limit
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, "keyboard": None})

    async def edit_keyboard(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]],
        *,
        raise_on_rate_limit: bool = False,
    ) -> None:
        _ = raise_on_rate_limit
        self.edits.append(
            {"chat_id": chat_id, "message_id": message_id, "text": text, "keyboard": keyboard}
        )

    async def answer_callback(
        self, callback_id: str, text: str = "", show_alert: bool = False
    ) -> None:
        self.answers.append({"callback_id": callback_id, "text": text, "show_alert": show_alert})

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        self.deleted.append((chat_id, message_id))

    async def send_document(
        self,
        chat_id: int,
        path: Path,
        caption: str = "",
        *,
        message_thread_id: int | None = None,
    ) -> dict[str, Any]:
        mid = self._alloc_mid()
        content = path.read_bytes() if path.is_file() else b""
        self.documents.append(
            {
                "message_id": mid,
                "chat_id": chat_id,
                "name": path.name,
                "caption": caption,
                "content": content,
                "message_thread_id": message_thread_id,
            }
        )
        return {"message_id": mid, "document": {"file_id": f"file-{mid}"}}

    async def download(self, file_id: str, target: Path, max_bytes: int) -> None:
        _ = max_bytes
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = self.download_payloads.get(file_id, f"downloaded:{file_id}".encode())
        target.write_bytes(payload)

    async def close(self) -> None:
        self.closed = True


class FakeModelCatalog(ModelCatalog):
    """Deterministic ModelCatalog test double avoiding external HTTP calls."""

    def __init__(self, models_by_engine: Mapping[str, Sequence[ProviderModel]] | None = None) -> None:
        super().__init__()
        self.models_by_engine: dict[str, list[ProviderModel]] = {
            k: list(v) for k, v in (models_by_engine or {}).items()
        }
        self.calls: list[tuple[str, bool]] = []

    async def options(
        self, engine: str, endpoint: Mapping[str, Any], *, refresh: bool = False
    ) -> list[ProviderModel]:
        _ = endpoint
        self.calls.append((engine, refresh))
        return list(self.models_by_engine.get(engine, []))


class FakeEngine:
    """High-fidelity polymorphic AgentEngine double supporting concurrency barriers and full hooks."""

    def __init__(
        self,
        engine_id: EngineId,
        *,
        display_name: str,
        efforts: tuple[str, ...] | None = None,
        steer_outcome: SteerOutcome = SteerOutcome.INJECTED,
        steer_detail: str = "injected",
        compact_outcome: CompactOutcome | None = None,
        codex_home: Path | None = None,
        fail_start: bool = False,
        goal_store: Any | None = None,
    ) -> None:
        self._engine_id: EngineId = engine_id
        resolved_efforts = efforts or (
            CODEX_REASONING_EFFORTS if engine_id == "codex" else CLAUDE_EFFORT_LEVELS
        )
        self._caps = EngineCapabilities(
            engine_id=engine_id,
            display_name=display_name,
            baseline_version="0.174.0" if engine_id == "codex" else "2.1.332",
            supports_native_goal=engine_id == "codex",
            supports_live_steer=steer_outcome == SteerOutcome.INJECTED,
            supports_native_compact=engine_id == "codex",
            supports_auto_compact=True,
            supports_subagent_tracking=True,
            supports_plan_steps=True,
            supports_websockets=engine_id == "codex",
            supports_mcp=True,
            supported_efforts=resolved_efforts,
        )
        self.steer_outcome = steer_outcome
        self.steer_detail = steer_detail
        self.compact_outcome = compact_outcome or (
            CompactOutcome.COMPACTED if engine_id == "codex" else CompactOutcome.AUTO_MANAGED
        )
        self.codex_home = codex_home
        self.fail_start = fail_start
        self.goal_store = goal_store

        self.started: bool = False
        self.closed: bool = False
        self.delivery_mcp: dict[str, Any] | None = None
        self.applied_endpoints: list[tuple[str | None, str | None, str]] = []
        self.configure_endpoint_calls: list[tuple[str | None, str | None, str]] = []
        self.apply_endpoint_calls: list[tuple[str | None, str | None, str]] = []
        self._pending_reload: bool = False
        self.pending_reload_flushes: int = 0
        self.probe_calls: list[tuple[str, str]] = []
        self.probe_result: tuple[bool, str, str] = (True, f"{display_name} 连通正常", "api_key")
        self.reload_count: int = 0
        self.synced_instructions: list[tuple[bool, str]] = []

        self.created_sessions: list[SessionHandle] = []
        self.resumed_sessions: list[tuple[str, str]] = []
        self.run_requests: list[TurnRequest] = []
        self.goal_requests: list[TurnRequest] = []
        self.steered_requests: list[SteerRequest] = []
        self.interrupted_workspaces: list[str] = []
        self.paused_goals: list[str] = []
        self.cleared_goals: list[str] = []
        self.compacted_sessions: list[str] = []

        self.usage_by_session: dict[str, TokenUsage] = {}
        self.sessions_catalog: list[dict[str, Any]] = []
        self.next_error: str | None = None
        self.emit_rich_events: bool = True

        # Per-workspace synchronization barriers for deterministic concurrency & interrupt testing.
        self.entered_events: dict[str, asyncio.Event] = {}
        self.release_gates: dict[str, asyncio.Event] = {}
        self._interrupt_events: dict[str, asyncio.Event] = {}
        self.active_turns_count: int = 0
        self.max_concurrent_turns: int = 0

    @property
    def engine_id(self) -> EngineId:
        return self._engine_id

    @property
    def capabilities(self) -> EngineCapabilities:
        return self._caps

    def latest_usage(self, session_id: str) -> TokenUsage | None:
        return self.usage_by_session.get(session_id)

    def has_active_runs(self) -> bool:
        return self.active_turns_count > 0

    def configure_endpoint(self, base_url: str | None, api_key: str | None, auth: str = "api_key") -> None:
        self.applied_endpoints.append((base_url, api_key, auth))
        self.configure_endpoint_calls.append((base_url, api_key, auth))
        self._pending_reload = True

    async def apply_endpoint(self, base_url: str | None, api_key: str | None, auth: str = "api_key") -> None:
        self.applied_endpoints.append((base_url, api_key, auth))
        self.apply_endpoint_calls.append((base_url, api_key, auth))
        if self.has_active_runs():
            self._pending_reload = True
        else:
            self._pending_reload = False

    async def flush_pending_reload(self) -> bool:
        if not self._pending_reload or self.has_active_runs():
            return False
        self._pending_reload = False
        self.pending_reload_flushes += 1
        return True

    def set_delivery_mcp(self, delivery_mcp: Mapping[str, Any] | None) -> None:
        self.delivery_mcp = dict(delivery_mcp) if delivery_mcp is not None else None

    async def reload_config(self) -> None:
        self.reload_count += 1

    async def list_sessions(self, page: int = 0, limit: int = 8) -> dict[str, Any]:
        start = page * limit
        end = start + limit
        return {
            "items": self.sessions_catalog[start:end],
            "page": page,
            "has_previous": page > 0,
            "has_next": end < len(self.sessions_catalog),
        }

    async def probe_endpoint(
        self, base_url: str, api_key: str, *, model: str | None = None, effort: str | None = None
    ) -> tuple[bool, str, str]:
        _ = (model, effort)
        self.probe_calls.append((base_url, api_key))
        return self.probe_result

    def sync_pre_instructions(
        self, *, enabled: bool = False, instructions: str = ""
    ) -> Path | None:
        self.synced_instructions.append((enabled, instructions))
        if self.codex_home is not None:
            return sync_agents_md(self.codex_home, instructions, enabled=enabled)
        return None

    async def start(self) -> None:
        if self.fail_start:
            raise RuntimeError(f"{self._engine_id} simulated startup failure")
        self.started = True

    async def close(self) -> None:
        self.closed = True
        self.started = False

    async def health_check(self) -> EngineHealth:
        return EngineHealth(
            healthy=self.started,
            detail="ready" if self.started else "not started",
            version=self._caps.baseline_version,
        )

    async def create_session(
        self,
        *,
        cwd: str,
        workspace_key: str,
        model: str | None = None,
        effort: str | None = None,
        developer_instructions: str | None = None,
    ) -> SessionHandle:
        sid = f"{self._engine_id}-sess-{len(self.created_sessions) + 1}"
        handle = SessionHandle(
            engine_id=self._engine_id,
            session_id=sid,
            cwd=cwd,
            workspace_key=workspace_key,
            model=model,
            effort=effort,
            metadata={"developer_instructions": developer_instructions} if developer_instructions else {},
        )
        self.created_sessions.append(handle)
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
        self.resumed_sessions.append((session_id, cwd))
        return SessionHandle(
            engine_id=self._engine_id,
            session_id=session_id,
            cwd=cwd,
            workspace_key=workspace_key,
            model=model,
            effort=effort,
            metadata={"developer_instructions": developer_instructions} if developer_instructions else {},
        )

    async def _execute_common(
        self, request: TurnRequest, *, on_event: EventCallback | None, is_goal: bool
    ) -> TurnResult:
        ws_key = request.workspace_key
        sid = request.session.session_id
        turn_id = f"turn-{len(self.run_requests) + len(self.goal_requests)}"
        interrupt_ev = asyncio.Event()
        self._interrupt_events[ws_key] = interrupt_ev

        self.active_turns_count += 1
        self.max_concurrent_turns = max(self.max_concurrent_turns, self.active_turns_count)
        entered = self.entered_events.setdefault(ws_key, asyncio.Event())
        entered.set()

        try:
            if is_goal and self.goal_store is not None and request.goal is not None:
                await self.goal_store.aupsert_goal(
                    goal_id=f"goal-{ws_key}",
                    workspace_key=ws_key,
                    chat_id=int(request.metadata.get("chat_id", 0)),
                    engine=self._engine_id,
                    session_id=sid,
                    objective=request.goal.objective,
                    status=GoalStatus.ACTIVE,
                    topic_id=request.metadata.get("topic_id"),
                    max_turns=request.goal.max_turns,
                    token_budget=request.goal.token_budget,
                    max_budget_usd=request.goal.max_budget_usd,
                )

            if self.emit_rich_events:
                if is_goal and request.goal is not None:
                    await dispatch_event(
                        on_event,
                        GoalStateEvent(
                            session_id=sid,
                            status=GoalStatus.ACTIVE,
                            turn_id=turn_id,
                            objective=request.goal.objective,
                            goal_id=f"goal-{ws_key}",
                            turns_completed=1,
                            max_turns=request.goal.max_turns,
                            tokens_used=2500,
                            token_budget=request.goal.token_budget,
                        ),
                    )
                await dispatch_event(
                    on_event,
                    PlanStepEvent(
                        session_id=sid,
                        turn_id=turn_id,
                        steps=(
                            PlanStep(step="检查上下文并分析需求", status=PlanStepStatus.COMPLETED),
                            PlanStep(step="执行核心变更并运行验证", status=PlanStepStatus.IN_PROGRESS),
                        ),
                    ),
                )
                await dispatch_event(
                    on_event,
                    SubAgentEvent(
                        session_id=sid,
                        agent_id="worker-1",
                        status=SubAgentStatus.RUNNING,
                        label="Verifier",
                        action="pytest tests/gateway/",
                    ),
                )
                await dispatch_event(
                    on_event,
                    ToolActivityEvent(
                        session_id=sid,
                        activity_id="act-1",
                        kind=ToolActivityKind.COMMAND,
                        name="shell",
                        status=ToolActivityStatus.COMPLETED,
                        command="pytest -q",
                        exit_code=0,
                    ),
                )

            gate = self.release_gates.get(ws_key)
            if gate is not None:
                gate_task = asyncio.create_task(gate.wait())
                int_task = asyncio.create_task(interrupt_ev.wait())
                done, pending = await asyncio.wait(
                    {gate_task, int_task}, return_when=asyncio.FIRST_COMPLETED
                )
                for p in pending:
                    p.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

            if self.next_error is not None:
                err = self.next_error
                self.next_error = None
                return TurnResult(
                    engine_id=self._engine_id,
                    session_id=sid,
                    turn_id=turn_id,
                    status=TurnStatus.FAILED,
                    final_text="",
                    error=err,
                )

            if interrupt_ev.is_set():
                return TurnResult(
                    engine_id=self._engine_id,
                    session_id=sid,
                    turn_id=turn_id,
                    status=TurnStatus.INTERRUPTED,
                    final_text="",
                    goal_status=GoalStatus.PAUSED if is_goal else None,
                )

            usage = self.usage_by_session.get(sid) or TokenUsage(
                input_tokens=1200,
                output_tokens=300,
                cached_input_tokens=400,
                context_window=200_000,
            )
            self.usage_by_session[sid] = usage
            await dispatch_event(on_event, UsageEvent(session_id=sid, usage=usage, turn_id=turn_id))
            result = TurnResult(
                engine_id=self._engine_id,
                session_id=sid,
                turn_id=turn_id,
                status=TurnStatus.COMPLETED,
                final_text=f"[{self._engine_id}] 完成：{request.prompt} (cwd={request.session.cwd})",
                usage=usage,
                goal_status=GoalStatus.COMPLETED if is_goal else None,
                completed_at=time.time(),
            )
            await dispatch_event(on_event, TurnCompletedEvent(session_id=sid, result=result, turn_id=turn_id))
            return result
        finally:
            self.active_turns_count -= 1
            self._interrupt_events.pop(ws_key, None)

    async def run_turn(
        self, request: TurnRequest, *, on_event: EventCallback | None = None
    ) -> TurnResult:
        self.run_requests.append(request)
        return await self._execute_common(request, on_event=on_event, is_goal=False)

    async def run_goal(
        self, request: TurnRequest, *, on_event: EventCallback | None = None
    ) -> TurnResult:
        self.goal_requests.append(request)
        return await self._execute_common(request, on_event=on_event, is_goal=True)

    async def steer(self, request: SteerRequest) -> SteerResult:
        self.steered_requests.append(request)
        return SteerResult(
            outcome=self.steer_outcome,
            detail=self.steer_detail,
            session_id=request.session_id,
            turn_id=request.turn_id,
            can_queue=True,
            can_interrupt_and_rerun=True,
        )

    async def interrupt(
        self, workspace_key: str, *, session_id: str | None = None, turn_id: str | None = None
    ) -> bool:
        _ = (session_id, turn_id)
        self.interrupted_workspaces.append(workspace_key)
        ev = self._interrupt_events.get(workspace_key)
        if ev is not None:
            ev.set()
            return True
        return False

    async def pause_goal(self, session_id: str) -> GoalStateEvent:
        self.paused_goals.append(session_id)
        return GoalStateEvent(session_id=session_id, status=GoalStatus.PAUSED, detail="paused")

    async def clear_goal(self, session_id: str) -> GoalStateEvent:
        self.cleared_goals.append(session_id)
        return GoalStateEvent(session_id=session_id, status=GoalStatus.CLEARED, detail="cleared")

    async def compact(self, session_id: str, *, cwd: str | None = None) -> CompactResult:
        _ = cwd
        self.compacted_sessions.append(session_id)
        usage = self.usage_by_session.get(session_id)
        if self.compact_outcome == CompactOutcome.COMPACTED:
            return CompactResult(
                outcome=CompactOutcome.COMPACTED,
                detail="Codex 原生上下文压缩已完成。",
                session_id=session_id,
                usage=usage,
                auto_compact_enabled=True,
            )
        return CompactResult(
            outcome=CompactOutcome.AUTO_MANAGED,
            detail="Claude Code headless 模式已启用自动压缩（--autocompact），不会伪造总结 Prompt。",
            session_id=session_id,
            usage=usage,
            auto_compact_enabled=True,
        )
