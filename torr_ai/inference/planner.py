"""R8-R11: ping-cost aware layer routing and readiness.

The planner is intentionally pure: it receives a torrent entry, live peer
telemetry and settings, then returns an :class:`InferencePlan`.  Cost is not
just latency: queue depth, node load, reputation and the difference between a
layer on disk and a layer already resident in RAM/VRAM are part of the price.
Keeping this module side-effect free makes the route reproducible in tests and
lets the logical orchestrator rebuild it when telemetry changes.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..core.models import PeerInfo, PieceStatus, RouteHop, Settings, TorrentEntry
from ..core.rules import can_run


@dataclass
class InferencePlan:
    entry_id: str
    ready: bool
    reason: str = ""
    local_layers: list[int] = field(default_factory=list)
    remote_layers: list[int] = field(default_factory=list)
    route: list[RouteHop] = field(default_factory=list)
    estimated_rtt_ms: float = 0.0
    # Дополнительная телеметрия маршрута (совместимо со старым to_dict).
    total_cost_ms: float = 0.0
    # Чистый сетевой RTT маршрута без штрафов за очередь/нагрузку/диск.
    route_ping_ms: float = 0.0
    route_reason: str = ""
    completeness: dict = field(default_factory=dict)
    local_memory_layers: list[int] = field(default_factory=list)
    missing_layers: list[int] = field(default_factory=list)
    remote_hops: int = 0
    # Карта «слой -> основной узел» и запасные клоны для перестроения R16.
    remote_nodes: dict[int, str] = field(default_factory=dict)
    fallback_nodes: dict[int, list[str]] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "entry_id": self.entry_id,
            "ready": self.ready,
            "reason": self.reason,
            "local_layers": self.local_layers,
            "remote_layers": self.remote_layers,
            "route": [r.__dict__ for r in self.route],
            "estimated_rtt_ms": self.estimated_rtt_ms,
            "total_cost_ms": self.total_cost_ms,
            "route_ping_ms": self.route_ping_ms,
            "route_reason": self.route_reason,
            "completeness": dict(self.completeness),
            "local_memory_layers": list(self.local_memory_layers),
            "missing_layers": list(self.missing_layers),
            "remote_hops": self.remote_hops,
            "remote_nodes": {str(k): v for k, v in self.remote_nodes.items()},
        }

    def remote_node(self, index: int) -> str:
        return self.remote_nodes.get(index, "")

    def apply_routing(self, other: "InferencePlan") -> None:
        """Replace live routing in-place so an adapter can keep the same plan.

        The distributed adapter reads ``local_layers``/``remote_layers`` and
        ``remote_node()`` for every layer, which allows the gateway watcher to
        rebuild a route mid-generation without restarting the request.
        """
        self.ready = other.ready
        self.reason = other.reason
        self.local_layers = list(other.local_layers)
        self.remote_layers = list(other.remote_layers)
        self.route = list(other.route)
        self.estimated_rtt_ms = other.estimated_rtt_ms
        self.total_cost_ms = other.total_cost_ms
        self.route_ping_ms = other.route_ping_ms
        self.route_reason = other.route_reason
        self.completeness = dict(other.completeness)
        self.local_memory_layers = list(other.local_memory_layers)
        self.missing_layers = list(other.missing_layers)
        self.remote_hops = other.remote_hops
        self.remote_nodes = dict(other.remote_nodes)
        self.fallback_nodes = {k: list(v) for k, v in other.fallback_nodes.items()}


def _layer_local(entry: TorrentEntry, layer) -> bool:
    indices = list(range(layer.piece_start, min(layer.piece_end + 1, len(entry.pieces))))
    return bool(indices) and all(entry.pieces[i] == PieceStatus.VERIFIED for i in indices)


def local_ready_layers(entry: TorrentEntry) -> list[int]:
    """Слои, полностью проверенные локально и пригодные к исполнению."""
    return [layer.index for layer in entry.manifest.layers if _layer_local(entry, layer)]


def model_completeness(entry: TorrentEntry) -> dict:
    """Доля модели, доступная локально: куски, слои и «тёплые» слои."""
    total_layers = len(entry.manifest.layers)
    local = local_ready_layers(entry)
    warm = list(local) if entry.runtime_loaded else []
    pieces_total = len(entry.pieces)
    pieces_verified = sum(1 for piece in entry.pieces if piece == PieceStatus.VERIFIED)
    layer_fraction = len(local) / total_layers if total_layers else float(entry.progress >= 0.999)
    piece_fraction = pieces_verified / pieces_total if pieces_total else float(entry.progress)
    return {
        "release_id": entry.id,
        "progress": round(float(entry.progress), 4),
        "piece_fraction": round(piece_fraction, 4),
        "layer_fraction": round(layer_fraction, 4),
        "layers_total": total_layers,
        "layers_local": len(local),
        "layers_warm": len(warm),
        "complete": bool(total_layers and len(local) == total_layers)
        or (not total_layers and entry.progress >= 0.999),
    }


def _normalize(value: str) -> str:
    return str(value or "").split("://", 1)[-1].rstrip("/").strip()


def _candidate_peers(
    layer, peers: list[PeerInfo], settings: Settings, failed: set[str]
) -> list[PeerInfo]:
    result: list[PeerInfo] = []
    for peer in peers:
        if not getattr(peer, "alive", True):
            continue
        if not peer.has_layer(layer.index):
            continue
        if _normalize(peer.address) in failed:
            continue
        limit = float(getattr(settings, "max_hop_latency_ms", 0.0) or 0.0)
        if limit > 0 and float(peer.latency_ms or 0.0) > limit:
            continue
        result.append(peer)
    return result


def _local_cost(entry: TorrentEntry, settings: Settings) -> float:
    if entry.runtime_loaded:
        return 0.0
    return max(0.0, float(getattr(settings, "cold_layer_penalty_ms", 4.0) or 0.0))


def _previous_node(previous: InferencePlan | None, index: int) -> str:
    if previous is None:
        return ""
    if index in previous.remote_layers:
        return previous.remote_node(index)
    return "local"


def build_plan(
    entry: TorrentEntry,
    peers: list[PeerInfo],
    settings: Settings,
    local_only: bool = False,
    *,
    previous: InferencePlan | None = None,
    failed_nodes: set[str] | None = None,
) -> InferencePlan:
    """Построить цепочку слоёв с минимальной суммарной стоимостью прыжков.

    Локальные проверенные слои всегда исполняются локально (R8): если модель
    скачана почти целиком, узел берёт длинный локальный сегмент, а из сети
    забирает только недостающие слои. Среди удалённых клонов выбирается не
    случайный сид, а комбинация с минимальным пингом, очередью, загрузкой и
    штрафом за холодный диск.
    """
    ready, reason = can_run(entry, settings, peers)
    failed = {_normalize(value) for value in (failed_nodes or set())}
    local_set = set(local_ready_layers(entry))
    local_memory = set(local_set) if entry.runtime_loaded else set()
    assignments: list[dict] = []
    used_remote: set[str] = set()
    previous_node = ""
    missing: list[int] = []
    total_cost = 0.0
    network_ping = 0.0
    remote_hops = 0

    for layer in entry.manifest.layers:
        if layer.index in local_set:
            cost = _local_cost(entry, settings)
            assignments.append(
                {
                    "kind": "local",
                    "node": "local",
                    "index": layer.index,
                    "latency": 0.0,
                    "cost": cost,
                    "warm": layer.index in local_memory,
                }
            )
            total_cost += cost
            previous_node = "local"
            continue

        candidates = _candidate_peers(layer, peers, settings, failed)
        if local_only or not candidates:
            missing.append(layer.index)
            continue

        def candidate_cost(peer: PeerInfo) -> float:
            cost = peer.layer_cost_ms(layer.index, settings, entry.id)
            previous_for_layer = _previous_node(previous, layer.index)
            if previous_for_layer and previous_for_layer == peer.address:
                # R11: сохранить KV-кэш на активном узле, если это не дороже
                # критической деградации задержки.
                cost = max(0.05, cost - float(settings.route_transition_ms) * 0.5)
            if previous_node and previous_node != peer.address:
                cost += max(0.0, float(settings.route_transition_ms))
            if float(peer.latency_ms or 0.0) >= float(settings.prefer_local_ping_ms or 0.0) > 0:
                # При плохой сети явно предпочитаем уже скачанное локально:
                # удалённый слой получает дополнительный штраф.
                cost += max(0.0, float(settings.prefer_local_ping_ms)) * 0.25
            return cost

        viable: list[tuple[float, PeerInfo]] = []
        for peer in candidates:
            is_new_remote = (
                peer.address not in used_remote
                and _normalize(peer.address) != _normalize(previous_node)
            )
            if (
                int(settings.max_remote_hops or 0) > 0
                and is_new_remote
                and len(used_remote) >= int(settings.max_remote_hops)
            ):
                continue
            viable.append((candidate_cost(peer), peer))
        if not viable:
            missing.append(layer.index)
            continue
        viable.sort(key=lambda item: (item[0], float(item[1].latency_ms), item[1].address))
        cost, peer = viable[0]
        if peer.address not in used_remote:
            used_remote.add(peer.address)
            remote_hops += 1
        assignments.append(
            {
                "kind": "remote",
                "node": peer.address,
                "index": layer.index,
                "latency": float(peer.latency_ms or 0.0),
                "cost": cost,
                "warm": peer.has_layer(layer.index, memory_only=True),
                "peer": peer,
            }
        )
        total_cost += cost
        network_ping += float(peer.latency_ms or 0.0)
        previous_node = peer.address

    # Запасные клоны нужны для мгновенного перестроения R16 без полного
    # пересчёта: адаптер переключится на следующий узел при отказе.
    fallbacks: dict[int, list[str]] = {}
    remote_nodes: dict[int, str] = {}
    for item in assignments:
        if item["kind"] != "remote":
            continue
        index = int(item["index"])
        remote_nodes[index] = str(item["node"])
        candidates = _candidate_peers(
            entry.manifest.layers[index], peers, settings, failed
        )
        candidates.sort(
            key=lambda p: (p.layer_cost_ms(index, settings, entry.id), p.address)
        )
        fallbacks[index] = [
            peer.address for peer in candidates if peer.address != item["node"]
        ][:3]

    # Группировка подряд идущих слоёв на одном узле; локальные слои — один хоп.
    route: list[RouteHop] = []
    local_items = [item for item in assignments if item["kind"] == "local"]
    if local_items:
        label = (
            f"слой {local_items[0]['index']}"
            if len(local_items) == 1
            else f"слои {local_items[0]['index']}-{local_items[-1]['index']}"
        )
        warm_all = all(bool(item["warm"]) for item in local_items)
        route.append(
            RouteHop(
                "локально",
                label,
                0.0,
                False,
                reason=(
                    "проверенные локальные слои · RAM/VRAM"
                    if warm_all
                    else "проверенные локальные слои · диск (прогрев при запуске)"
                ),
                cost_ms=round(sum(float(item["cost"]) for item in local_items), 3),
                memory_ready=warm_all,
            )
        )

    groups: list[dict] = []
    for item in assignments:
        if item["kind"] != "remote":
            continue
        if (
            groups
            and groups[-1]["node"] == item["node"]
            and groups[-1]["end"] + 1 == item["index"]
        ):
            groups[-1]["end"] = item["index"]
            groups[-1]["latency"] += float(item["latency"])
            groups[-1]["cost"] += float(item["cost"])
            groups[-1]["warm"] = groups[-1]["warm"] and bool(item["warm"])
            groups[-1]["queue"] = max(groups[-1]["queue"], float(item["peer"].queue_depth or 0.0))
            groups[-1]["load"] = max(groups[-1]["load"], float(item["peer"].load or 0.0))
            groups[-1]["node_id"] = item["peer"].node_id
        else:
            groups.append(
                {
                    "node": item["node"],
                    "start": item["index"],
                    "end": item["index"],
                    "latency": float(item["latency"]),
                    "cost": float(item["cost"]),
                    "warm": bool(item["warm"]),
                    "queue": float(item["peer"].queue_depth or 0.0),
                    "load": float(item["peer"].load or 0.0),
                    "node_id": item["peer"].node_id,
                }
            )
    for group in groups:
        label = (
            f"слой {group['start']}"
            if group["start"] == group["end"]
            else f"слои {group['start']}-{group['end']}"
        )
        reason_bits = [
            f"пинг {group['latency']:.1f} мс",
            "RAM/VRAM" if group["warm"] else "диск",
        ]
        if group["queue"]:
            reason_bits.append(f"очередь {group['queue']:.0f}")
        if group["load"]:
            reason_bits.append(f"загрузка {group['load'] * 100:.0f}%")
        route.append(
            RouteHop(
                group["node"],
                label,
                group["latency"],
                True,
                reason=" · ".join(reason_bits),
                cost_ms=round(group["cost"], 3),
                queue_depth=group["queue"],
                load=group["load"],
                memory_ready=group["warm"],
                node_id=group["node_id"],
            )
        )

    completeness = model_completeness(entry)
    local_layers = sorted(local_set)
    remote_layers = sorted(remote_nodes)
    budget = float(getattr(settings, "route_ping_budget_ms", 0.0) or 0.0)
    if missing:
        ready = False
        if not reason:
            reason = "R8: нет доступного клона слоёв: " + ", ".join(
                str(i) for i in missing[:6]
            )
    if budget > 0 and network_ping > budget:
        ready = False
        reason = (
            f"R10: сетевой пинг {network_ping:.1f} мс превышает бюджет "
            f"{budget:.1f} мс"
        )
    route_reason = (
        f"пинг {network_ping:.1f} мс · стоимость {total_cost:.1f} мс · "
        f"локально {len(local_layers)} · "
        f"RPC {len(remote_layers)} слоёв у {remote_hops} узлов"
    )
    if local_only:
        route_reason += " · локальный режим"
    if missing:
        route_reason += f" · нет клонов: {len(missing)}"
    return InferencePlan(
        entry_id=entry.id,
        ready=ready,
        reason=reason,
        local_layers=local_layers,
        remote_layers=remote_layers,
        route=route,
        estimated_rtt_ms=round(network_ping, 3),
        total_cost_ms=round(total_cost, 3),
        route_ping_ms=round(network_ping, 3),
        route_reason=route_reason,
        completeness=completeness,
        local_memory_layers=sorted(local_memory),
        missing_layers=missing,
        remote_hops=remote_hops,
        remote_nodes=remote_nodes,
        fallback_nodes=fallbacks,
    )
