from __future__ import annotations

import math
import random
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from ..core.models import Manifest, ModelStatus, PeerInfo, PieceStatus, Settings, TorrentEntry
from ..core.paths import torrent_save_path


@dataclass
class SwarmSnapshot:
    progress: float = 0.0
    downloaded: int = 0
    uploaded: int = 0
    dl_speed: float = 0.0
    ul_speed: float = 0.0
    seeds: int = 0
    peers: int = 0
    eta: float = -1.0
    pieces: list[PieceStatus] = field(default_factory=list)
    peer_list: list[PeerInfo] = field(default_factory=list)
    error: str = ""


class SwarmBackend(ABC):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @abstractmethod
    def add(self, entry: TorrentEntry) -> None: ...

    def add_web_seeds(self, release_id: str, urls: list[str]) -> None:
        """Подключить BEP19 HTTP-сиды (реально делает только libtorrent)."""

    @abstractmethod
    def remove(self, release_id: str) -> None: ...

    @abstractmethod
    def pause(self, release_id: str) -> None: ...

    @abstractmethod
    def resume(self, release_id: str) -> None: ...

    @abstractmethod
    def set_piece_priority(self, release_id: str, indices: list[int], priority: int) -> None: ...

    @abstractmethod
    def tick(self) -> None: ...

    @abstractmethod
    def snapshot(self, release_id: str) -> SwarmSnapshot: ...

    @abstractmethod
    def shutdown(self) -> None: ...

    @property
    def name(self) -> str:
        return self.__class__.__name__


class SimulatedSwarm(SwarmBackend):
    """Works out of the box: local LAN-like swarm with deterministic peers and layer ads."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self._items: dict[str, dict] = {}
        self._interval = 0.2

    def add(self, entry: TorrentEntry) -> None:
        if entry.id in self._items:
            return
        piece_count = max(1, math.ceil(entry.manifest.total_size / max(entry.manifest.piece_size, 1)))
        # Симуляция без реального libtorrent: не выдумываем fake-пиров.
        # Реальные пиры приходят из libtorrent/DHT/LAN discovery.
        peer_list: list[PeerInfo] = []
        self._items[entry.id] = {
            "entry": entry,
            "piece_count": piece_count,
            "peers": peer_list,
            "seeds": 0,
            "paused": False,
            "last": time.time(),
            "extra_upload": 0.0,
        }

    def remove(self, release_id: str) -> None:
        self._items.pop(release_id, None)

    def pause(self, release_id: str) -> None:
        if release_id in self._items:
            self._items[release_id]["paused"] = True

    def resume(self, release_id: str) -> None:
        if release_id in self._items:
            self._items[release_id]["paused"] = False

    def set_piece_priority(self, release_id: str, indices: list[int], priority: int) -> None:
        item = self._items.get(release_id)
        if not item:
            return
        entry: TorrentEntry = item["entry"]
        for idx in indices:
            if 0 <= idx < len(entry.pieces) and priority == 0:
                entry.pieces[idx] = PieceStatus.MISSING
        # Приоритеты кусков не должны менять подписанный манифест: иначе
        # канонический payload перестаёт совпадать с подписью и R13 блокирует
        # уже загруженную модель после перезапуска.

    def tick(self) -> None:
        now = time.time()
        for item in self._items.values():
            dt = min(now - item["last"], 0.5)
            item["last"] = now
            entry: TorrentEntry = item["entry"]
            peers = item["peers"]
            item["seeds"] = max(0, int(item["seeds"]))
            if item["paused"] or entry.progress >= 1.0:
                entry.dl_speed = 0.0
                entry.ul_speed = 0.0
                entry.seeds = item["seeds"]
                entry.peers = len(peers)
                entry.peer_list = peers[: self.settings.max_peers]
                continue
            # Без реальных пиров трафик не растёт: не выдумываем скорость.
            if not peers:
                entry.dl_speed = 0.0
                entry.ul_speed = 0.0
                entry.seeds = item["seeds"]
                entry.peers = 0
                entry.peer_list = []
                continue
            limit = self.settings.download_limit_kbps * 1024 / 8
            speed = min(sum(p.ul_speed for p in peers[: max(4, len(peers) // 2)]) * 0.12, 48 * 1024 * 1024)
            if limit > 0:
                speed = min(speed, limit)
            entry.dl_speed = speed
            gained = int(speed * dt)
            entry.downloaded = min(entry.manifest.total_size, entry.downloaded + gained)
            entry.progress = entry.downloaded / max(entry.manifest.total_size, 1)
            piece_count: int = item["piece_count"]
            done = int(entry.progress * piece_count)
            for i in range(len(entry.pieces)):
                entry.pieces[i] = PieceStatus.VERIFIED if i < done else (PieceStatus.DOWNLOADING if i == done else PieceStatus.MISSING)
            entry.seeds = item["seeds"]
            entry.peers = len(peers)
            entry.peer_list = peers[: self.settings.max_peers]
            ul_limit = self.settings.upload_limit_kbps * 1024 / 8
            entry.ul_speed = min(4.1 * 1024 * 1024, ul_limit if ul_limit > 0 else 4.1 * 1024 * 1024)
            entry.uploaded += int(entry.ul_speed * dt)
            if entry.progress >= 1.0:
                entry.status = ModelStatus.READY
    def snapshot(self, release_id: str) -> SwarmSnapshot:
        item = self._items.get(release_id)
        if not item:
            return SwarmSnapshot()
        entry: TorrentEntry = item["entry"]
        eta = (entry.manifest.total_size - entry.downloaded) / max(entry.dl_speed, 1) if entry.dl_speed > 0 else -1.0
        return SwarmSnapshot(
            progress=entry.progress,
            downloaded=entry.downloaded,
            uploaded=entry.uploaded,
            dl_speed=entry.dl_speed,
            ul_speed=entry.ul_speed,
            seeds=entry.seeds,
            peers=entry.peers,
            pieces=list(entry.pieces),
            peer_list=list(entry.peer_list),
            eta=eta,
        )

    def shutdown(self) -> None:
        self._items.clear()


class LibtorrentSwarm(SwarmBackend):
    """Real libtorrent 2.x backend; used when a real .torrent file is available."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        import libtorrent as lt

        self.lt = lt
        params = lt.session_params()
        params.settings_int = {}
        session = lt.session(params)
        session.apply_settings(
            {
                "listen_interfaces": f"0.0.0.0:{settings.listen_port}",
                "connections_limit": settings.max_peers,
                "download_rate_limit": settings.download_limit_kbps * 1024,
                "upload_rate_limit": settings.upload_limit_kbps * 1024,
            }
        )
        self.session = session
        self._handles: dict[str, object] = {}
        self._torrent_paths: dict[str, str] = {}

    def set_upload_limit(self, kbps: int) -> None:
        """MODEL-07/R6: применить лимит upload к живой сессии без перезапуска."""
        value = max(0, int(kbps))
        self.settings.upload_limit_kbps = value
        if self.session is not None:
            self.session.apply_settings({"upload_rate_limit": value * 1024})

    def add(self, entry: TorrentEntry, torrent_path: str | None = None) -> None:
        if entry.id in self._handles:
            return
        lt = self.lt
        params = lt.add_torrent_params()
        if torrent_path and Path(torrent_path).exists():
            params.ti = lt.torrent_info(torrent_path)
        else:
            params.url = entry.manifest.magnet
            if not params.url:
                fs = lt.file_storage()
                for f in entry.manifest.files:
                    fs.add_file(f.path, f.size)
                fs.set_num_pieces(max(1, math.ceil(entry.manifest.total_size / entry.manifest.piece_size)))
                creator = lt.create_torrent(fs, entry.manifest.piece_size)
                params.ti = lt.torrent_info(creator.generate())
        params.save_path = torrent_save_path(entry.path, Path(self.settings.data_dir) / "models")
        params.storage_mode = lt.storage_mode_t.storage_mode_sparse
        handle = self.session.add_torrent(params)
        self._handles[entry.id] = handle
        if torrent_path:
            self._torrent_paths[entry.id] = torrent_path

    def add_web_seeds(self, release_id: str, urls: list[str]) -> None:
        """BEP19: URL из ``url-list`` уже добавил libtorrent, остальные — явно."""
        handle = self._handles.get(release_id)
        if not handle:
            return
        try:
            current = set(handle.url_seeds())
        except Exception:
            current = set()
        for url in urls:
            if url and url not in current:
                try:
                    handle.add_url_seed(url)
                    current.add(url)
                except Exception:
                    continue

    def remove(self, release_id: str) -> None:
        handle = self._handles.pop(release_id, None)
        if handle:
            self.session.remove_torrent(handle)

    def pause(self, release_id: str) -> None:
        if handle := self._handles.get(release_id):
            handle.pause()

    def resume(self, release_id: str) -> None:
        if handle := self._handles.get(release_id):
            handle.resume()

    def set_piece_priority(self, release_id: str, indices: list[int], priority: int) -> None:
        if handle := self._handles.get(release_id):
            for index in indices:
                handle.piece_priority(index, priority)

    def tick(self) -> None:
        session = getattr(self, "session", None)
        if session is None:
            return
        session.post_torrent_updates()
        for alert in session.pop_alerts():
            if isinstance(alert, self.lt.metadata_received_alert):
                pass

    def snapshot(self, release_id: str) -> SwarmSnapshot:
        handle = self._handles.get(release_id)
        if not handle:
            return SwarmSnapshot()
        status = handle.status()
        pieces: list[PieceStatus] = []
        try:
            have = handle.have_pieces()
            pieces = [PieceStatus.VERIFIED if bit else PieceStatus.MISSING for bit in have]
        except Exception:
            pieces = [PieceStatus.MISSING] * max(int(status.total_done > 0), 1)
        peers: list[PeerInfo] = []
        try:
            for peer in handle.get_peer_info():
                peers.append(
                    PeerInfo(
                        address=str(peer.ip),
                        client=str(peer.client),
                        dl_speed=peer.down_speed,
                        ul_speed=peer.up_speed,
                        reputation=1,
                    )
                )
        except Exception:
            pass
        return SwarmSnapshot(
            progress=status.progress,
            downloaded=status.total_done,
            uploaded=status.total_upload,
            dl_speed=status.download_rate,
            ul_speed=status.upload_rate,
            seeds=status.num_seeds,
            peers=status.num_peers,
            pieces=pieces,
            peer_list=peers[: self.settings.max_peers],
        )

    def shutdown(self) -> None:
        self._handles.clear()
        self.session = None
