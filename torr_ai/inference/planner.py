"""R8-R11: choose which layers run locally and which come from peers."""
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

    def to_dict(self) -> dict:
        return {
            "entry_id": self.entry_id,
            "ready": self.ready,
            "reason": self.reason,
            "local_layers": self.local_layers,
            "remote_layers": self.remote_layers,
            "route": [r.__dict__ for r in self.route],
            "estimated_rtt_ms": self.estimated_rtt_ms,
        }


def build_plan(
    entry: TorrentEntry,
    peers: list[PeerInfo],
    settings: Settings,
    local_only: bool = False,
) -> InferencePlan:
    ready, reason = can_run(entry, settings, peers)
    local: list[int] = []
    remote: list[int] = []
    route: list[RouteHop] = []
    rtt = 0.0
    remote_assignments: list[tuple[str, int, float]] = []
    for layer in entry.manifest.layers:
        indices = list(range(layer.piece_start, min(layer.piece_end + 1, len(entry.pieces))))
        is_local = bool(indices) and all(entry.pieces[i] == PieceStatus.VERIFIED for i in indices)
        if is_local:
            local.append(layer.index)
        else:
            holders = [p for p in peers if layer.index in p.layers and p.latency_ms <= settings.remote_layer_timeout_ms]
            # репутация снижает эффективную задержку, но не отменяет её полностью (R8/R12)
            holders.sort(
                key=lambda p: (
                    p.latency_ms * (1.0 - max(-5, min(10, p.reputation)) * 0.04),
                    p.latency_ms,
                )
            )
            if holders and not local_only:
                remote.append(layer.index)
                peer = holders[0]
                rtt += peer.latency_ms
                remote_assignments.append((peer.address, layer.index, peer.latency_ms))
    # group contiguous layers handled by the same node into a single route hop
    groups: list[dict] = []
    for node, layer_index, latency in remote_assignments:
        if groups and groups[-1]["node"] == node and groups[-1]["end"] + 1 == layer_index:
            groups[-1]["end"] = layer_index
        else:
            groups.append({"node": node, "start": layer_index, "end": layer_index, "latency": latency})
    for group in groups:
        label = f"слой {group['start']}" if group["start"] == group["end"] else f"слои {group['start']}-{group['end']}"
        route.append(RouteHop(group["node"], label, group["latency"], True))
    if local:
        label = f"слой {local[0]}" if len(local) == 1 else f"слои {local[0]}-{local[-1]}"
        route.insert(0, RouteHop("локально", label, 0.0, False))
    return InferencePlan(
        entry_id=entry.id,
        ready=ready,
        reason=reason,
        local_layers=local,
        remote_layers=remote,
        route=route,
        estimated_rtt_ms=rtt,
    )
