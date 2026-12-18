"""Read-only Codex health checks, session listing and endpoint probes."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import tempfile
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version
from pathlib import Path
from typing import Any

from openai_codex import ApprovalMode, CodexConfig, Sandbox
from openai_codex.generated.v2_all import (
    SortDirection,
    ThreadSortKey,
    ThreadSourceKind,
    TurnCompletedNotification,
)
from openai_codex.generated.v2_all import (
    TurnStatus as SdkTurnStatus,
)

from ..config_defaults import (
    CODEX_BASELINE_VERSION,
)
from ..credentials import normalized_endpoint
from ..storage.sanitize import redact_secret_patterns
from ._codex_runtime import (
    CodexEngineConfig,
    CodexRuntimeState,
    sdk_model,
)
from ._codex_sdk import (
    _resolve_websockets_enabled,
    build_sdk_config,
)
from ._engine_secrets import (
    scrub_runtime_text,
)
from .codex_events import (
    build_turn_inputs,
    parse_reasoning_effort,
)
from .protocol import (
    EngineHealth,
)

logger = logging.getLogger(__name__)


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
        resolved_version = str(server_version or "").strip() or None
        if resolved_version is None:
            with contextlib.suppress(PackageNotFoundError, OSError):
                resolved_version = distribution_version("openai-codex") or None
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
            detail="Codex app-server unhealthy: " + scrub_runtime_text(
                str(exc) or type(exc).__name__, state.config.endpoint_api_key,
            )[:300],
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
    model_providers = [config.active_provider_id] if config.active_provider_id else None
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
            scrub_runtime_text(str(exc) or type(exc).__name__, config.endpoint_api_key),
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
        endpoint = normalized_endpoint("codex", base_url, api_key)
        validated_url, validated_key = endpoint["base_url"], endpoint["api_key"]
    except ValueError as exc:
        return False, _scrub_probe_text(str(exc), api_key), "api_key"

    resolved_model = model or config.default_model
    resolved_effort = effort or config.default_effort
    probe_home = tempfile.TemporaryDirectory(prefix="codex-endpoint-")
    probe_cfg = CodexEngineConfig(
        default_model=resolved_model,
        default_effort=resolved_effort,
        plan_reasoning_effort=config.plan_reasoning_effort,
        endpoint_base_url=validated_url,
        endpoint_api_key=validated_key,
        provider_id=config.provider_id,
        provider_name=config.provider_name,
        provider_env_key=config.provider_env_key,
        codex_home=Path(probe_home.name),
        default_cwd=probe_home.name,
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
        sdk_config = build_sdk_config(probe_cfg, read_only=True)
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
                model=sdk_model(resolved_model),
                model_provider=probe_cfg.active_provider_id,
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
                    model=sdk_model(resolved_model),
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
                model=sdk_model(resolved_model),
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
        probe_home.cleanup()
