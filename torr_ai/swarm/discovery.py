"""LAN discovery of authenticated layer nodes (R12: ignore forged advertisements)."""
from __future__ import annotations

import hmac
import json
import socket
import struct
import threading
import time
import uuid
from dataclasses import dataclass, field

from ..core.models import PeerInfo, Settings
from ..inference.node import hmac_hex

AD_TTL_SECONDS = 12.0


def _canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


@dataclass
class LayerNodeInfo:
    node_id: str
    address: str
    release_id: str
    layers: set[int] = field(default_factory=set)
    last_seen: float = field(default_factory=time.time)
    latency_ms: float = 1.0
    valid: bool = True
    tls: bool = True
    ttl: float = AD_TTL_SECONDS
    source: str = "lan"
    pubkey: str = ""  # R25: Ed25519-ключ, которым подписано объявление
    # Телеметрия логического оркестратора: какие слои уже в RAM/VRAM, сколько
    # задач в очереди, насколько узел загружен и жив ли он.
    layers_memory: set[int] = field(default_factory=set)
    queue_depth: float = 0.0
    load: float = 0.0
    bandwidth_mbps: float = 0.0
    alive: bool = True

    @staticmethod
    def host_of(address: str) -> str:
        return address.split("://", 1)[-1] if "://" in address else address

    @staticmethod
    def address_key(address: str) -> str:
        """Полный ключ узла host:port без схемы (разные порты не сливаются)."""
        return LayerNodeInfo.host_of(str(address or "")).rstrip("/").lower()

    def as_peer(self, reputation: int | None = None) -> PeerInfo:
        return PeerInfo(
            address=self.address,
            client=f"TorrAi-node/{self.node_id[:6]}",
            layers=sorted(self.layers),
            layers_memory=sorted(self.layers_memory),
            dl_speed=0.0,
            ul_speed=8 * 1024 * 1024,
            latency_ms=self.latency_ms,
            reputation=reputation if reputation is not None else (5 if self.valid else -5),
            queue_depth=self.queue_depth,
            load=self.load,
            bandwidth_mbps=self.bandwidth_mbps,
            alive=self.alive,
            node_id=self.node_id,
            source=self.source,
            last_seen=self.last_seen,
        )


class LayerDiscovery:
    def __init__(
        self,
        settings: Settings,
        node_id: str | None = None,
        external_host: str = "",
        observer_key=None,
    ) -> None:
        self.settings = settings
        self.external_host = external_host
        self.observer_key = observer_key
        self.require_signed_ads = bool(
            getattr(settings, "require_signed_node_ads", False)
        )
        self.require_self_certified = bool(
            getattr(settings, "require_self_certified_node_ids", False)
        )
        if not node_id and self.require_self_certified and observer_key is not None:
            from ..trust.observer_key import node_id_for_pubkey

            node_id = node_id_for_pubkey(observer_key.public_hex)
        self.node_id = node_id or str(uuid.uuid4())
        self._pubkey_checker = None
        self._reputation_provider = None
        self._nodes: dict[str, LayerNodeInfo] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._socket: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def set_reputation_provider(self, provider) -> None:
        """Например, ``ReputationLedger.reputation``; вызывается для PeerInfo."""
        self._reputation_provider = provider

    def set_pubkey_checker(self, checker) -> None:
        """R25: ``checker(node_id, pubkey)`` — ключ объявления должен быть закреплён."""
        self._pubkey_checker = checker

    @staticmethod
    def local_ip() -> str:
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.connect(("8.8.8.8", 80))
            ip = probe.getsockname()[0]
            probe.close()
            return ip
        except OSError:
            return "127.0.0.1"

    def start(self) -> None:
        if not self.settings.discovery_enabled or self._thread and self._thread.is_alive():
            return
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", self.settings.discovery_port))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            sock.setsockopt(
                socket.IPPROTO_IP,
                socket.IP_ADD_MEMBERSHIP,
                struct.pack("4sl", socket.inet_aton(self.settings.discovery_multicast), socket.INADDR_ANY),
            )
            self._socket = sock
        except OSError:
            self._socket = None
        self._thread = threading.Thread(target=self._recv_loop, name="torr-ai-discovery", daemon=True)
        self._thread.start()

    def _recv_loop(self) -> None:
        if not self._socket:
            self._stop.wait(0.2)
            return
        self._socket.settimeout(0.5)
        while not self._stop.is_set():
            try:
                data, _ = self._socket.recvfrom(65535)
                self.announce(data)
            except socket.timeout:
                continue
            except OSError:
                break

    def _advertisement(
        self,
        release_id: str,
        layers: list[int],
        port: int,
        tls: bool | None = None,
        *,
        memory_layers: list[int] | None = None,
        queue_depth: float = 0.0,
        load: float = 0.0,
        bandwidth_mbps: float = 0.0,
    ) -> dict:
        host = self.external_host or self.settings.layer_node_host or self.local_ip()
        payload = {
            "node_id": self.node_id,
            "host": host,
            "port": int(port),
            "release": release_id,
            "layers": sorted(set(layers)),
            "tls": bool(self.settings.layer_node_tls if tls is None else tls),
            "ts": int(time.time()),
        }
        if memory_layers:
            payload["layers_memory"] = sorted(set(memory_layers))
        if queue_depth:
            payload["queue_depth"] = round(float(queue_depth), 3)
        if load:
            payload["load"] = round(float(load), 3)
        if bandwidth_mbps:
            payload["bandwidth_mbps"] = round(float(bandwidth_mbps), 3)
        if self.observer_key is not None:
            # R25: независимая подпись владельца узла, поверх неё — HMAC сети.
            payload["pubkey"] = self.observer_key.public_hex
            payload["node_sig"] = self.observer_key.sign(_canonical(payload))
        payload["sig"] = hmac_hex(self.settings.mesh_secret, _canonical(payload))
        return payload

    def advertisement_bytes(
        self,
        release_id: str,
        layers: list[int],
        port: int,
        tls: bool | None = None,
        *,
        memory_layers: list[int] | None = None,
        queue_depth: float = 0.0,
        load: float = 0.0,
        bandwidth_mbps: float = 0.0,
    ) -> bytes:
        """Canonical signed payload suitable for both LAN and DHT transport."""
        return _canonical(
            self._advertisement(
                release_id,
                layers,
                port,
                tls,
                memory_layers=memory_layers,
                queue_depth=queue_depth,
                load=load,
                bandwidth_mbps=bandwidth_mbps,
            )
        )

    def advertise(
        self,
        release_id: str,
        layers: list[int],
        port: int,
        tls: bool | None = None,
        *,
        memory_layers: list[int] | None = None,
        queue_depth: float = 0.0,
        load: float = 0.0,
        bandwidth_mbps: float = 0.0,
    ) -> None:
        data = self.advertisement_bytes(
            release_id,
            layers,
            port,
            tls,
            memory_layers=memory_layers,
            queue_depth=queue_depth,
            load=load,
            bandwidth_mbps=bandwidth_mbps,
        )
        self.announce(data)
        if self._socket:
            try:
                self._socket.sendto(data, (self.settings.discovery_multicast, self.settings.discovery_port))
            except OSError:
                pass

    def announce(
        self,
        data: bytes,
        *,
        max_age: float | None = None,
        ttl: float = AD_TTL_SECONDS,
        source: str = "lan",
    ) -> LayerNodeInfo | None:
        """Verify and register an advertisement; also used by tests/local injection."""
        try:
            payload = json.loads(data)
            sig = payload.pop("sig", "")
            expected = hmac_hex(self.settings.mesh_secret, _canonical(payload))
            if not hmac.compare_digest(sig, expected):
                return None
            age = abs(time.time() - int(payload["ts"]))
            if age > (max_age if max_age is not None else AD_TTL_SECONDS):
                return None
            if payload["node_id"] == self.node_id:
                return None
            node_sig = str(payload.pop("node_sig", "") or "")
            # Pubkey остаётся в payload: он был частью подписанных данных (R25).
            pubkey = str(payload.get("pubkey", "") or "").strip().lower()
            if node_sig or pubkey or self.require_signed_ads or self.require_self_certified:
                # R25/R26: подпись независимого ключа не зависит от общего mesh_secret.
                from ..trust.observer_key import ObserverKey, node_id_for_pubkey

                if (
                    not node_sig
                    or not ObserverKey.verify(pubkey, _canonical(payload), node_sig)
                ):
                    return None
                if self.require_self_certified and (
                    not pubkey or node_id_for_pubkey(pubkey) != str(payload["node_id"])
                ):
                    # R26: личность узла выводится из ключа, а не объявляется отдельно.
                    return None
                if self._pubkey_checker is not None:
                    if not self._pubkey_checker(payload["node_id"], pubkey):
                        return None
                elif self.require_signed_ads:
                    # Нет политики закрепления — подпись принять нельзя.
                    return None
            payload.pop("pubkey", None)
            secure = bool(payload.get("tls", False))
            info = LayerNodeInfo(
                node_id=payload["node_id"],
                address=f"{'https' if secure else 'http'}://{payload['host']}:{payload['port']}",
                release_id=payload["release"],
                layers=set(int(i) for i in payload["layers"]),
                last_seen=time.time(),
                tls=secure,
                ttl=ttl,
                source=source,
                pubkey=pubkey,
                layers_memory=set(
                    int(i) for i in payload.get("layers_memory", []) or []
                ),
                queue_depth=float(payload.get("queue_depth", 0.0) or 0.0),
                load=float(payload.get("load", 0.0) or 0.0),
                bandwidth_mbps=float(payload.get("bandwidth_mbps", 0.0) or 0.0),
                alive=True,
            )
            with self._lock:
                previous = self._nodes.get(info.node_id)
                if previous:
                    info.latency_ms = previous.latency_ms
                    if not info.layers_memory:
                        info.layers_memory = set(previous.layers_memory)
                    if not info.queue_depth:
                        info.queue_depth = previous.queue_depth
                    if not info.load:
                        info.load = previous.load
                    if not info.bandwidth_mbps:
                        info.bandwidth_mbps = previous.bandwidth_mbps
                self._nodes[info.node_id] = info
            return info
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            return None

    def update_telemetry(self, address: str, **values) -> bool:
        """Слить живые пинги/очередь/память в запись узла без нового объявления."""
        key = LayerNodeInfo.address_key(address)
        now = time.time()
        updated = False
        with self._lock:
            for info in self._nodes.values():
                if LayerNodeInfo.address_key(info.address) != key:
                    continue
                if "latency_ms" in values:
                    try:
                        info.latency_ms = max(0.0, float(values["latency_ms"]))
                    except (TypeError, ValueError):
                        pass
                if "queue_depth" in values:
                    try:
                        info.queue_depth = max(0.0, float(values["queue_depth"]))
                    except (TypeError, ValueError):
                        pass
                if "load" in values:
                    try:
                        info.load = max(0.0, min(1.0, float(values["load"])))
                    except (TypeError, ValueError):
                        pass
                if "bandwidth_mbps" in values:
                    try:
                        info.bandwidth_mbps = max(
                            0.0, float(values["bandwidth_mbps"])
                        )
                    except (TypeError, ValueError):
                        pass
                if "layers_memory" in values:
                    try:
                        info.layers_memory = {
                            int(value) for value in values["layers_memory"] or []
                        }
                    except (TypeError, ValueError):
                        pass
                if "alive" in values:
                    info.alive = bool(values["alive"])
                if "layers" in values:
                    try:
                        info.layers = {int(value) for value in values["layers"] or []}
                    except (TypeError, ValueError):
                        pass
                # Свежая телеметрия продлевает жизнь записи, даже если multicast
                # объявление задержалось.
                info.last_seen = max(info.last_seen, now)
                updated = True
        return updated

    def nodes(self, release_id: str | None = None) -> list[LayerNodeInfo]:
        now = time.time()
        with self._lock:
            for key, info in list(self._nodes.items()):
                if now - info.last_seen > info.ttl:
                    self._nodes.pop(key, None)
            result = list(self._nodes.values())
        if release_id:
            result = [info for info in result if info.release_id == release_id]
        return sorted(result, key=lambda info: info.address)

    def peers(self, release_id: str) -> list[PeerInfo]:
        result = []
        for info in self.nodes(release_id):
            reputation = None
            if self._reputation_provider is not None:
                try:
                    reputation = int(self._reputation_provider(info.address))
                except Exception:
                    reputation = None
            result.append(info.as_peer(reputation))
        return result

    def is_alive(self, address: str) -> bool:
        key = LayerNodeInfo.address_key(address)
        return any(
            LayerNodeInfo.address_key(info.address) == key and info.alive
            for info in self.nodes()
        )

    def stop(self) -> None:
        self._stop.set()
        if self._socket:
            try:
                self._socket.close()
            except OSError:
                pass
            self._socket = None
        self._thread = None
