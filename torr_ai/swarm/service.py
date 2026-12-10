from __future__ import annotations

import threading
import time

from ..core.events import EventBus
from ..core.models import ModelStatus, PieceStatus, Settings, TorrentEntry
from ..storage.cache import StorageManager
from .backend import LibtorrentSwarm, SimulatedSwarm, SwarmBackend
from .bep19 import collect_webseeds


class SwarmService:
    """Owns swarm backends and pumps them in a background thread."""

    def __init__(self, settings: Settings, storage: StorageManager, bus: EventBus) -> None:
        self.settings = settings
        self.storage = storage
        self.bus = bus
        self.entries: dict[str, TorrentEntry] = {}
        self._sim = SimulatedSwarm(settings)
        self._real: SwarmBackend | None = None
        if settings.use_real_libtorrent:
            try:
                self._real = LibtorrentSwarm(settings)
            except Exception as exc:
                bus.publish("log", f"libtorrent недоступен ({exc}); используется симуляция")
                self._real = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="torr-ai-swarm", daemon=True)
        # Разделяем паузу пользователя и авто-паузу очереди: иначе фоновый
        # rebalance будет бесконечно возобновлять вручную остановленный торрент.
        self._user_paused: set[str] = set()
        self._auto_paused: set[str] = set()

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def backend(self, release_id: str) -> SwarmBackend:
        if self._real and self.storage.torrent_path(release_id).exists():
            return self._real
        return self._sim

    def add(self, entry: TorrentEntry) -> None:
        self.entries[entry.id] = entry
        # Не затираем уже выставленные статусы (TEST-01): импорт локального
        # файла ставит VERIFIED до swarm.add, и безусловный сброс ломал
        # публикацию слоёв (publish_release не заполнял хеши при MISSING).
        expected = max(1, -(-entry.manifest.total_size // entry.manifest.piece_size))
        if len(entry.pieces) != expected:
            entry.pieces = [PieceStatus.MISSING] * expected
        backend = self.backend(entry.id)
        if backend is self._real:
            backend.add(entry, str(self.storage.torrent_path(entry.id)))  # type: ignore[arg-type]
        else:
            backend.add(entry)
        try:
            backend.add_web_seeds(
                entry.id,
                collect_webseeds(self.settings, entry.manifest, self.storage.torrent_path(entry.id)),
            )
        except Exception as exc:
            self.bus.publish("log", f"не удалось подключить web-seeds: {exc}")
        self._rebalance()
        self.bus.publish("torrents", self.entries)

    def remove(self, release_id: str) -> None:
        self.backend(release_id).remove(release_id)
        self.entries.pop(release_id, None)
        self._user_paused.discard(release_id)
        self._auto_paused.discard(release_id)
        self._rebalance()
        self.bus.publish("torrents", self.entries)

    def pause(self, release_id: str) -> None:
        self.backend(release_id).pause(release_id)
        self._user_paused.add(release_id)
        self._auto_paused.discard(release_id)
        if entry := self.entries.get(release_id):
            entry.status = ModelStatus.PAUSED
        self._rebalance()
        self.bus.publish("torrents", self.entries)

    def resume(self, release_id: str) -> None:
        self._user_paused.discard(release_id)
        self._auto_paused.discard(release_id)
        self.backend(release_id).resume(release_id)
        if entry := self.entries.get(release_id):
            entry.status = ModelStatus.DOWNLOADING
        self._rebalance()
        self.bus.publish("torrents", self.entries)

    def set_priority(self, release_id: str, indices: list[int], priority: int) -> None:
        self.backend(release_id).set_piece_priority(release_id, indices, priority)
        self.bus.publish("torrents", self.entries)

    def set_entry_priority(self, release_id: str, priority: int) -> None:
        """Ручной приоритет торрента (0..9), сразу перестраивает очередь."""
        entry = self.entries.get(release_id)
        if entry is None:
            return
        entry.priority = max(0, min(9, int(priority)))
        self._rebalance()
        self.bus.publish("torrents", self.entries)

    def rebalance(self) -> None:
        self._rebalance()
        self.bus.publish("torrents", self.entries)

    def _rebalance(self) -> None:
        """Держать в активной загрузке не больше ``max_active_downloads``."""
        for release_id in list(self._auto_paused):
            entry = self.entries.get(release_id)
            if (
                entry is None
                or entry.progress >= 0.999
                or release_id in self._user_paused
            ):
                if entry is not None and entry.progress >= 0.999:
                    self.backend(release_id).resume(release_id)
                self._auto_paused.discard(release_id)

        if not self.settings.download_queue_enabled:
            for release_id in list(self._auto_paused):
                self.backend(release_id).resume(release_id)
                self._auto_paused.discard(release_id)
                entry = self.entries.get(release_id)
                if entry is not None and entry.status == ModelStatus.QUEUED:
                    entry.status = ModelStatus.DOWNLOADING
            return

        limit = int(getattr(self.settings, "max_active_downloads", 0) or 0)
        candidates = [
            entry
            for entry in self.entries.values()
            if entry.progress < 0.999
            and entry.status not in (ModelStatus.RUNNING, ModelStatus.ERROR, ModelStatus.HEALING)
            and entry.id not in self._user_paused
        ]
        ordered = sorted(candidates, key=lambda item: (-int(item.priority), item.added_at))
        desired = {entry.id for entry in (ordered[:limit] if limit > 0 else ordered)}
        for entry in candidates:
            if entry.id in desired:
                if entry.id in self._auto_paused:
                    self._auto_paused.discard(entry.id)
                    self.backend(entry.id).resume(entry.id)
                if entry.status == ModelStatus.QUEUED:
                    entry.status = ModelStatus.DOWNLOADING
            elif entry.id not in self._auto_paused:
                self._auto_paused.add(entry.id)
                self.backend(entry.id).pause(entry.id)
                entry.status = ModelStatus.QUEUED

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._real and self._real.tick()
                self._sim.tick()
                self._rebalance()
                for release_id, entry in list(self.entries.items()):
                    snapshot = self.backend(release_id).snapshot(release_id)
                    entry.progress = snapshot.progress
                    entry.downloaded = snapshot.downloaded
                    entry.uploaded = snapshot.uploaded
                    entry.dl_speed = snapshot.dl_speed
                    entry.ul_speed = snapshot.ul_speed
                    entry.seeds = snapshot.seeds
                    entry.peers = snapshot.peers
                    entry.eta = snapshot.eta
                    if snapshot.pieces:
                        entry.pieces = snapshot.pieces
                    entry.peer_list = snapshot.peer_list
                    if snapshot.error:
                        entry.last_error = snapshot.error
                    elif entry.status not in (ModelStatus.PAUSED, ModelStatus.RUNNING, ModelStatus.UNVERIFIED, ModelStatus.HEALING):
                        if entry.progress >= 0.999:
                            entry.status = ModelStatus.SEEDING if entry.ratio > 0.01 else ModelStatus.READY
                        elif entry.dl_speed > 0:
                            entry.status = ModelStatus.DOWNLOADING
                self.bus.publish("tick", None)
            except Exception as exc:
                self.bus.publish("log", f"ошибка сварма: {exc}")
            self._stop.wait(0.2)

    def shutdown(self) -> None:
        self._stop.set()
        self._sim.shutdown()
        if self._real:
            self._real.shutdown()
