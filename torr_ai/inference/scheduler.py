"""Fair-share очередь генерации: приоритеты, лимиты и отмена.

Планировщик не запускает потоки сам — он лишь выдаёт разрешение на старт.
Высокий приоритет обслуживается первым, но сессия не может занять больше
``max_concurrent_per_session`` слотов, поэтому один клиент не блокирует всех.
"""
from __future__ import annotations

import itertools
import threading
import time
from dataclasses import dataclass, field


@dataclass
class _Waiter:
    sort_key: tuple[int, int]
    session_id: str = field(compare=False)
    created_at: float = field(default_factory=time.monotonic, compare=False)


class GenerationScheduler:
    def __init__(
        self,
        max_concurrent: int = 2,
        max_per_session: int = 1,
        enabled: bool = True,
    ) -> None:
        self._cond = threading.Condition()
        self._max_concurrent = max(0, int(max_concurrent))
        self._max_per_session = max(0, int(max_per_session))
        self._enabled = bool(enabled)
        self._running = 0
        self._running_by_session: dict[str, int] = {}
        self._waiters: list[_Waiter] = []
        self._sequence = itertools.count()

    def configure(
        self,
        *,
        max_concurrent: int | None = None,
        max_per_session: int | None = None,
        enabled: bool | None = None,
    ) -> None:
        with self._cond:
            if max_concurrent is not None:
                self._max_concurrent = max(0, int(max_concurrent))
            if max_per_session is not None:
                self._max_per_session = max(0, int(max_per_session))
            if enabled is not None:
                self._enabled = bool(enabled)
            self._cond.notify_all()

    @property
    def running(self) -> int:
        with self._cond:
            return self._running

    def waiting(self) -> int:
        with self._cond:
            return len(self._waiters)

    def snapshot(self) -> dict[str, int | bool]:
        with self._cond:
            return {
                "enabled": self._enabled,
                "running": self._running,
                "waiting": len(self._waiters),
                "max_concurrent": self._max_concurrent,
                "max_per_session": self._max_per_session,
            }

    def _can_start(self) -> bool:
        return self._max_concurrent <= 0 or self._running < self._max_concurrent

    def _session_allowed(self, session_id: str) -> bool:
        if self._max_per_session <= 0:
            return True
        return self._running_by_session.get(session_id, 0) < self._max_per_session

    def _pick(self) -> _Waiter | None:
        for waiter in sorted(self._waiters, key=lambda item: item.sort_key):
            if self._session_allowed(waiter.session_id):
                return waiter
        return None

    def _start(self, session_id: str) -> None:
        self._running += 1
        self._running_by_session[session_id] = (
            self._running_by_session.get(session_id, 0) + 1
        )

    def acquire(
        self,
        session_id: str,
        priority: int = 5,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        """Дождаться слота. Возвращает False, если запрос отменён в очереди."""
        with self._cond:
            if not self._enabled:
                self._start(session_id)
                return True
            waiter = _Waiter(
                sort_key=(-max(0, min(9, int(priority))), next(self._sequence)),
                session_id=session_id,
            )
            self._waiters.append(waiter)
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    self._waiters.remove(waiter)
                    self._cond.notify_all()
                    return False
                if (
                    self._can_start()
                    and self._pick() is waiter
                ):
                    self._waiters.remove(waiter)
                    self._start(session_id)
                    self._cond.notify_all()
                    return True
                self._cond.wait(0.2)

    def release(self, session_id: str) -> None:
        with self._cond:
            self._running = max(0, self._running - 1)
            count = self._running_by_session.get(session_id, 0) - 1
            if count > 0:
                self._running_by_session[session_id] = count
            else:
                self._running_by_session.pop(session_id, None)
            self._cond.notify_all()

    def cancel_waiting(self, session_id: str) -> None:
        """Снять все ещё не запущенные запросы сессии (например, Stop)."""
        with self._cond:
            self._waiters = [
                waiter for waiter in self._waiters if waiter.session_id != session_id
            ]
            self._cond.notify_all()
