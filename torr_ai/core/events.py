from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any


class EventBus:
    """Minimal thread-safe pub/sub used by background services to notify UI."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subs: dict[str, list[Callable[[Any], None]]] = {}

    def subscribe(self, topic: str, callback: Callable[[Any], None]) -> None:
        with self._lock:
            self._subs.setdefault(topic, []).append(callback)

    def unsubscribe(self, topic: str, callback: Callable[[Any], None]) -> None:
        with self._lock:
            if topic in self._subs and callback in self._subs[topic]:
                self._subs[topic].remove(callback)

    def publish(self, topic: str, payload: Any = None) -> None:
        with self._lock:
            callbacks = list(self._subs.get(topic, []))
        for callback in callbacks:
            try:
                callback(payload)
            except Exception:  # pragma: no cover - UI callbacks must never kill workers
                pass
