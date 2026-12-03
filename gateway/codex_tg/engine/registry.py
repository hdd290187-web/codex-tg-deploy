"""Strong-typed EngineRegistry for managing Codex and Claude AgentEngine instances."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Iterator
from typing import overload

from .protocol import AgentEngine, EngineCapabilities, EngineHealth, EngineId

logger = logging.getLogger(__name__)

_VALID_ENGINE_IDS: frozenset[str] = frozenset({"codex", "claude"})


def _normalize_engine_id(engine_id: str) -> EngineId:
    normalized = engine_id.strip().lower()
    if normalized == "codex":
        return "codex"
    if normalized == "claude":
        return "claude"
    raise ValueError(
        f"Unsupported engine_id {engine_id!r}; expected one of {sorted(_VALID_ENGINE_IDS)}"
    )


def _try_normalize_engine_id(engine_id: str) -> EngineId | None:
    normalized = engine_id.strip().lower()
    if normalized == "codex":
        return "codex"
    if normalized == "claude":
        return "claude"
    return None


class EngineRegistry:
    """Registry and lifecycle coordinator for unified :class:`AgentEngine` instances."""

    def __init__(self, engines: Iterable[AgentEngine] = ()) -> None:
        self._engines: dict[EngineId, AgentEngine] = {}
        for engine in engines:
            self.register(engine)

    def register(self, engine: AgentEngine, *, replace: bool = False) -> None:
        """Register an :class:`AgentEngine` instance.

        Validates protocol conformance and prevents accidental duplicate overwrites
        unless ``replace=True`` is explicitly passed.
        """
        if not isinstance(engine, AgentEngine):
            raise TypeError(
                f"Engine {engine!r} does not satisfy the AgentEngine protocol"
            )
        engine_id = _normalize_engine_id(str(engine.engine_id))
        cap_engine_id = _normalize_engine_id(str(engine.capabilities.engine_id))
        if cap_engine_id != engine_id:
            raise ValueError(
                f"Engine capabilities.engine_id ({cap_engine_id!r}) does not match "
                f"engine.engine_id ({engine_id!r})"
            )
        if engine_id in self._engines and not replace:
            raise ValueError(
                f"Engine {engine_id!r} is already registered; pass replace=True to overwrite"
            )
        self._engines[engine_id] = engine

    def unregister(self, engine_id: str) -> AgentEngine | None:
        """Remove and return an engine by id, or ``None`` if not registered."""
        normalized = _try_normalize_engine_id(engine_id)
        if normalized is None:
            return None
        return self._engines.pop(normalized, None)

    def get(self, engine_id: str) -> AgentEngine | None:
        """Return the registered engine for ``engine_id``, or ``None``."""
        normalized = _try_normalize_engine_id(engine_id)
        if normalized is None:
            return None
        return self._engines.get(normalized)

    def require(self, engine_id: str) -> AgentEngine:
        """Return the registered engine for ``engine_id`` or raise :class:`KeyError`."""
        engine = self.get(engine_id)
        if engine is None:
            available = ", ".join(self._engines.keys()) or "<none>"
            raise KeyError(
                f"Unknown or unregistered engine: {engine_id!r} (registered: {available})"
            )
        return engine

    def has(self, engine_id: str) -> bool:
        """Return ``True`` if ``engine_id`` is registered."""
        normalized = _try_normalize_engine_id(engine_id)
        return normalized is not None and normalized in self._engines

    def __contains__(self, item: object) -> bool:
        if not isinstance(item, str):
            return False
        return self.has(item)

    def __len__(self) -> int:
        return len(self._engines)

    def __iter__(self) -> Iterator[EngineId]:
        return iter(self._engines)

    def engine_ids(self) -> tuple[EngineId, ...]:
        """Return all registered engine identifiers in registration order."""
        return tuple(self._engines.keys())

    def all(self) -> tuple[AgentEngine, ...]:
        """Return all registered engine instances in registration order."""
        return tuple(self._engines.values())

    @overload
    def capabilities(self, engine_id: None = None) -> dict[EngineId, EngineCapabilities]: ...

    @overload
    def capabilities(self, engine_id: str) -> EngineCapabilities: ...

    def capabilities(
        self, engine_id: str | None = None
    ) -> EngineCapabilities | dict[EngineId, EngineCapabilities]:
        """Return capabilities for a specific engine or a mapping for all engines."""
        if engine_id is None:
            return self.all_capabilities()
        return self.require(engine_id).capabilities

    def all_capabilities(self) -> dict[EngineId, EngineCapabilities]:
        """Return static capability descriptors for every registered engine."""
        return {
            engine_id: engine.capabilities
            for engine_id, engine in self._engines.items()
        }

    async def start_all(self) -> None:
        """Start all registered engines, rolling back started engines on failure."""
        started: list[AgentEngine] = []
        try:
            for engine in self.all():
                await engine.start()
                started.append(engine)
        except Exception:
            for engine in reversed(started):
                try:
                    await engine.close()
                except Exception:
                    logger.warning(
                        "Failed to roll back engine %s during start_all cleanup",
                        engine.engine_id,
                        exc_info=True,
                    )
            raise

    async def close_all(self) -> None:
        """Close every registered engine; ensures all engines get closed even if one errors."""
        first_error: Exception | None = None
        for engine in reversed(self.all()):
            try:
                await engine.close()
            except Exception as exc:
                logger.warning(
                    "Error closing engine %s",
                    engine.engine_id,
                    exc_info=True,
                )
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    async def health_check_all(self) -> dict[EngineId, EngineHealth]:
        """Concurrently run ``health_check()`` on every engine with fault isolation."""
        items = list(self._engines.items())
        if not items:
            return {}

        async def _check_one(
            engine_id: EngineId, engine: AgentEngine
        ) -> tuple[EngineId, EngineHealth]:
            try:
                health = await engine.health_check()
                return engine_id, health
            except Exception as exc:
                return (
                    engine_id,
                    EngineHealth(
                        healthy=False,
                        detail=f"Health check raised {type(exc).__name__}: {exc}",
                        version=None,
                        metadata={
                            "engine_id": engine_id,
                            "error_type": type(exc).__name__,
                        },
                    ),
                )

        results = await asyncio.gather(
            *(_check_one(engine_id, engine) for engine_id, engine in items)
        )
        return dict(results)


__all__ = ["EngineRegistry"]
