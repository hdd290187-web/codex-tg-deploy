"""Per-chat shared Telegram card edit gate, multi-board throttling, and 429 backoff."""
from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable
from typing import Literal

EditPriority = Literal["heartbeat", "event", "terminal"]

_DEFAULT_MULTI_BOARD_MIN_INTERVAL = 3.0
_DEFAULT_MAX_INTERVAL = 15.0
_DEFAULT_SLOWDOWN_STEP = 1.5
_DEFAULT_DECAY_SUCCESS_THRESHOLD = 3
_MAX_SLOWDOWN_FACTOR = 15.0


def _default_jitter() -> float:
    return random.uniform(0.5, 1.5)


class ChatEditGate:
    """Shared per-chat coordinator for Telegram message edits and 429 backoff.

    Multiple :class:`ProgressBoard` instances running in parallel topics inside
    the same supergroup ``chat_id`` share one :class:`ChatEditGate` so they:
    - serialize edits through a shared ``edit_lock``;
    - enforce a shared minimum spacing (``>= 3.0s`` whenever ``active_boards > 1``);
    - share ``backoff_until`` and dynamic ``1.5x`` slowdown (capped at ``15.0s``)
      whenever any board encounters HTTP 429;
    - gradually decay ``slowdown_factor`` back to ``1.0`` after consecutive successes;
    - adaptively stretch heartbeat intervals across concurrent boards.
    """

    def __init__(
        self,
        chat_id: int,
        *,
        clock: Callable[[], float] | None = None,
        jitter_fn: Callable[[], float] | None = None,
        multi_board_min_interval: float = _DEFAULT_MULTI_BOARD_MIN_INTERVAL,
        max_interval: float = _DEFAULT_MAX_INTERVAL,
        slowdown_multiplier: float = _DEFAULT_SLOWDOWN_STEP,
        decay_success_threshold: int = _DEFAULT_DECAY_SUCCESS_THRESHOLD,
    ) -> None:
        self.chat_id = int(chat_id)
        self._clock: Callable[[], float] = clock or time.monotonic
        self._jitter_fn: Callable[[], float] = jitter_fn or _default_jitter
        self._multi_board_min_interval = max(0.0, float(multi_board_min_interval))
        self._max_interval = max(1.0, float(max_interval))
        self._slowdown_step = max(1.01, float(slowdown_multiplier))
        self._decay_success_threshold = max(1, int(decay_success_threshold))

        self.edit_lock = asyncio.Lock()
        self._active_board_ids: set[int] = set()
        self._last_edit_at: float = 0.0
        self._has_edited: bool = False
        self._backoff_until: float = 0.0
        self._slowdown_factor: float = 1.0
        self._consecutive_successes: int = 0

    def register_board(self, board_id: int) -> None:
        """Idempotently register an active ProgressBoard for this chat."""
        self._active_board_ids.add(int(board_id))

    def unregister_board(self, board_id: int) -> None:
        """Idempotently remove a finished/closed ProgressBoard from this chat."""
        self._active_board_ids.discard(int(board_id))

    @property
    def active_boards(self) -> int:
        return len(self._active_board_ids)

    @property
    def backoff_until(self) -> float:
        return self._backoff_until

    @property
    def last_edit_at(self) -> float:
        return self._last_edit_at

    @property
    def slowdown_factor(self) -> float:
        return self._slowdown_factor

    @property
    def consecutive_successes(self) -> int:
        return self._consecutive_successes

    def is_backed_off(self, now: float | None = None) -> bool:
        current = self._clock() if now is None else float(now)
        return current < self._backoff_until

    def backoff_remaining(self, now: float | None = None) -> float:
        current = self._clock() if now is None else float(now)
        return max(0.0, self._backoff_until - current)

    def clear_backoff_if_stalled(self, before: float, slept: float) -> None:
        """Clear backoff when a deterministic test clock does not advance during sleep."""
        if slept > 0.0 and self._clock() == before and self._backoff_until <= before + slept + 1e-6:
            self._backoff_until = 0.0

    def record_rate_limit(self, retry_after: float, now: float | None = None) -> float:
        """Record a Telegram HTTP 429 response and return the actual shared backoff wait."""
        current = self._clock() if now is None else float(now)
        jitter = max(0.0, float(self._jitter_fn()))
        wait = max(0.0, float(retry_after)) + jitter
        target = current + wait
        if target > self._backoff_until:
            self._backoff_until = target
        self._slowdown_factor = min(
            _MAX_SLOWDOWN_FACTOR,
            self._slowdown_factor * self._slowdown_step,
        )
        self._consecutive_successes = 0
        return max(0.0, self._backoff_until - current)

    def record_success(self, now: float | None = None) -> None:
        """Record a successful edit and decay slowdown after consecutive successes."""
        current = self._clock() if now is None else float(now)
        self._last_edit_at = current
        self._has_edited = True
        self._consecutive_successes += 1
        if (
            self._slowdown_factor > 1.0
            and self._consecutive_successes >= self._decay_success_threshold
        ):
            self._consecutive_successes = 0
            next_factor = self._slowdown_factor / self._slowdown_step
            self._slowdown_factor = 1.0 if next_factor < 1.05 else next_factor

    def effective_min_interval(self, base_interval: float) -> float:
        """Compute current per-chat minimum edit spacing with multi-board and 429 scaling."""
        base = max(0.0, float(base_interval))
        if self.active_boards > 1:
            base = max(base, self._multi_board_min_interval)
        return min(self._max_interval, base * self._slowdown_factor)

    def effective_heartbeat_interval(
        self,
        base_heartbeat: float,
        *,
        base_edit_interval: float = 2.0,
    ) -> float:
        """Compute adaptive heartbeat cadence across active boards and 429 slowdown."""
        base = max(0.0, float(base_heartbeat))
        if base <= 0.0:
            return 0.0
        n = self.active_boards
        interval = min(self._max_interval, max(base, 4.0 * n)) if n > 1 else base
        if self._slowdown_factor > 1.0 and base >= 1.0:
            interval = min(
                self._max_interval,
                max(interval, self.effective_min_interval(base_edit_interval)),
            )
        return interval

    def next_allowed_edit_at(self, base_interval: float) -> float:
        """Return earliest monotonic timestamp at which an event edit may proceed."""
        if not self._has_edited:
            return self._backoff_until
        return max(
            self._backoff_until,
            self._last_edit_at + self.effective_min_interval(base_interval),
        )

    def can_attempt_heartbeat(
        self,
        base_interval: float,
        now: float | None = None,
    ) -> bool:
        """Return whether a low-priority heartbeat edit may attempt without piling up."""
        if self.edit_lock.locked():
            return False
        current = self._clock() if now is None else float(now)
        if current < self._backoff_until:
            return False
        return current >= self.next_allowed_edit_at(base_interval)


class ChatEditGateRegistry:
    """Registry holding one shared :class:`ChatEditGate` per Telegram ``chat_id``."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        jitter_fn: Callable[[], float] | None = None,
    ) -> None:
        self._clock = clock
        self._jitter_fn = jitter_fn
        self._gates: dict[int, ChatEditGate] = {}

    def get_gate(self, chat_id: int) -> ChatEditGate:
        cid = int(chat_id)
        gate = self._gates.get(cid)
        if gate is None:
            gate = ChatEditGate(cid, clock=self._clock, jitter_fn=self._jitter_fn)
            self._gates[cid] = gate
        return gate

    def peek_gate(self, chat_id: int) -> ChatEditGate | None:
        return self._gates.get(int(chat_id))

    def active_boards_for(self, chat_id: int) -> int:
        gate = self._gates.get(int(chat_id))
        return gate.active_boards if gate is not None else 0


__all__ = [
    "ChatEditGate",
    "ChatEditGateRegistry",
    "EditPriority",
]
