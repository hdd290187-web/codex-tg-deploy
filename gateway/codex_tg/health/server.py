"""Local-only sanitized HTTP health check server (127.0.0.1)."""
from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from typing import Any

from ..engine.registry import EngineRegistry
from ..storage import UnifiedStorage
from ..ui.formatters import Sanitizer


class HealthServer:
    """Minimal pure-composition loopback health endpoint exposing sanitized runtime state."""

    def __init__(
        self,
        *,
        port: int,
        version: str,
        storage: UnifiedStorage,
        registry: EngineRegistry,
        telegram: Any,
        active_tasks_provider: Callable[[], int] | None = None,
        sanitizer: Sanitizer | None = None,
        host: str = "127.0.0.1",
    ) -> None:
        self.host = host
        self.port = int(port)
        self.version = str(version)
        self.storage = storage
        self.registry = registry
        self.telegram = telegram
        self._active_tasks_provider = active_tasks_provider
        self.sanitizer = sanitizer if sanitizer is not None else Sanitizer()
        self._server: asyncio.Server | None = None
        self.activation_pending = False

    @property
    def bound_port(self) -> int:
        """Return actual bound TCP port (useful when started with ``port=0``)."""
        if self._server is not None and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self.port

    async def start(self) -> None:
        """Bind loopback TCP server on ``127.0.0.1:{port}``."""
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._handle_request,
            self.host,
            self.port,
        )

    async def close(self) -> None:
        """Close the health server cleanly."""
        if self._server is None:
            return
        server = self._server
        self._server = None
        server.close()
        await server.wait_closed()

    async def snapshot(self) -> dict[str, Any]:
        """Collect a strictly sanitized health status payload with zero secrets."""
        db_ok = await self.storage.ahealthy()
        queue_count = await self.storage.tasks.aqueue_count()
        if self._active_tasks_provider is not None:
            active_tasks = max(0, int(self._active_tasks_provider()))
        else:
            active_tasks = len(await self.storage.tasks.alist_active())

        raw_engines = await self.registry.health_check_all()
        engines_payload: dict[str, dict[str, Any]] = {}
        healthy_count = 0
        for engine_id, health in raw_engines.items():
            is_healthy = bool(health.healthy)
            if is_healthy:
                healthy_count += 1
            engines_payload[str(engine_id)] = {
                "healthy": is_healthy,
                "detail": self.sanitizer.sanitize(str(health.detail))[:240],
                "version": (
                    self.sanitizer.sanitize(str(health.version))[:80]
                    if health.version is not None
                    else None
                ),
            }

        try:
            tg_net = await self.telegram.network_status()
            network_label = self.sanitizer.sanitize(str(tg_net.get("network") or "DIRECT"))[:60]
        except Exception:
            network_label = "UNKNOWN"

        if not db_ok or (raw_engines and healthy_count == 0):
            gateway_status = "error"
        elif raw_engines and healthy_count < len(raw_engines):
            gateway_status = "degraded"
        else:
            gateway_status = "ok"

        return {
            "gateway": gateway_status,
            "activation_pending": self.activation_pending,
            "db": db_ok,
            "engines": engines_payload,
            "active_tasks": active_tasks,
            "queue": queue_count,
            "version": self.sanitizer.sanitize(self.version)[:64],
            "telegram_network": network_label,
        }

    async def _handle_request(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            with contextlib.suppress(asyncio.TimeoutError, TimeoutError, asyncio.IncompleteReadError):
                await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2.0)
            data = await self.snapshot()
            payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json; charset=utf-8\r\n"
                b"Cache-Control: no-store\r\n"
                b"Content-Length: "
                + str(len(payload)).encode("ascii")
                + b"\r\nConnection: close\r\n\r\n"
                + payload
            )
            writer.write(response)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


__all__ = ["HealthServer"]
