"""Logical torrent-layer orchestrator.

The orchestrator is the single observation point for the torrent engine,
layer replication, ping telemetry, seed selection and inference routing.  It
keeps a live view of every layer clone (disk vs RAM/VRAM, queue, load,
latency), boosts layers that are underrepresented in the swarm, and asks the
pure planner for the cheapest route.  Nothing here trusts a node blindly:
failed probes and RPCs mark a clone unavailable until a later successful
sample.
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..core.models import PeerInfo, RouteHop, Settings, TorrentEntry
from ..core.pieces import piece_indices
from .planner import InferencePlan, build_plan, local_ready_layers, model_completeness


def _norm(value: str) -> str:
    return str(value or "").split("://", 1)[-1].rstrip("/").strip()


@dataclass
class CloneState:
    index: int
    name: str
    critical: bool
    local: bool
    local_memory: bool
    clones: int
    memory_clones: int
    target: int
    deficit: int
    demand: float
    holders: list[str] = field(default_factory=list)
    memory_holders: list[str] = field(default_factory=list)
    best_peer: str = ""
    best_ping_ms: float = 0.0
    best_cost_ms: float = 0.0
    # Средняя загрузка живых держателей: перегруженный горячий слой нужно
    # реплицировать раньше, даже если клонов формально хватает.
    load: float = 0.0
    hot: bool = False
    overloaded: bool = False

    @property
    def priority_score(self) -> float:
        need = 0.0 if self.local else 20.0
        return (
            need
            + self.deficit * 100.0
            + self.demand * 25.0
            + (8.0 if self.critical and not self.local else 0.0)
            + (6.0 if self.hot else 0.0)
            + (4.0 if self.overloaded else 0.0)
            + self.load * 12.0
            - min(self.clones, 10)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "critical": self.critical,
            "local": self.local,
            "local_memory": self.local_memory,
            "clones": self.clones,
            "memory_clones": self.memory_clones,
            "target": self.target,
            "deficit": self.deficit,
            "demand": round(self.demand, 3),
            "holders": list(self.holders),
            "memory_holders": list(self.memory_holders),
            "best_peer": self.best_peer,
            "best_ping_ms": round(self.best_ping_ms, 3),
            "best_cost_ms": round(self.best_cost_ms, 3),
            "load": round(self.load, 3),
            "hot": self.hot,
            "overloaded": self.overloaded,
            "priority": round(self.priority_score, 3),
        }


@dataclass
class SeedChoice:
    peer: PeerInfo
    index: int
    cost_ms: float
    reason: str
    candidates: int


class LayerOrchestrator:
    def __init__(
        self,
        settings: Settings,
        *,
        bus=None,
        remote=None,
        discovery=None,
        ledger=None,
        reputation_provider: Callable[[str], int] | None = None,
    ) -> None:
        self.settings = settings
        self.bus = bus
        self.remote = remote
        self.discovery = discovery
        self.ledger = ledger
        self._reputation_provider = reputation_provider
        self._lock = threading.RLock()
        self._telemetry: dict[str, PeerInfo] = {}
        # (число запросов, время последнего запроса). Счётчик не затухает,
        # поэтому «горячесть» слоя не зависит от точности системных часов;
        # для приоритета используется отдельная затухающая оценка.
        self._demand: dict[tuple[str, int], tuple[int, float]] = {}
        # Нагрузка на конкретный клон: не долбим один и тот же узел, если рядом
        # есть равный по стоимости. Ключ: (release, layer, address).
        self._seed_usage: dict[tuple[str, int, str], tuple[int, float]] = {}
        self._retry_after: dict[tuple[str, int], float] = {}
        # ERR-03: cooldown по паре (релиз, слой, пир) с экспоненциальным
        # ростом. Пир, рекламирующий слой, которого у него нет (404),
        # воскрешается свежей DHT-рекламой в observe() каждый цикл —
        # mark_failure один не останавливает повторный выбор именно его.
        self._peer_layer_retry: dict[tuple[str, int, str], float] = {}
        self._peer_layer_failures: dict[tuple[str, int, str], int] = {}
        self._routes: list[dict[str, Any]] = []
        self._seeds: list[dict[str, Any]] = []
        self._events: list[dict[str, Any]] = []
        self._local_addresses: set[str] = set()
        # Throttle per release: один «жадный» релиз не должен блокировать
        # репликацию остальных недокачанных моделей.
        self._last_replication: dict[str, float] = {}
        self._stats = {
            "probes": 0,
            "probe_failures": 0,
            "routes": 0,
            "reroutes": 0,
            "replicated_layers": 0,
            "seed_choices": 0,
        }

    # ---------- telemetry ----------
    def set_local_addresses(self, *addresses: str) -> None:
        with self._lock:
            for address in addresses:
                if address:
                    self._local_addresses.add(_norm(address))

    def _is_local(self, address: str) -> bool:
        key = _norm(address)
        return any(
            key == local or key.endswith(":" + local.rsplit(":", 1)[-1]) and local in key
            for local in self._local_addresses
        )

    def _event(self, kind: str, message: str, **extra: Any) -> None:
        item = {"ts": time.time(), "kind": kind, "message": str(message)}
        item.update(extra)
        with self._lock:
            self._events.append(item)
            self._events = self._events[-80:]
        if self.bus is not None:
            try:
                self.bus.publish("orchestrator", item)
            except Exception:
                pass

    def observe(self, peer: PeerInfo) -> PeerInfo:
        """Слить свежие метрики пира в телеметрию оркестратора."""
        key = _norm(peer.address)
        if not key:
            return peer
        with self._lock:
            current = self._telemetry.get(key)
            if current is None:
                data = PeerInfo(**peer.__dict__)
                self._telemetry[key] = data
                return data
            # Не затираем известные слои пустым объявлением. ERR-05: probe —
            # авторитетный снимок всех релизов узла, его непустой список слоёв
            # заменяет телеметрию: иначе слой, удалённый владельцем, после
            # union навсегда оставался доступным и давал вечные 404. DHT/LAN
            # объявления приходят по одному релизу — для них остаётся union.
            if peer.source == "probe":
                if peer.layers:
                    current.layers = sorted(set(peer.layers))
                if peer.layers_memory:
                    current.layers_memory = sorted(set(peer.layers_memory))
            elif peer.layers or peer.layers_memory:
                current.layers = sorted(set(peer.layers) | set(current.layers))
                current.layers_memory = sorted(
                    set(peer.layers_memory) | set(current.layers_memory)
                )
            current.client = peer.client or current.client
            current.dl_speed = peer.dl_speed or current.dl_speed
            current.ul_speed = peer.ul_speed or current.ul_speed
            if peer.latency_ms > 0:
                # Свежий замер важнее старого: иначе «медленный» узел навсегда
                # остаётся медленным после одного плохого пинга.
                if current.latency_ms > 0:
                    current.latency_ms = round(
                        current.latency_ms * 0.5 + float(peer.latency_ms) * 0.5, 3
                    )
                else:
                    current.latency_ms = float(peer.latency_ms)
            current.reputation = peer.reputation or current.reputation
            if peer.queue_depth or not current.queue_depth:
                current.queue_depth = peer.queue_depth
            if peer.load or not current.load:
                current.load = peer.load
            current.bandwidth_mbps = peer.bandwidth_mbps or current.bandwidth_mbps
            current.alive = bool(peer.alive)
            if peer.alive:
                # Успешный пинг/ответ снимает прошлые сбои, иначе узел выглядит
                # вечно сломанным после временной сетевой ошибки.
                current.failures = max(0, int(peer.failures or 0))
            else:
                current.failures = max(current.failures, int(peer.failures or 0))
            current.node_id = peer.node_id or current.node_id
            current.source = peer.source or current.source
            current.last_seen = max(current.last_seen, peer.last_seen or time.time())
            if peer.release_totals:
                current.release_totals.update(
                    {str(key): int(value) for key, value in peer.release_totals.items()}
                )
            if peer.release_shares:
                current.release_shares.update(
                    {str(key): float(value) for key, value in peer.release_shares.items()}
                )
            if peer.release_memory_shares:
                current.release_memory_shares.update(
                    {
                        str(key): float(value)
                        for key, value in peer.release_memory_shares.items()
                    }
                )
            if peer.last_reason:
                current.last_reason = peer.last_reason
            return PeerInfo(**current.__dict__)

    def _reputation(self, address: str) -> int:
        if self._reputation_provider is not None:
            try:
                return int(self._reputation_provider(address))
            except Exception:
                return 0
        if self.ledger is not None:
            try:
                return int(self.ledger.reputation(address, self.settings.mesh_secret))
            except Exception:
                return 0
        return 0

    def merge_peers(self, peers: list[PeerInfo]) -> list[PeerInfo]:
        """Объединить объявления пиров с последней телеметрией пингов."""
        result: dict[str, PeerInfo] = {}
        for peer in peers:
            key = _norm(peer.address)
            if not key or self._is_local(peer.address):
                continue
            if not peer.reputation:
                peer.reputation = self._reputation(peer.address)
            observed = self.observe(peer)
            result[key] = observed
        with self._lock:
            for key, peer in self._telemetry.items():
                if key not in result and peer.last_seen and time.time() - peer.last_seen < 120:
                    result[key] = PeerInfo(**peer.__dict__)
        return sorted(result.values(), key=lambda item: (_norm(item.address)))

    def probe(self, address: str) -> dict[str, Any] | None:
        """Пинговать клон слоя; обновить RTT, очередь, загрузку и память."""
        if self.remote is None or not address:
            return None
        started = time.perf_counter()
        try:
            info = self.remote.probe(address)
        except Exception as exc:
            self.mark_failure(address, str(exc))
            return None
        elapsed = (time.perf_counter() - started) * 1000.0
        latency = float(info.get("latency_ms", elapsed) or elapsed)
        layers: list[int] = []
        memory: list[int] = []
        release_totals: dict[str, int] = {}
        release_shares: dict[str, float] = {}
        release_memory_shares: dict[str, float] = {}
        releases = info.get("releases") or {}
        details = info.get("layers") or {}
        raw_totals = info.get("release_totals") or {}
        if isinstance(raw_totals, dict):
            for release_id, value in raw_totals.items():
                try:
                    release_totals[str(release_id)] = max(0, int(value))
                except (TypeError, ValueError):
                    continue
        if isinstance(releases, dict):
            for indices in releases.values():
                if isinstance(indices, list):
                    layers.extend(int(value) for value in indices if isinstance(value, int))
        if isinstance(details, dict):
            for release_id, state in details.items():
                if not isinstance(state, dict):
                    continue
                disk = [
                    int(value)
                    for value in state.get("disk", []) or []
                    if isinstance(value, (int, float))
                ]
                warm = [
                    int(value)
                    for value in state.get("memory", []) or []
                    if isinstance(value, (int, float))
                ]
                layers.extend(disk)
                memory.extend(warm)
                total = release_totals.get(str(release_id), 0) or len(set(disk) | set(warm))
                if total > 0:
                    release_shares[str(release_id)] = round(
                        len(set(disk)) / total, 4
                    )
                    release_memory_shares[str(release_id)] = round(
                        len(set(warm)) / total, 4
                    )
                    release_totals[str(release_id)] = int(total)
        peer = PeerInfo(
            address=address,
            client=f"TorrAi-node/{str(info.get('node_id', ''))[:8]}",
            layers=sorted(set(layers)),
            layers_memory=sorted(set(memory)),
            latency_ms=latency,
            reputation=self._reputation(address),
            queue_depth=float(info.get("queue_depth", 0.0) or 0.0),
            load=float(info.get("load", 0.0) or 0.0),
            bandwidth_mbps=float(info.get("bandwidth_mbps", 0.0) or 0.0),
            alive=True,
            node_id=str(info.get("node_id", "") or ""),
            source="probe",
            release_totals=release_totals,
            release_shares=release_shares,
            release_memory_shares=release_memory_shares,
            last_reason=f"пинг {latency:.1f} мс",
        )
        with self._lock:
            self._stats["probes"] += 1
        self.observe(peer)
        # Уже собранный список тёплых слоёв, а не повторный разбор ответа.
        self._publish_telemetry(address, info, latency, peer.layers_memory)
        return {
            "address": address,
            "latency_ms": latency,
            "queue_depth": peer.queue_depth,
            "load": peer.load,
            "layers": peer.layers,
            "layers_memory": peer.layers_memory,
            "node_id": peer.node_id,
            "info": info,
        }

    def _publish_telemetry(
        self,
        address: str,
        info: dict[str, Any],
        latency: float,
        memory_layers: list[int] | None = None,
    ) -> None:
        if self.discovery is None:
            return
        updater = getattr(self.discovery, "update_telemetry", None)
        if updater is None:
            return
        if memory_layers is None:
            memory_layers = [
                int(value)
                for value in (info.get("_memory_layers") or [])
                if isinstance(value, (int, float))
            ]
        try:
            updater(
                address,
                latency_ms=latency,
                queue_depth=float(info.get("queue_depth", 0.0) or 0.0),
                load=float(info.get("load", 0.0) or 0.0),
                layers_memory=memory_layers,
                bandwidth_mbps=float(info.get("bandwidth_mbps", 0.0) or 0.0),
                alive=True,
            )
        except Exception:
            pass

    def mark_failure(self, address: str, reason: str = "") -> None:
        key = _norm(address)
        with self._lock:
            self._stats["probe_failures"] += 1
            peer = self._telemetry.get(key)
            if peer is None:
                peer = PeerInfo(address=address, last_reason=reason)
                self._telemetry[key] = peer
            peer.alive = False
            peer.failures += 1
            peer.last_reason = f"недоступен: {reason}"[:160]
        if self.discovery is not None:
            updater = getattr(self.discovery, "update_telemetry", None)
            if updater is not None:
                try:
                    updater(address, alive=False)
                except Exception:
                    pass
        self._event("clone-down", f"клон {address} недоступен: {reason}", address=address)

    def mark_success(self, address: str, *, latency_ms: float = 0.0) -> None:
        key = _norm(address)
        with self._lock:
            peer = self._telemetry.get(key)
            if peer is None:
                peer = PeerInfo(address=address)
                self._telemetry[key] = peer
            peer.alive = True
            peer.failures = 0
            if latency_ms > 0:
                peer.latency_ms = float(latency_ms)
            peer.last_seen = time.time()

    def peer(self, address: str) -> PeerInfo | None:
        with self._lock:
            found = self._telemetry.get(_norm(address))
            return PeerInfo(**found.__dict__) if found else None

    # ---------- clone replication ----------
    def _target(self, counts: list[int]) -> int:
        minimum = max(0, int(getattr(self.settings, "layer_replication_target", 2) or 0))
        maximum = max(minimum, int(getattr(self.settings, "layer_replication_max_target", 8) or minimum))
        if not counts:
            return minimum
        mean = sum(counts) / len(counts)
        target = max(minimum, int(math.floor(mean + 0.5)))
        return min(maximum, target)

    def _demand_for(self, release_id: str, index: int) -> float:
        with self._lock:
            value = self._demand.get((release_id, index))
        if not value:
            return 0.0
        count, stamp = value
        age = max(0.0, time.time() - stamp)
        return float(count) * math.exp(-age / 300.0)

    def _demand_count(self, release_id: str, index: int) -> int:
        """Число недавних запросов слоя (без затухания, но с TTL)."""
        with self._lock:
            value = self._demand.get((release_id, index))
        if not value:
            return 0
        count, stamp = value
        if time.time() - stamp > 600.0:
            return 0
        return max(0, int(count))

    def clone_states(
        self, entry: TorrentEntry, peers: list[PeerInfo] | None = None
    ) -> list[CloneState]:
        merged = self.merge_peers(
            list(peers) if peers is not None else self._discovered_peers(entry)
        )
        local = set(local_ready_layers(entry))
        counts: list[int] = []
        per_layer: list[tuple[Any, list[PeerInfo]]] = []
        for layer in entry.manifest.layers:
            # Только живые клоны считаются копиями: недоступный узел с
            # объявленным слоем не должен снижать дефицит репликации.
            holders = [
                peer for peer in merged if peer.alive and peer.has_layer(layer.index)
            ]
            per_layer.append((layer, holders))
            counts.append(len(holders) + (1 if layer.index in local else 0))
        base_target = self._target(counts)
        minimum = max(
            0, int(getattr(self.settings, "layer_replication_target", 2) or 0)
        )
        maximum = max(
            minimum,
            int(
                getattr(
                    self.settings,
                    "layer_replication_max_target",
                    max(base_target, minimum),
                )
                or base_target
            ),
        )
        hot_threshold = float(
            getattr(self.settings, "hot_layer_demand_threshold", 2.0) or 0.0
        )
        load_threshold = float(
            getattr(self.settings, "hot_layer_load_threshold", 0.75) or 0.0
        )
        states: list[CloneState] = []
        for layer, holders in per_layer:
            sorted_holders = sorted(
                holders,
                key=lambda item: (
                    item.layer_cost_ms(layer.index, self.settings, entry.id),
                    item.address,
                ),
            )
            best = sorted_holders[0] if sorted_holders else None
            memory_holders = [
                peer.address for peer in sorted_holders if peer.has_layer(layer.index, memory_only=True)
            ]
            clones = len(holders) + (1 if layer.index in local else 0)
            demand = self._demand_for(entry.id, layer.index)
            demand_hot = (
                hot_threshold > 0
                and self._demand_count(entry.id, layer.index) >= hot_threshold
            )
            mean_load = (
                sum(max(0.0, min(1.0, float(peer.load or 0.0))) for peer in holders)
                / len(holders)
                if holders
                else 0.0
            )
            overloaded = load_threshold > 0 and mean_load >= load_threshold
            # Горячий слой получает повышенную цель репликации: спрос и
            # перегрузка важнее формального равенства клонов, но не выше
            # максимума настроек.
            target = base_target
            if demand_hot or overloaded:
                demand_boost = (
                    max(1, int(math.ceil(demand / 2.0))) if demand_hot else 0
                )
                target = min(
                    maximum,
                    base_target + max(1, demand_boost),
                )
            target = max(minimum, target)
            states.append(
                CloneState(
                    index=layer.index,
                    name=layer.name,
                    critical=layer.critical,
                    local=layer.index in local,
                    local_memory=bool(layer.index in local and entry.runtime_loaded),
                    clones=clones,
                    memory_clones=len(memory_holders)
                    + (1 if layer.index in local and entry.runtime_loaded else 0),
                    target=target,
                    deficit=max(0, target - clones),
                    demand=demand,
                    holders=[peer.address for peer in sorted_holders],
                    memory_holders=memory_holders,
                    best_peer=best.address if best else "",
                    best_ping_ms=float(best.latency_ms) if best else 0.0,
                    best_cost_ms=(
                        float(best.layer_cost_ms(layer.index, self.settings, entry.id))
                        if best
                        else 0.0
                    ),
                    load=mean_load,
                    hot=demand_hot or overloaded,
                    overloaded=overloaded,
                )
            )
        return states

    def download_order(
        self, entry: TorrentEntry, peers: list[PeerInfo] | None = None
    ) -> list[int]:
        """R7 + редкость + дефицит клонов + спрос на инференс."""
        states = {state.index: state for state in self.clone_states(entry, peers)}
        layers = list(entry.manifest.layers)

        def sort_key(layer) -> tuple:
            state = states.get(layer.index)
            if state is None:
                return (1, 0, 0.0, 0, layer.index)
            critical_first = 0 if layer.critical and not state.local else 1
            return (
                critical_first,
                -state.deficit,
                -state.demand,
                state.clones,
                layer.index,
            )

        return [layer.index for layer in sorted(layers, key=sort_key)]

    def replication_candidates(
        self, entry: TorrentEntry, peers: list[PeerInfo] | None = None
    ) -> list[CloneState]:
        """Слои, которые стоит дотянуть локально как новые клоны."""
        states = self.clone_states(entry, peers)
        result = [
            state
            for state in states
            # Без живого держателя слой нельзя скачать как новый клон.  Он
            # останется в снимке как дефицит и станет кандидатом, когда DHT
            # или LAN обнаружит хотя бы один источник.
            if state.holders
            and not state.local
            and (state.deficit > 0 or state.critical)
        ]
        return sorted(result, key=lambda state: state.priority_score, reverse=True)

    def select_seed(
        self,
        entry: TorrentEntry,
        index: int,
        peers: list[PeerInfo] | None = None,
        *,
        purpose: str = "download",
    ) -> SeedChoice | None:
        """Выбрать сид по стоимости пути, а не случайно."""
        if index < 0 or index >= len(entry.manifest.layers):
            return None
        merged = self.merge_peers(
            list(peers) if peers is not None else self._discovered_peers(entry)
        )
        candidates = [
            peer for peer in merged if peer.alive and peer.has_layer(index)
        ]
        if purpose == "replication" and candidates:
            # ERR-03: не выбираем для репликации пира, недавно отказавшего
            # именно по этому слою (cooldown в auto_replicate), даже если
            # свежая реклама снова подняла его alive-флаг.
            now_retry = time.time()
            with self._lock:
                cooling = {
                    addr
                    for (rel_id, idx, addr), until in self._peer_layer_retry.items()
                    if rel_id == entry.id and idx == index and until > now_retry
                }
            if cooling:
                candidates = [
                    peer for peer in candidates if _norm(peer.address) not in cooling
                ]
        if not candidates:
            return None
        usage_penalty = float(
            getattr(self.settings, "seed_usage_penalty_ms", 2.0) or 0.0
        )
        now = time.time()
        with self._lock:
            usage = {
                peer.address: self._seed_usage.get((entry.id, index, peer.address), (0, 0.0))[0]
                for peer in candidates
            }
        candidates.sort(
            key=lambda peer: (
                peer.layer_cost_ms(index, self.settings, entry.id)
                + usage.get(peer.address, 0) * usage_penalty,
                -int(peer.has_layer(index, memory_only=True)),
                peer.address,
            )
        )
        best = candidates[0]
        with self._lock:
            count, _ = self._seed_usage.get((entry.id, index, best.address), (0, now))
            self._seed_usage[(entry.id, index, best.address)] = (count + 1, now)
            if len(self._seed_usage) > 2048:
                cutoff = now - 300.0
                for key, (_, stamp) in list(self._seed_usage.items()):
                    if stamp < cutoff:
                        self._seed_usage.pop(key, None)
        reason = (
            f"пинг {best.latency_ms:.1f} мс · "
            f"{'RAM/VRAM' if best.has_layer(index, memory_only=True) else 'диск'} · "
            f"очередь {best.queue_depth:.0f} · загрузка {best.load * 100:.0f}% · "
            f"полоса {best.bandwidth_mbps:.1f} Мбит/с · "
            f"готовность модели {float(best.release_shares.get(entry.id, 0.0)) * 100:.0f}% · "
            f"репутация {best.reputation} · кандидатов {len(candidates)}"
        )
        choice = SeedChoice(
            peer=best,
            index=index,
            cost_ms=best.layer_cost_ms(index, self.settings, entry.id),
            reason=reason,
            candidates=len(candidates),
        )
        self.record_seed(entry.id, index, best.address, reason, purpose=purpose)
        return choice

    def record_seed(
        self,
        release_id: str,
        index: int,
        address: str,
        reason: str,
        *,
        purpose: str = "download",
    ) -> None:
        item = {
            "ts": time.time(),
            "release_id": release_id,
            "layer": index,
            "address": address,
            "reason": reason,
            "purpose": purpose,
        }
        with self._lock:
            self._stats["seed_choices"] += 1
            self._seeds.append(item)
            self._seeds = self._seeds[-60:]

    def auto_replicate(
        self,
        entry: TorrentEntry,
        peers: list[PeerInfo] | None = None,
        *,
        fetcher: Callable[[TorrentEntry, int, PeerInfo], bool] | None = None,
        max_layers: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Дотянуть дефицитные слои и начать отдавать их как новые клоны."""
        if not getattr(self.settings, "auto_replicate_layers", True) or fetcher is None:
            return {"fetched": [], "skipped": [], "errors": []}
        now = time.monotonic()
        interval = max(1.0, float(getattr(self.settings, "replication_interval_s", 20.0) or 20.0))
        with self._lock:
            previous = self._last_replication.get(entry.id)
            if not force and previous is not None and now - previous < interval:
                return {"fetched": [], "skipped": [], "errors": [], "throttled": True}
            self._last_replication[entry.id] = now
            if len(self._last_replication) > 256:
                cutoff = now - max(interval * 4.0, 300.0)
                for release_id, stamp in list(self._last_replication.items()):
                    if stamp < cutoff:
                        self._last_replication.pop(release_id, None)
        limit = max_layers if max_layers is not None else int(
            getattr(self.settings, "replication_max_layers", 4) or 4
        )
        fetched: list[int] = []
        skipped: list[int] = []
        errors: list[str] = []
        for state in self.replication_candidates(entry, peers):
            if len(fetched) >= limit:
                break
            retry_at = self._retry_after.get((entry.id, state.index), 0.0)
            if retry_at > time.time() and not force:
                skipped.append(state.index)
                continue
            choice = self.select_seed(entry, state.index, peers, purpose="replication")
            if choice is None:
                skipped.append(state.index)
                continue
            try:
                ok = bool(fetcher(entry, state.index, choice.peer))
            except Exception as exc:
                ok = False
                errors.append(f"слой {state.index}: {exc}")
            if ok:
                fetched.append(state.index)
                self.mark_success(
                    choice.peer.address, latency_ms=choice.peer.latency_ms
                )
                with self._lock:
                    self._stats["replicated_layers"] += 1
                    self._retry_after.pop((entry.id, state.index), None)
                    peer_key = (entry.id, state.index, _norm(choice.peer.address))
                    self._peer_layer_retry.pop(peer_key, None)
                    self._peer_layer_failures.pop(peer_key, None)
                self._event(
                    "replicate",
                    f"слой {state.index} дотянут как клон от {choice.peer.address}: {choice.reason}",
                    release_id=entry.id,
                    layer=state.index,
                    address=choice.peer.address,
                )
            else:
                retry = max(5.0, float(getattr(self.settings, "replication_retry_s", 90.0) or 90.0))
                self._retry_after[(entry.id, state.index)] = time.time() + retry
                # ERR-03: персональный cooldown пира по слою растёт экспоненциально
                # (база — replication_retry_s, потолок — час); сброс — только
                # успешной отдачей этого слоя этим пиром (ветка выше).
                peer_key = (entry.id, state.index, _norm(choice.peer.address))
                with self._lock:
                    streak = self._peer_layer_failures.get(peer_key, 0) + 1
                    self._peer_layer_failures[peer_key] = streak
                    cooldown = min(retry * (2 ** min(streak - 1, 6)), 3600.0)
                    self._peer_layer_retry[peer_key] = time.time() + cooldown
                    if len(self._peer_layer_retry) > 2048:
                        cutoff = time.time()
                        for key, until in list(self._peer_layer_retry.items()):
                            if until <= cutoff:
                                self._peer_layer_retry.pop(key, None)
                                self._peer_layer_failures.pop(key, None)
                self.mark_failure(choice.peer.address, f"не отдал слой {state.index}")
        return {"fetched": fetched, "skipped": skipped, "errors": errors}

    # ---------- routing ----------
    def plan_route(
        self,
        entry: TorrentEntry,
        peers: list[PeerInfo] | None = None,
        *,
        local_only: bool = False,
        previous: InferencePlan | None = None,
        failed_nodes: set[str] | None = None,
        reroute: bool = False,
    ) -> InferencePlan:
        merged = self.merge_peers(
            list(peers) if peers is not None else self._discovered_peers(entry)
        )
        plan = build_plan(
            entry,
            merged,
            self.settings,
            local_only,
            previous=previous,
            failed_nodes=failed_nodes,
        )
        for index in plan.remote_layers:
            with self._lock:
                count, _ = self._demand.get((entry.id, index), (0, 0.0))
                self._demand[(entry.id, index)] = (int(count) + 1, time.time())
        item = {
            "ts": time.time(),
            "release_id": entry.id,
            "ready": plan.ready,
            "reason": plan.reason,
            "route_reason": plan.route_reason,
            "ping_ms": plan.route_ping_ms,
            "cost_ms": plan.total_cost_ms,
            "local_layers": list(plan.local_layers),
            "remote_layers": list(plan.remote_layers),
            "hops": [hop.__dict__ for hop in plan.route],
            "reroute": bool(reroute),
            "failed_nodes": sorted(failed_nodes or []),
        }
        with self._lock:
            self._stats["routes"] += 1
            if reroute:
                self._stats["reroutes"] += 1
            self._routes.append(item)
            self._routes = self._routes[-40:]
        if reroute:
            self._event(
                "reroute",
                f"маршрут перестроен: {plan.route_reason}",
                release_id=entry.id,
            )
        return plan

    def reroute(
        self,
        entry: TorrentEntry,
        peers: list[PeerInfo] | None,
        previous: InferencePlan,
        *,
        failed_nodes: set[str] | None = None,
    ) -> InferencePlan:
        return self.plan_route(
            entry,
            peers,
            previous=previous,
            failed_nodes=failed_nodes,
            reroute=True,
        )

    def plan_health(self, plan: InferencePlan) -> dict[str, Any]:
        """Проверить живой маршрут: отвал клона или рост пинга выше порога."""
        failed: list[str] = []
        slow: list[str] = []
        limit = float(getattr(self.settings, "max_hop_latency_ms", 0.0) or 0.0)
        for hop in plan.route:
            if not hop.remote:
                continue
            peer = self.peer(hop.node)
            if peer is None:
                # Узел мог исчезнуть из discovery; это не приговор, пока не
                # будет явного отказа RPC, но телеметрия должна быть видна.
                continue
            if not peer.alive:
                failed.append(hop.node)
            elif limit > 0 and peer.latency_ms > limit:
                slow.append(hop.node)
        return {
            "ok": not failed and not slow,
            "failed": failed,
            "slow": slow,
            "reason": (
                "клон исчез: " + ", ".join(failed)
                if failed
                else "пинг выше порога: " + ", ".join(slow)
                if slow
                else ""
            ),
        }

    def _discovered_peers(self, entry: TorrentEntry | None) -> list[PeerInfo]:
        if self.discovery is None:
            return []
        try:
            if entry is not None:
                return list(self.discovery.peers(entry.id))
            return []
        except Exception:
            return []

    # ---------- observation ----------
    def snapshot(
        self,
        entry: TorrentEntry | None = None,
        peers: list[PeerInfo] | None = None,
        *,
        queues: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        merged = self.merge_peers(
            list(peers) if peers is not None else (self._discovered_peers(entry) if entry else [])
        )
        layers = self.clone_states(entry, merged) if entry is not None else []
        with self._lock:
            routes = list(self._routes[-12:])
            seeds = list(self._seeds[-12:])
            events = list(self._events[-30:])
            stats = dict(self._stats)
        return {
            "generated_at": time.time(),
            "release_id": entry.id if entry else "",
            "model": model_completeness(entry) if entry is not None else {},
            "layers": [state.to_dict() for state in layers],
            "peers": [
                {
                    "address": peer.address,
                    "node_id": peer.node_id,
                    "client": peer.client,
                    "alive": peer.alive,
                    "latency_ms": round(float(peer.latency_ms), 3),
                    "queue_depth": peer.queue_depth,
                    "load": peer.load,
                    "bandwidth_mbps": peer.bandwidth_mbps,
                    "reputation": peer.reputation,
                    "layers": sorted(peer.layers),
                    "memory_layers": sorted(peer.layers_memory),
                    "release_totals": dict(peer.release_totals),
                    "release_shares": {
                        key: round(float(value), 4)
                        for key, value in peer.release_shares.items()
                    },
                    "release_memory_shares": {
                        key: round(float(value), 4)
                        for key, value in peer.release_memory_shares.items()
                    },
                    "failures": int(peer.failures),
                    "source": peer.source,
                    "last_reason": peer.last_reason,
                }
                for peer in sorted(
                    merged,
                    key=lambda item: (not item.alive, item.latency_ms, item.address),
                )
            ],
            "routes": routes,
            "seeds": seeds,
            "events": events,
            "queues": queues or {},
            "thresholds": {
                "max_hop_latency_ms": self.settings.max_hop_latency_ms,
                "route_ping_budget_ms": self.settings.route_ping_budget_ms,
                "max_remote_hops": self.settings.max_remote_hops,
                "layer_replication_target": self.settings.layer_replication_target,
                "prefer_local_ping_ms": self.settings.prefer_local_ping_ms,
            },
            "stats": stats,
        }
