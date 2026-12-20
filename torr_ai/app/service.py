"""Application orchestrator tying storage, trust, swarm and inference together."""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import uuid
import threading
import time
from collections.abc import Callable
from pathlib import Path

from ..core.events import EventBus
from ..core.models import FileInfo, Manifest, ModelStatus, PieceStatus, Settings, TorrentEntry, VerificationVerdict
from ..core.paths import model_relative_path, safe_file_name, safe_relative_path, torrent_root_name
from ..core.pieces import piece_count, piece_indices
from ..core.rules import can_seed, check_license, is_blocked_release
from ..inference.adapters import RuntimeManager
from ..inference.api import ApiServer
from ..inference.gateway import ChatGateway
from ..inference.node import LayerNodeServer, LayerSource, RemoteLayerClient, ensure_layer_kernel
from ..inference.orchestrator import LayerOrchestrator
from ..inference.planner import local_ready_layers
from ..storage.cache import StorageManager, hash_layer_bytes, partial_keep_ranges
from ..swarm.bep19 import parse_magnet_infohash, torrent_summary
from ..swarm.dht import DhtLayerDiscovery, select_dht_host
from ..core.net import detect_public_ip, map_port_upnp
from ..swarm.discovery import LayerDiscovery
from ..swarm.service import SwarmService
from ..swarm.webseed import WebSeedClient
from ..trust.observer_key import ObserverKey
from ..trust.reputation import AttestationTrust, ReputationLedger, node_key
from ..trust.signing import Signer, hash_file, layer_integrity_map, sign_manifest, verify_manifest, verify_piece_map as verify_manifest_piece_map, verify_pieces as verify_manifest_pieces, verify_release
from .catalog import Catalog
from .settings_store import SettingsStore
from .state import StateStore


def validate_import_source(source: str, kind: str = "auto") -> tuple[str, str]:
    """Единая валидация источника импорта (MODEL-01).

    Возвращает ``(kind, value)`` где kind — ``url``/``file``/``torrent``/``magnet``.
    При ``kind="auto"`` тип определяется по значению; явный kind обязан совпасть.
    Бросает ``ValueError`` с понятным сообщением для UI.
    """
    from urllib.parse import urlparse

    value = str(source or "").strip()
    if not value:
        raise ValueError("Укажите источник импорта: ссылку, файл .gguf/.torrent или magnet")
    requested = str(kind or "auto").strip().lower()
    if requested not in ("auto", "url", "file", "torrent", "magnet"):
        raise ValueError(f"Неизвестный тип источника импорта: {kind!r}")
    detected = ""
    lower = value.lower()
    if lower.startswith(("http://", "https://")):
        if not urlparse(value).netloc:
            raise ValueError("Ссылка должна содержать хост: http(s)://<хост>/model.gguf")
        from ..pack.fetch import is_huggingface_url, normalise_huggingface_url

        if is_huggingface_url(value):
            normalized = normalise_huggingface_url(value)
            if "/resolve/" not in urlparse(normalized).path:
                raise ValueError(
                    "Это страница репозитория Hugging Face, а не файл. "
                    "Укажите прямой путь: …/<repo>/resolve/<rev>/<file.gguf> "
                    "(подойдёт и ссылка …/blob/<rev>/<file.gguf> — она нормализуется автоматически)"
                )
            value = normalized
        detected = "url"
    elif lower.startswith("magnet:"):
        parse_magnet_infohash(value)  # бросает ValueError при плохом infohash
        detected = "magnet"
    else:
        candidate = Path(value).expanduser()
        if candidate.is_file():
            if candidate.suffix.lower() == ".gguf":
                detected = "file"
            elif candidate.suffix.lower() == ".torrent":
                detected = "torrent"
            else:
                raise ValueError("Поддерживаются только файлы .gguf и .torrent")
        elif any(ch in value for ch in ("/", "\\")) or "." in Path(value).name:
            raise ValueError(f"Файл не найден: {value}")
        else:
            raise ValueError("Источник не распознан: нужна HTTP(S)-ссылка, magnet или путь к .gguf/.torrent")
    if requested != "auto" and requested != detected:
        raise ValueError(f"Источник определён как «{detected}», а выбран тип «{requested}»")
    return detected, value


def build_manifest_from_torrent_bytes(
    torrent_bytes: bytes,
    *,
    name: str = "",
    family: str = "llama",
    license: str = "Apache-2.0",
    layers: int = 32,
) -> Manifest:
    """Манифест из готового .torrent (MODEL-01, перенесено из UI-диалога)."""
    from ..storage.cache import build_synthetic_layer_map

    summary = torrent_summary(torrent_bytes)
    resolved_name = str(name or "").strip()
    if not resolved_name or resolved_name in ("Локальная модель", "Local model"):
        resolved_name = summary.name
    return Manifest(
        release_id="local/" + summary.infohash[:12],
        name=resolved_name,
        family=str(family or "llama").strip() or "llama",
        license=str(license or "").strip(),
        total_size=summary.total_size,
        piece_size=summary.piece_size,
        files=summary.files,
        layers=build_synthetic_layer_map(summary.total_size, summary.piece_size, max(1, int(layers))),
        infohash=summary.infohash,
        magnet=f"magnet:?xt=urn:btih:{summary.infohash}",
        piece_hashes=summary.piece_hashes,  # R1: хеши кусков попадают в подпись
        piece_hash_alg="sha1",
        webseeds=summary.webseeds,  # BEP19 url-list из .torrent
        description="Добавлено пользователем через импорт TorrAi",
    )


def build_manifest_from_magnet(
    raw: str,
    *,
    name: str = "",
    family: str = "llama",
    license: str = "Apache-2.0",
    size_gb: float = 2.0,
    layers: int = 32,
    piece_mb: int = 16,
) -> Manifest:
    """Манифест по magnet-ссылке (MODEL-01): infohash парсится, а не хэшируется."""
    from ..storage.cache import build_synthetic_layer_map

    infohash = parse_magnet_infohash(raw)
    resolved_name = str(name or "").strip() or "Локальная модель"
    piece_size = max(1, int(piece_mb)) * 1024 * 1024
    total = max(1, int(float(size_gb) * 1024**3))
    file_name = resolved_name.replace(" ", "_") + ".gguf"
    return Manifest(
        release_id="local/" + infohash[:12],
        name=resolved_name,
        family=str(family or "llama").strip() or "llama",
        license=str(license or "").strip(),
        total_size=total,
        piece_size=piece_size,
        files=[
            FileInfo(
                model_relative_path(file_name),
                total,
                5,
                0,
                max((total + piece_size - 1) // piece_size - 1, 0),
            )
        ],
        layers=build_synthetic_layer_map(total, piece_size, max(1, int(layers))),
        infohash=infohash,
        magnet=str(raw).strip(),
        piece_hashes=[],
        piece_hash_alg="sha256",
        webseeds=[],
        description="Добавлено пользователем через импорт TorrAi",
    )


class ApplicationService:
    def __init__(self, data_dir: str | None = None) -> None:
        self.bus = EventBus()
        self.settings_store = SettingsStore(Path(data_dir or Path.home() / ".torrai") / "settings.json")
        self.settings: Settings = self.settings_store.load()
        if data_dir:
            self.settings.data_dir = data_dir
        self.storage = StorageManager(self.settings)
        self.signer = Signer(str(Path(self.settings.data_dir) / "trust" / "dev_key.key"))
        if not self.settings.pinned_public_keys:
            self.settings.pinned_public_keys = [self.signer.public_hex]
            self.settings_store.save(self.settings)
            self.log("DEV: сгенерирован и зашит локальный ключ каталога")
        self.catalog = Catalog(Path(self.settings.data_dir) / "catalog.json", self.signer)
        self.observer_key = ObserverKey(
            Path(self.settings.data_dir) / "trust" / "observer_key.key"
        )
        if self.settings.local_observer_pubkey != self.observer_key.public_hex:
            self.settings.local_observer_pubkey = self.observer_key.public_hex
            self.settings_store.save(self.settings)
            self.log(
                f"R12: локальный ключ наблюдателя {self.observer_key.public_hex[:16]}…"
            )
        self.store = StateStore(self.storage.state_db)
        self.ledger = ReputationLedger(self.store.conn)
        self.ledger.set_trust(AttestationTrust.from_settings(self.settings))
        self.ledger.set_proof_checker(self._release_layer_hash)
        self.ledger.set_source_checker(self._known_dht_source)
        self.swarm = SwarmService(self.settings, self.storage, self.bus)
        self.webseeds = WebSeedClient(
            self.settings,
            log=self.log,
            torrent_path=lambda release_id: self.storage.torrent_path(release_id),
        )
        self.runtime = RuntimeManager(self.settings)
        self.remote_layers = RemoteLayerClient(
            self.settings, self.ledger, observer_key=self.observer_key
        )
        self.gateway = ChatGateway(
            self.settings,
            self.store,
            self.runtime,
            ledger=self.ledger,
            remote_layers=self.remote_layers,
        )
        self.api = ApiServer(self.settings, self.gateway, lambda: list(self.swarm.entries.values()))
        self.discovery = LayerDiscovery(
            self.settings,
            external_host=select_dht_host(self.settings),
            observer_key=self.observer_key,
        )
        if getattr(self.settings, "require_signed_node_ads", False):
            self.discovery.set_pubkey_checker(self._node_pubkey_allowed)
        self.remote_layers.node_id = self.discovery.node_id
        self.dht = DhtLayerDiscovery(self.settings, self.discovery, self.bus)
        self.layer_node = LayerNodeServer(
            self.settings,
            self.discovery.node_id,
            ledger=self.ledger,
            observer_key=self.observer_key,
            credit_checkpoint_lookup=self.dht.get_credit_checkpoint,
        )
        self.remote_layers.credit_checkpoint_publisher = (
            self.dht.publish_credit_checkpoint
        )
        self.discovery.set_reputation_provider(
            lambda address: self.ledger.reputation(address, self.settings.mesh_secret)
        )
        # Единая точка наблюдения: клоны слоёв, пинги, репликация и маршруты.
        self.orchestrator = LayerOrchestrator(
            self.settings,
            bus=self.bus,
            remote=self.remote_layers,
            discovery=self.discovery,
            ledger=self.ledger,
            reputation_provider=lambda address: self.ledger.reputation(
                address, self.settings.mesh_secret
            ),
        )
        self.gateway.set_discovery(self.discovery)
        self.gateway.set_orchestrator(self.orchestrator)
        self.gateway.orchestrator_state_provider = self.orchestrator_status
        # Выбранный в UI релиз: вкладки «Оркестратор» и «Чат» смотрят на него,
        # а не на случайный «самый приоритетный» релиз.
        self.selected_release_id = ""
        self._ad_stop = threading.Event()
        self._ad_thread: threading.Thread | None = None
        self._gossip_stop = threading.Event()
        self._gossip_thread: threading.Thread | None = None
        self._orch_stop = threading.Event()
        self._orch_thread: threading.Thread | None = None
        self._dht_cache: dict[str, tuple[float, list]] = {}
        # Placeholder for a URL import that is still downloading. It is kept out
        # of the swarm backend (there is no torrent/manifest yet) but must be
        # visible in the torrent list and chat model picker.
        self._pending_entries: dict[str, TorrentEntry] = {}
        # Partial URL imports waiting for peers to appear before resuming.
        self._wait_for_peers: set[str] = set()
        # ERR-03: последние отметки одинаковых отказов репликации в логе —
        # один и тот же пир/слой/404 не спамит события сотнями строк.
        self._replication_fail_logged: dict[tuple[str, str, int], float] = {}
        # Startup verification is deferred to a background thread so the UI opens instantly.
        self._verify_queue: list[str] = []
        self._verify_stop = threading.Event()
        self._verify_thread: threading.Thread | None = None
        self.bus.subscribe("log", self.log)

    def start(self) -> None:
        self.swarm.start()
        self.api.start()
        self.discovery.start()
        self.dht.start()
        self._autodetect_external_host()
        threading.Thread(target=self._autoconfigure_port_forwarding, name="torr-ai-upnp", daemon=True).start()
        self._warn_lan_host_for_public_dht()
        if self.settings.layer_node_enabled:
            try:
                address = self.layer_node.start(port=self.settings.layer_node_port)
                self.remote_layers.local_address = address
                self.orchestrator.set_local_addresses(address)
                self.log(f"R9: узел слоёв слушает {address} (HMAC-SHA256)")
            except OSError as exc:
                self.log(f"узел слоёв не запущен: {exc}")
        self._ad_thread = threading.Thread(target=self._advertise_loop, name="torr-ai-ads", daemon=True)
        self._ad_thread.start()
        self._orch_thread = threading.Thread(
            target=self._orchestrator_loop, name="torr-ai-orchestrator", daemon=True
        )
        self._orch_thread.start()
        if self.settings.reputation_gossip_enabled:
            self._gossip_thread = threading.Thread(
                target=self._gossip_loop, name="torr-ai-rep-gossip", daemon=True
            )
            self._gossip_thread.start()
        manifests = self.store.load_torrents()
        priorities = self.store.load_torrent_priorities()
        # ERR-02: placeholder'ы фонового URL-импорта (без файлов и размера)
        # раньше персистились в БД и после ошибки воркера оставались
        # «призрачными» релизами; валидный манифест всегда имеет файлы.
        valid_manifests = []
        for manifest in manifests:
            if not manifest.files or int(manifest.total_size or 0) <= 0:
                self.store.delete_torrent(manifest.release_id)
                self.log(f"Удалена пустая запись релиза (placeholder импорта): {manifest.release_id}")
                continue
            valid_manifests.append(manifest)
        manifests = valid_manifests
        if manifests:
            for manifest in manifests:
                try:
                    self.add_torrent(
                        manifest,
                        initial_progress=self._initial_progress(manifest),
                        priority=priorities.get(manifest.release_id, 5),
                        defer_verify=True,
                        # ERR-02: восстановление уже скачанных релизов квотой
                        # не гейтится — иначе сумма моделей больше лимита
                        # блокировала загрузку всех записей при старте.
                        check_quota=False,
                    )
                except Exception as exc:
                    self.log(f"Не удалось загрузить торрент {manifest.release_id}: {exc}")
        self._warn_orphan_cache_dirs(manifests)
        if self._verify_queue:
            self._verify_thread = threading.Thread(
                target=self._background_verify_loop,
                name="torr-ai-startup-verify",
                daemon=True,
            )
            self._verify_thread.start()
        self.log("TorrAi готов. Локальный API: " f"http://{self.settings.api_host}:{self.settings.api_port}/v1")

    def _autodetect_external_host(self) -> None:
        """PUB-01: автоматически определить публичный IP, если адрес не задан вручную."""
        if not getattr(self.settings, "layer_node_dht", False):
            return
        if str(getattr(self.settings, "layer_node_host", "") or "").strip():
            return
        detected = detect_public_ip(timeout=2.5)
        if not detected:
            return
        self.discovery.external_host = detected
        self._log_once(
            ("dht_ext_host_auto", detected),
            f"PUB-01: внешний адрес не задан — автоматически определён публичный IP {detected}. "
            f"Пробую открыть порты через UPnP; если UPnP недоступен, пробросьте TCP-порт "
            f"{self.settings.layer_node_port} и UDP-порт {self.settings.layer_node_dht_port} вручную.",
        )

    def _autoconfigure_port_forwarding(self) -> None:
        """PUB-05: best-effort UPnP port mapping for public DHT/layer node."""
        if not getattr(self.settings, "layer_node_dht", False):
            return
        for port, proto in [
            (int(getattr(self.settings, "layer_node_port", 6883) or 6883), "TCP"),
            (int(getattr(self.settings, "layer_node_dht_port", 6884) or 6884), "UDP"),
        ]:
            result = map_port_upnp(port, protocol=proto, description="TorrAi", lease_seconds=0, timeout=2.0)
            if result.ok:
                self._log_once(
                    ("upnp_map", proto, port),
                    f"PUB-05: UPnP открыл порт {proto} {port} для {result.local_ip} (автопроброс).",
                )
            else:
                self._log_once(
                    ("upnp_map_fail", proto, port, result.detail),
                    f"PUB-05: UPnP не смог открыть порт {proto} {port} ({result.detail}). "
                    f"Если нужен доступ из интернета, пробросьте порт вручную на роутере.",
                )

    def _warn_lan_host_for_public_dht(self) -> None:
        """Подсказать про внешний адрес: LAN IP из интернета недоступен."""
        if not getattr(self.settings, "layer_node_dht", False):
            return
        if str(getattr(self.settings, "layer_node_host", "") or "").strip():
            return
        # Auto-detected public host is already logged by _autodetect_external_host().
        current = str(getattr(self.discovery, "external_host", "") or "").strip()
        host = current or select_dht_host(self.settings)
        try:
            import ipaddress

            address = ipaddress.ip_address(host)
            public = address.is_global
        except ValueError:
            # Hostname (DDNS) — считаем намеренно заданным/пригодным.
            public = True
        if public:
            return
        self._log_once(
            ("dht_ext_host", host),
            f"PUB-01: внешний адрес не задан — в публичном DHT рекламируется "
            f"локальный адрес {host}; автоматическое определение публичного IP не удалось. "
            f"Укажите внешний IP/hostname в настройках («Внешний адрес») и пробросьте "
            f"TCP-порт {self.settings.layer_node_port} и UDP-порт {self.settings.layer_node_dht_port}.",
        )

    def log(self, message: str) -> None:
        text = str(message)
        try:
            self.store.log_event("log", text)
        except Exception:
            pass
        print(f"[TorrAi] {text}", flush=True)

    def _log_once(self, key: tuple, message: str, *, window: float = 600.0) -> None:
        """Не повторять одну и ту же строку лога чаще окна (ERR-03/ERR-04).

        Циклические healing/репликация иначе спамят events одинаковыми
        строками (404 пиров, слои без SHA-256) на каждом проходе.
        """
        now = time.monotonic()
        if now - self._replication_fail_logged.get(key, float("-inf")) <= window:
            return
        self._replication_fail_logged[key] = now
        if len(self._replication_fail_logged) > 512:
            self._replication_fail_logged = {
                item_key: stamp
                for item_key, stamp in self._replication_fail_logged.items()
                if now - stamp <= window
            }
        self.log(message)

    @property
    def entries(self) -> list[TorrentEntry]:
        active = list(self.swarm.entries.values())
        pending = [
            entry
            for entry in self._pending_entries.values()
            if entry.id not in self.swarm.entries
        ]
        # New URL imports are shown first so a background download is visible
        # immediately even when the table already contains many releases.
        return pending + active

    def entry(self, release_id: str) -> TorrentEntry | None:
        return self.swarm.entries.get(release_id) or self._pending_entries.get(release_id)

    def set_selected_release(self, release_id: str | None) -> None:
        self.selected_release_id = str(release_id or "")

    def token_counters(self) -> dict[str, int]:
        """Счётчики токенов: сколько запрошено у сети и отдано в сеть."""
        served = 0
        try:
            served = int(self.layer_node.telemetry().get("served_tokens", 0) or 0)
        except Exception:
            served = 0
        return {
            "requested": int(self.remote_layers.requested_tokens),
            "served": served,
        }

    @property
    def network_mode(self) -> str:
        """Единый гибридный режим: LAN + Интернет включаются автоматически."""
        if getattr(self.settings, "hybrid_network", True):
            return "LAN + Интернет (DHT/пиры/web-seeds)"
        if getattr(self.settings, "layer_node_dht", False):
            return "Интернет (DHT/web-seeds)"
        return "Только LAN"

    def verify(self, manifest) -> VerificationVerdict:
        verdict = verify_manifest(manifest, self.settings.pinned_public_keys, self.signer)
        root = self.storage.release_dir(manifest.release_id)
        return verify_release(root, manifest, verdict)

    def _repair_manifest(self, manifest):
        """Восстановить подписанный манифест после старых локальных мутаций.

        Раньше симулятор сварма менял ``FileInfo.priority`` прямо в подписанном
        манифесте. После сохранения и перезапуска подпись переставала проверяться,
        хотя файлы и слои были на месте, и R13 блокировал генерацию. Для	local
        каталога есть подписанная копия — безопаснее взять её, чем переподписывать
        непроверенные данные.
        """
        if self.verify(manifest).ok:
            return manifest
        for candidate in self.catalog.load():
            if candidate.release_id != manifest.release_id:
                continue
            if candidate.total_size != manifest.total_size:
                continue
            if candidate.piece_size != manifest.piece_size:
                continue
            if [f.path for f in candidate.files] != [f.path for f in manifest.files]:
                continue
            if not self.verify(candidate).ok:
                continue
            self.log(
                f"R1: восстановлен подписанный манифест {manifest.release_id} "
                f"из локального каталога (причина: {', '.join(self.verify(manifest).reasons)})"
            )
            return candidate
        return manifest

    def _initial_progress(self, manifest) -> float:
        """Начальный прогресс нового релиза: 0, проверка поднимет его по файлам."""
        return 0.0

    def _has_partial_local_files(self, manifest, root: str | Path) -> bool:
        """Быстрая проверка: есть ли файл меньше заявленного в манифесте размера."""
        base = Path(root)
        for info in getattr(manifest, "files", []):
            try:
                target = safe_relative_path(base, info.path)
            except ValueError:
                continue
            if not target.exists() or target.stat().st_size < max(0, int(info.size)):
                return True
        return False

    def _ensure_piece_slots(self, entry: TorrentEntry) -> None:
        """Привести список кусков к длине, которую описывает манифест.

        ``progress`` и куски не сохраняются в SQLite: после перезапуска запись
        создаётся заново, и без явной инициализации ``pieces`` остаётся пустым.
        Тогда ``local_ready_layers`` не находит ни одного локального слоя, а
        чат блокируется, хотя файлы уже полностью лежат на диске.
        """
        expected = piece_count(entry.manifest.total_size, entry.manifest.piece_size)
        if expected <= 0:
            return
        if len(entry.pieces) != expected:
            entry.pieces = [PieceStatus.MISSING] * expected

    def _sync_local_pieces(self, entry: TorrentEntry) -> bool:
        """Отметить куски полностью проверенного локального релиза как готовые.

        Вызывается после успешной проверки подписи/файлов. Если у манифеста
        есть хеши кусков и нет готовых хешей файлов, куски дополнительно
        сверяются с подписью; иначе доверяем уже выполненной ``verify_release``.
        """
        if entry.verification is None or not entry.verification.ok:
            return False
        if not entry.manifest.files:
            return False
        root = Path(entry.path) if entry.path else self.storage.release_dir(entry.id)
        self._ensure_piece_slots(entry)
        if self._has_partial_local_files(entry.manifest, root):
            return False
        file_hashes = all(bool(info.sha256) for info in entry.manifest.files)
        if entry.manifest.piece_hashes and not file_hashes:
            ok, errors = verify_manifest_pieces(root, entry.manifest)
            if not ok:
                entry.verification = VerificationVerdict(
                    "Invalid",
                    entry.verification.signer,
                    False,
                    entry.verification.origin,
                    entry.verification.provenance,
                    list(errors),
                )
                return False
        entry.pieces = [PieceStatus.VERIFIED] * len(entry.pieces)
        entry.downloaded = int(entry.manifest.total_size)
        entry.progress = 1.0
        return True

    def _sync_partial_pieces(self, entry: TorrentEntry) -> int:
        """MODEL-05: после перезапуска/dокачки отметить только hash-проверенные куски.

        Без хешей кусков в манифесте состояния не трогаем (симуляция/heal-код
        мог выставить их сам), но downloaded/progress пересчитываем из кусков.
        Возвращает число VERIFIED кусков.
        """
        self._ensure_piece_slots(entry)
        if entry.manifest.piece_hashes:
            root = Path(entry.path) if entry.path else self.storage.release_dir(entry.id)
            results = verify_manifest_piece_map(root, entry.manifest)
            for index in range(len(entry.pieces)):
                entry.pieces[index] = (
                    PieceStatus.VERIFIED if results.get(index) else PieceStatus.MISSING
                )
        verified = 0
        downloaded = 0
        piece_size = max(1, entry.manifest.piece_size)
        for index, piece in enumerate(entry.pieces):
            if piece == PieceStatus.VERIFIED:
                verified += 1
                downloaded += min(piece_size, max(0, entry.manifest.total_size - index * piece_size))
        entry.downloaded = downloaded
        entry.progress = downloaded / max(entry.manifest.total_size, 1)
        return verified

    def _background_verify_loop(self) -> None:
        """Проверяет загруженные при старте релизы вне UI-потока."""
        self.log("Фоновая проверка торрентов запущена")
        while not self._verify_stop.is_set():
            try:
                release_id = self._verify_queue.pop(0)
            except IndexError:
                break
            entry = self.entry(release_id)
            if entry is None:
                continue
            try:
                if self._has_partial_local_files(entry.manifest, entry.path):
                    entry.verification = VerificationVerdict(
                        label="Unverified",
                        signer="",
                        integrity=False,
                        origin=False,
                        reasons=["частичная загрузка: ожидается докачка"],
                    )
                    verified = self._sync_partial_pieces(entry)
                    entry.status = ModelStatus.PARTIAL
                    entry.last_error = (
                        f"Недокачанная: проверено кусков {verified}/{len(entry.pieces)}, "
                        "ожидание других сидов."
                    )
                    # После перезапуска partial снова ждёт пиров (MODEL-05):
                    # poll_waiting_partials возобновит докачку автоматически.
                    self._wait_for_peers.add(entry.id)
                else:
                    entry.verification = self.verify(entry.manifest)
                    self._sync_local_pieces(entry)
                    if entry.verification.ok:
                        entry.status = ModelStatus.READY
                        entry.last_error = ""
                    else:
                        # ERR-01: sparse-partial после перезапуска выглядит
                        # полным по размеру — верификация кусков по хешам
                        # отличает частичную загрузку от неподписанной.
                        verified = self._sync_partial_pieces(entry)
                        if verified and verified < len(entry.pieces):
                            entry.status = ModelStatus.PARTIAL
                            entry.last_error = (
                                f"Недокачанная: проверено кусков {verified}/{len(entry.pieces)}, "
                                "ожидание других сидов."
                            )
                            self._wait_for_peers.add(entry.id)
                        else:
                            entry.status = ModelStatus.UNVERIFIED
                            entry.last_error = "; ".join(entry.verification.reasons[:2])
                self.store.save_torrent(entry)
                self.bus.publish("torrents", self.entries)
                self.log(f"Проверка завершена: {entry.manifest.name} ({entry.status.value})")
            except Exception as exc:
                entry.verification = VerificationVerdict(
                    label="Unverified",
                    signer="",
                    integrity=False,
                    origin=False,
                    reasons=[str(exc)],
                )
                entry.status = ModelStatus.UNVERIFIED
                entry.last_error = str(exc)
                self.store.save_torrent(entry)
                self.bus.publish("torrents", self.entries)
                self.log(f"Ошибка проверки {release_id}: {exc}")

    def add_torrent(
        self,
        manifest,
        initial_progress: float = 0.0,
        torrent_bytes: bytes | None = None,
        priority: int = 5,
        defer_verify: bool = False,
        check_quota: bool = True,
    ) -> TorrentEntry:
        summary = None
        if torrent_bytes is not None:
            summary = torrent_summary(torrent_bytes)
            if summary.total_size != manifest.total_size:
                raise RuntimeError("размер торрента не совпадает с манифестом")
            if summary.piece_size != manifest.piece_size:
                raise RuntimeError("размер куска торрента не совпадает с манифестом")
            if manifest.infohash and manifest.infohash != summary.infohash:
                raise RuntimeError("infohash торрента не совпадает с манифестом")
        # ERR-02: квота — про новые байты. Полностью лежащая копия не должна
        # блокироваться проверкой полного размера (стартовая загрузка из БД
        # передаёт check_quota=False), а недостающие байты считаются без
        # учёта своих файлов.
        if check_quota:
            ok, reason = self.storage.quota_ok(
                self.storage.missing_bytes(manifest), release_id=manifest.release_id
            )
            if not ok:
                raise RuntimeError(reason)
        if torrent_bytes is not None:
            self.storage.save_torrent_bytes(manifest.release_id, torrent_bytes)
        path = self.storage.reserve(manifest, check_quota=check_quota)
        partial_local = self._has_partial_local_files(manifest, path)
        if defer_verify:
            if partial_local:
                verdict = VerificationVerdict(
                    label="Unverified",
                    signer="",
                    integrity=False,
                    origin=False,
                    reasons=["частичная загрузка: ожидается докачка"],
                )
                status = ModelStatus.PARTIAL
            else:
                verdict = VerificationVerdict(
                    label="Unverified",
                    signer="",
                    integrity=False,
                    origin=False,
                    reasons=["проверка отложена до завершения запуска"],
                )
                status = ModelStatus.CHECKING
            self._verify_queue.append(manifest.release_id)
        else:
            verdict = self.verify(manifest)
            status = ModelStatus.UNVERIFIED if not verdict.ok else ModelStatus.CHECKING
        entry = TorrentEntry(
            manifest=manifest,
            path=path,
            status=status,
            verification=verdict,
            priority=max(0, min(9, int(priority))),
        )
        self._ensure_piece_slots(entry)
        self.swarm.add(entry)
        self._dht_cache.pop(entry.id, None)
        try:
            self.apply_download_priorities(entry)
        except Exception as exc:
            self.log(f"не удалось выставить приоритеты слоёв: {exc}")
        self.store.save_torrent(entry)
        if initial_progress > 0:
            count = len(entry.pieces)
            done = count if initial_progress >= 0.999 else int(count * initial_progress)
            for i, piece in enumerate(entry.pieces):
                entry.pieces[i] = PieceStatus.VERIFIED if i < done else PieceStatus.MISSING
            entry.downloaded = int(entry.manifest.total_size * initial_progress)
            entry.progress = initial_progress
        self.swarm.rebalance()
        self.log(f"добавлен релиз: {manifest.name} ({verdict.label})")
        if summary and summary.webseeds:
            self.log(f"BEP19: добавлено web-seeds из торрента: {len(summary.webseeds)}")
        self.bus.publish("torrents", self.entries)
        return entry

    def orphan_cache_dirs(self) -> list[tuple[Path, int]]:
        """ERR-13: каталоги кэша без записи в БД невидимы в UI, но учитываются квотой.

        ``entry.path`` указывает на ``.../models--<id>/snapshots``, поэтому в
        известные каталоги идёт имя родителя (``models--<id>``), иначе живые
        релизы ошибочно считались бы сиротами.
        """
        cache = self.storage.model_cache
        if not cache.exists():
            return []
        known = {
            self.storage.release_dir(e.manifest.release_id).parent.name
            for e in self.entries
        }
        try:
            known.update(
                self.storage.release_dir(m.release_id).parent.name
                for m in self.store.load_torrents()
            )
        except Exception:
            pass
        orphans: list[tuple[Path, int]] = []
        for child in sorted(cache.glob("models--*")):
            if not child.is_dir() or child.name in known:
                continue
            size = 0
            for path in child.rglob("*"):
                try:
                    if path.is_file():
                        size += path.stat().st_size
                except OSError:
                    continue
            orphans.append((child, size))
        return orphans

    def cleanup_orphan_cache(self) -> tuple[int, int]:
        """ERR-13: удалить каталоги кэша без записей; вернуть (каталогов, байт)."""
        removed = 0
        freed = 0
        for path, size in self.orphan_cache_dirs():
            try:
                shutil.rmtree(path)
            except OSError as exc:
                self.log(f"Не удалось удалить каталог кэша {path.name}: {exc}")
                continue
            removed += 1
            freed += size
        if removed:
            self.log(
                f"Очистка кэша: удалено {removed} каталог(ов) без записей "
                f"(~{freed / 1024**3:.1f} ГБ логического размера)"
            )
            self.bus.publish("torrents", self.entries)
        return removed, freed

    def _warn_orphan_cache_dirs(self, manifests=None) -> None:
        """ERR-13: предупредить о каталогах кэша без записей (не ломает старт)."""
        try:
            orphans = self.orphan_cache_dirs()
            if not orphans:
                return
            total_gb = sum(size for _, size in orphans) / 1024**3
            names = ", ".join(path.name for path, _ in orphans[:4])
            self.log(
                f"Кэш моделей: {len(orphans)} каталог(ов) без записей (~{total_gb:.1f} ГБ) "
                f"не видны в списке, но учитываются квотой: {names}. "
                "Удалите их кнопкой «Очистить кэш без записей»: Настройки → "
                "«Дополнительные настройки» → блок «Диск и очередь загрузок» — "
                "или повысьте квоту."
            )
        except Exception:
            pass  # предупреждение не должно ломать старт

    @staticmethod
    def _sparse_extend(path, total: int) -> None:
        """TEST-09: расширить файл до total разрежённо (дыры без места)."""
        try:
            if os.name == "nt":
                from ..storage.cache import _extend_sparse_windows

                _extend_sparse_windows(Path(path), int(total))
            else:
                with open(path, "r+b") as fh:
                    fh.truncate(int(total))
        except OSError:
            with open(path, "r+b") as fh:
                fh.truncate(int(total))

    @staticmethod
    def _copy_ranges_sparse(source, target, ranges, total: int) -> None:
        """TEST-09: скопировать только сохранённые диапазоны в sparse-файл."""
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "wb"):
            pass
        ApplicationService._sparse_extend(target, total)
        with open(source, "rb") as src, open(target, "r+b") as dst:
            for start, end in ranges:
                src.seek(start)
                dst.seek(start)
                remaining = int(end) - int(start)
                while remaining > 0:
                    block = src.read(min(1024 * 1024, remaining))
                    if not block:
                        break
                    dst.write(block)
                    remaining -= len(block)
        with open(target, "r+b") as fh:
            fh.truncate(int(total))

    def _finish_gguf_import(
        self,
        source_final,
        *,
        name: str,
        release_id: str,
        safe_name: str,
        quantization: str,
        license: str = "unknown",
        piece_size: int,
        layer_count: int,
        total: int,
        kept: int,
        partial: bool,
        file_sha256: str,
        piece_hashes: list[str],
        sha1_piece_hashes: list[str],
        source_label: str,
        auto_publish: bool = False,
        status_cb=None,
        keep_ranges=None,
    ) -> TorrentEntry:
        """Общий хвост импорта GGUF: манифест/торрент/запись (URL и локальный файл, MODEL-01)."""

        if status_cb:
            status_cb("Сборка манифеста...")
        root = self.storage.release_dir(release_id)
        if root.exists() and any(root.iterdir()):
            shutil.rmtree(root, ignore_errors=True)
        model_rel = model_relative_path(safe_name)
        model_target = safe_relative_path(root, model_rel)
        model_target.parent.mkdir(parents=True, exist_ok=True)
        if partial and keep_ranges:
            # TEST-09: разрежённый кусочек по тензорным диапазонам.
            self._copy_ranges_sparse(source_final, model_target, keep_ranges, total)
        else:
            # copy only kept prefix to release dir
            with open(source_final, "rb") as src, open(model_target, "wb") as dst:
                remaining = kept if partial else total
                while remaining > 0:
                    block = src.read(min(1024 * 1024, remaining))
                    if not block:
                        break
                    dst.write(block)
                    remaining -= len(block)

        # build full manifest (describes full model size/hash/pieces)
        from ..storage.cache import build_synthetic_layer_map, gguf_tensor_summary, parse_gguf_layers
        from ..swarm.bep19 import build_torrent_bytes
        from ..trust.signing import sign_manifest

        try:
            layers = parse_gguf_layers(model_target, piece_size, total_size=total)
        except Exception as exc:
            # Частичный файл/иной формат: карта слоёв строится синтетически.
            self.log(
                f"Не удалось разобрать GGUF ({exc}); используется синтетическая карта слоёв"
            )
            layers = build_synthetic_layer_map(total, piece_size, layer_count)

        try:
            summary = gguf_tensor_summary(model_target)
            if summary["unknown_dtypes"]:
                self.log(
                    f"GGUF: неизвестные типы тензоров {summary['unknown_dtypes']} "
                    "(ядро может не поддерживать эти кванты); карта слоёв построена по смещениям"
                )
            # DIST-09: известный, но неподдерживаемый квант — честный отказ
            # с понятным сообщением вместо молчаливой деградации в stub.
            unsupported_names = sorted(
                name
                for name in summary["dtypes"]
                if not str(name).startswith("unknown(")
                and name not in ("F32", "F16", "BF16", "Q4_0", "Q4_1", "Q5_0", "Q5_1", "Q8_0", "Q4_K", "Q5_K", "Q6_K")
            )
            if unsupported_names:
                raise RuntimeError(
                    f"GGUF содержит неподдерживаемые типы тензоров {unsupported_names}: "
                    "ядро поддерживает F32/F16/BF16/Q4_0/Q4_1/Q5_0/Q5_1/Q8_0/Q4_K/Q5_K/Q6_K. "
                    "Скачайте версию модели с поддерживаемым квантованием."
                )
        except RuntimeError:
            raise
        except Exception:
            pass  # карта слоёв уже построена; сводка — только для предупреждений

        # Торрент повторяет раскладку релиза (MODEL-04, единый источник истины):
        # name = torrent_root_name(root), путь внутри — model/<safe_name>, чтобы
        # libtorrent сохранял байты ровно туда, где их проверяет verify().
        model_file = FileInfo(path=model_rel, size=total, sha256=file_sha256)
        infohash, torrent_bytes = build_torrent_bytes(
            root_name=torrent_root_name(root),
            piece_size=piece_size,
            files=[model_file],
            sha1_piece_hashes=sha1_piece_hashes,
        )

        manifest = Manifest(
            release_id=release_id,
            name=name,
            family="llama",
            license=license,
            version="1",
            quantization=quantization,
            total_size=total,
            piece_size=piece_size,
            files=[model_file],
            layers=layers,
            infohash=infohash,
            magnet=f"magnet:?xt=urn:btih:{infohash}&dn={name}",
            piece_hashes=piece_hashes,
            piece_hash_alg="sha256",
            kind="model",
            description=source_label + (f" (на диске {kept / 1024**3:.2f} ГБ из {total / 1024**3:.2f} ГБ, ожидание докачки)" if partial else ""),
        )
        # infohash обязан попасть в подпись, поэтому подписываем после сборки торрента.
        manifest = sign_manifest(manifest, self.signer)

        # save manifest.json
        manifest_path = root / "manifest.json"
        manifest_path.write_text(__import__("json").dumps(manifest.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

        # create entry with partial pieces
        entry = TorrentEntry(manifest=manifest, path=str(root), status=ModelStatus.CHECKING)
        piece_count = len(piece_hashes)
        entry.pieces = [PieceStatus.MISSING] * piece_count
        kept_pieces = min(piece_count, (kept + piece_size - 1) // piece_size) if piece_count else 0
        if not partial:
            kept_pieces = piece_count
        for i in range(min(kept_pieces, piece_count)):
            # last kept piece may be partial; mark as MISSING unless fully kept
            if partial and i == kept_pieces - 1:
                full_bytes_before = i * piece_size
                bytes_in_piece = min(piece_size, total - full_bytes_before)
                have_in_piece = max(0, min(bytes_in_piece, kept - full_bytes_before))
                if have_in_piece >= bytes_in_piece:
                    entry.pieces[i] = PieceStatus.VERIFIED
                else:
                    entry.pieces[i] = PieceStatus.MISSING
            else:
                entry.pieces[i] = PieceStatus.VERIFIED
        entry.downloaded = min(kept, total)
        entry.progress = entry.downloaded / max(total, 1)
        if partial:
            entry.verification = VerificationVerdict(
                label="Unverified",
                signer="",
                integrity=False,
                origin=False,
                reasons=["частичная загрузка: ожидается докачка от других сидов"],
            )
            entry.status = ModelStatus.PARTIAL
            entry.last_error = (
                f"Загружена только выделенная часть: {kept / 1024**3:.2f} ГБ из {total / 1024**3:.2f} ГБ. "
                "Недостающую часть могут докачать другие участники после публикации."
            )
        else:
            entry.verification = self.verify(manifest)
            entry.status = ModelStatus.READY if entry.verification.ok else ModelStatus.UNVERIFIED

        self._pending_entries.pop(entry.id, None)
        self.storage.save_torrent_bytes(manifest.release_id, torrent_bytes)
        self.store.save_torrent(entry)
        self.catalog.upsert(entry.manifest)
        self.swarm.add(entry)
        self.bus.publish("torrents", self.entries)
        self.log(f"Релиз добавлен: {name} ({entry.status})")

        if auto_publish:
            if status_cb:
                status_cb("Публикация...")
            try:
                # auto_publish включён пользователем (флажок в диалоге/мастере) — это и есть согласие R3.
                self.publish_release(entry.id, consent=True)
                entry = self.entry(entry.id) or entry
            except Exception as exc:
                # partial release can still be local; keep it visible
                self.log(f"Публикация частичного релиза не завершена: {exc}")
                entry = self.entry(entry.id) or entry
            if partial:
                entry.status = ModelStatus.PARTIAL
                entry.last_error = (
                    f"Загружена только выделенная часть: {kept / 1024**3:.2f} ГБ из {total / 1024**3:.2f} ГБ. "
                    "Недостающую часть могут докачать другие участники."
                )
                self.store.save_torrent(entry)
                self.bus.publish("torrents", self.entries)
        return entry
    def import_model_from_url(
        self,
        url: str,
        *,
        name: str = "",
        release_id: str = "",
        max_size_gb: float = 0.0,
        quantization: str = "Q4_K_M",
        piece_mb: int = 16,
        layers: int = 24,
        auto_publish: bool = False,
        allow_partial: bool = True,
        progress_cb=None,
        cancel_cb=None,
        pause_cb=None,
        status_cb=None,
    ) -> TorrentEntry:
        """Упрощённый импорт: URL -> скачивание -> манифест/торрент -> (опционально) публикация.

        ``pause_cb`` (UI-02): пока возвращает True, загрузка приостановлена
        между чанками (отмена по-прежнему проверяется внутри).

        Если лимит места меньше размера модели, поток читается полностью (чтобы вычислить
        хеши всех кусков для полного манифеста), но на диск сохраняется только выделенный
        префикс. Релиз получает статус «недокачанная» и может ждать докачки от других сидов.
        """
        from urllib.parse import unquote, urlparse
        from urllib.request import Request, urlopen

        url = str(url or "").strip()
        if not url:
            raise RuntimeError("Укажите ссылку на модель")
        if not url.lower().startswith(("http://", "https://")):
            raise RuntimeError("Поддерживаются только HTTP(S) ссылки")
        from ..pack.fetch import normalise_huggingface_url

        normalized_url = normalise_huggingface_url(url)
        if normalized_url != url:
            self.log(f"Ссылка Hugging Face нормализована (blob/raw → resolve): {normalized_url}")
            url = normalized_url
        if status_cb:
            status_cb("Загрузка модели...")

        keep_limit = int(max(0.0, float(max_size_gb)) * 1024**3)
        parsed = urlparse(url)
        fname = Path(unquote(parsed.path)).name or "model.gguf"
        if not fname.lower().endswith(".gguf"):
            fname = fname + ".gguf"
        safe_name = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in fname).strip("._") or "model.gguf"
        safe = "".join(ch if ch.isalnum() else "-" for ch in Path(safe_name).stem.lower()).strip("-")
        release_id = str(release_id or "").strip() or f"local/url/{safe[:40] or uuid.uuid4().hex[:8]}"
        name = str(name or "").strip() or Path(safe_name).stem

        existing = self.entry(release_id)
        if existing is not None and not (
            existing.status == ModelStatus.DOWNLOADING and not existing.manifest.files
        ):
            raise RuntimeError("такой релиз уже добавлен")

        download_dir = Path(self.storage.root) / "downloads"
        download_dir.mkdir(parents=True, exist_ok=True)
        source_part = download_dir / (safe_name + ".part")
        source_final = download_dir / safe_name

        req = Request(url, headers={"User-Agent": "TorrAi/0.1"})
        piece_size = max(1, int(piece_mb)) * 1024 * 1024
        layer_count = max(1, int(layers))
        total = 0
        downloaded = 0
        kept = 0
        file_hasher = hashlib.sha256()
        piece_hashes: list[str] = []
        sha1_piece_hashes: list[str] = []
        piece_hasher = hashlib.sha256()
        sha1_hasher = hashlib.sha1()
        piece_bytes = 0
        started = time.monotonic()
        with urlopen(req, timeout=30) as resp:  # noqa: S310 - user-provided model URL
            total = int(resp.headers.get("Content-Length") or 0)
            if total <= 0:
                raise RuntimeError("Сервер не сообщил размер файла (Content-Length). Нужна прямая ссылка на .gguf")
            if keep_limit and keep_limit < total and not allow_partial:
                raise RuntimeError(
                    f"Файл слишком большой ({total / 1024**3:.2f} ГБ), лимит {max_size_gb:.2f} ГБ"
                )
            reserve = keep_limit if (keep_limit and keep_limit < total) else total
            ok, reason = self.storage.quota_ok(reserve)
            if not ok:
                raise RuntimeError(reason)
            ranges = None
            sparse_pending = bool(keep_limit and keep_limit < total)
            probe_buffer = bytearray()
            probe_path = download_dir / (safe_name + ".probe")
            stream_offset = 0

            def _write_ranges(fh, data: bytes, base: int) -> None:
                end_global = base + len(data)
                for start, end in ranges or []:
                    if end <= base:
                        continue
                    if start >= end_global:
                        break
                    seg_start = max(start, base)
                    seg_end = min(end, end_global)
                    fh.seek(seg_start)
                    fh.write(data[seg_start - base : seg_end - base])

            failed_download = False
            try:
                with open(source_part, "wb") as fh:
                    try:
                        while True:
                            while pause_cb and pause_cb():
                                if cancel_cb and cancel_cb():
                                    raise RuntimeError("Загрузка отменена")
                                time.sleep(0.1)
                            if cancel_cb and cancel_cb():
                                raise RuntimeError("Загрузка отменена")
                            chunk = resp.read(1024 * 1024)
                            if not chunk:
                                break
                            downloaded += len(chunk)
                            file_hasher.update(chunk)
                            # hash full stream by pieces (for manifest SHA-256 and torrent SHA-1)
                            offset = 0
                            while offset < len(chunk):
                                take = min(piece_size - piece_bytes, len(chunk) - offset)
                                part = chunk[offset:offset + take]
                                piece_hasher.update(part)
                                sha1_hasher.update(part)
                                piece_bytes += take
                                offset += take
                                if piece_bytes == piece_size:
                                    piece_hashes.append(piece_hasher.hexdigest())
                                    sha1_piece_hashes.append(sha1_hasher.hexdigest())
                                    piece_hasher = hashlib.sha256()
                                    sha1_hasher = hashlib.sha1()
                                    piece_bytes = 0
                            # TEST-09: при частичном импорте сохраняем тензорные
                            # диапазоны в разреженный файл вместо префикса.
                            chunk_start = stream_offset
                            stream_offset += len(chunk)
                            if sparse_pending and ranges is None:
                                probe_buffer += chunk
                                if len(probe_buffer) >= 1024 * 1024:
                                    probe_path.write_bytes(bytes(probe_buffer))
                                    try:
                                        ranges = partial_keep_ranges(probe_path, keep_limit, total_size=total)
                                    except Exception:
                                        ranges = None
                                    if ranges:
                                        self._sparse_extend(source_part, total)
                                        _write_ranges(fh, bytes(probe_buffer), 0)
                                        kept = sum(end - start for start, end in ranges)
                                        probe_buffer.clear()
                                        probe_path.unlink(missing_ok=True)
                                    elif len(probe_buffer) > 64 * 1024 * 1024:
                                        sparse_pending = False
                                        fh.seek(0)
                                        fh.write(bytes(probe_buffer[:keep_limit]))
                                        kept = min(len(probe_buffer), keep_limit)
                                        probe_buffer.clear()
                                        probe_path.unlink(missing_ok=True)
                            elif ranges:
                                _write_ranges(fh, chunk, chunk_start)
                            elif not sparse_pending and (keep_limit <= 0 or kept < keep_limit):
                                can_write = len(chunk) if keep_limit <= 0 else min(len(chunk), keep_limit - kept)
                                if can_write > 0:
                                    fh.write(chunk[:can_write])
                                    kept += can_write
                            if progress_cb:
                                elapsed = max(time.monotonic() - started, 0.001)
                                progress_cb({
                                    "downloaded": downloaded,
                                    "total": total,
                                    "speed": downloaded / elapsed,
                                    "path": str(source_part),
                                    "partial": bool(keep_limit and keep_limit < total),
                                })
                        if sparse_pending and ranges is None and probe_buffer:
                            fh.seek(0)
                            fh.write(bytes(probe_buffer[:keep_limit]))
                            fh.truncate(min(len(probe_buffer), keep_limit))
                            kept = min(len(probe_buffer), keep_limit)
                        probe_path.unlink(missing_ok=True)
                    except BaseException:
                        failed_download = True
                        raise
            finally:
                if failed_download:
                    source_part.unlink(missing_ok=True)
                    probe_path.unlink(missing_ok=True)
        if downloaded <= 0:
            source_part.unlink(missing_ok=True)
            raise RuntimeError("Пустой ответ при загрузке модели")
        if downloaded != total:
            source_part.unlink(missing_ok=True)
            raise RuntimeError("Загрузка прервана: размер файла не совпадает")
        if piece_bytes > 0:
            piece_hashes.append(piece_hasher.hexdigest())
            sha1_piece_hashes.append(sha1_hasher.hexdigest())
        source_part.replace(source_final)
        partial = bool(keep_limit and keep_limit < total)
        if partial:
            self.log(f"Поток прочитан полностью (хеши получены). На диске сохранено {kept / 1024**3:.2f} ГБ из {total / 1024**3:.2f} ГБ")
        else:
            self.log(f"Модель скачана по ссылке: {source_final} ({downloaded / 1024**3:.2f} ГБ)")

        return self._finish_gguf_import(
            source_final,
            name=name,
            release_id=release_id,
            safe_name=safe_name,
            quantization=quantization,
            piece_size=piece_size,
            layer_count=layer_count,
            total=total,
            kept=kept,
            partial=partial,
            file_sha256=file_hasher.hexdigest(),
            piece_hashes=piece_hashes,
            sha1_piece_hashes=sha1_piece_hashes,
            source_label=f"Импортировано по ссылке: {url}",
            auto_publish=auto_publish,
            status_cb=status_cb,
            keep_ranges=ranges if ranges else None,
        )

    def import_local_model_file(
        self,
        path: str | Path,
        *,
        name: str = "",
        license: str = "unknown",
        quantization: str = "Q4_K_M",
        piece_mb: int = 16,
        layers: int = 24,
        auto_publish: bool = False,
        progress_cb=None,
        cancel_cb=None,
        status_cb=None,
        max_size_gb: float = 0.0,
        allow_partial: bool = False,
    ) -> TorrentEntry:
        """Импорт локального .gguf с диска (MODEL-01): хеши → общий манифест/торрент."""
        _detected, value = validate_import_source(str(path), "file")
        source = Path(value).expanduser()
        total = source.stat().st_size
        if total <= 0:
            raise RuntimeError("Файл модели пуст")
        # TEST-11: лимит места работает и для локального файла (sparse-кусочек
        # по тензорным диапазонам, как в URL-импорте TEST-09).
        keep_limit = int(max(0.0, float(max_size_gb)) * 1024**3)
        partial = bool(allow_partial and keep_limit and keep_limit < total)
        keep_ranges = None
        if partial:
            try:
                keep_ranges = partial_keep_ranges(source, keep_limit)
            except Exception:
                keep_ranges = None
        reserve = (
            sum(end - start for start, end in keep_ranges)
            if keep_ranges
            else (keep_limit if partial else total)
        )
        ok, reason = self.storage.quota_ok(reserve)
        if not ok:
            raise RuntimeError(reason)
        safe_name = safe_file_name(source.name)
        stem = "".join(
            ch if ch.isalnum() else "-" for ch in Path(safe_name).stem.lower()
        ).strip("-")
        release_id = f"local/file/{stem[:40] or uuid.uuid4().hex[:8]}"
        if self.entry(release_id) is not None:
            raise RuntimeError("такой релиз уже добавлен")
        resolved_name = str(name or "").strip() or Path(safe_name).stem
        piece_size = max(1, int(piece_mb)) * 1024 * 1024
        file_hasher = hashlib.sha256()
        piece_hashes: list[str] = []
        sha1_piece_hashes: list[str] = []
        piece_hasher = hashlib.sha256()
        sha1_hasher = hashlib.sha1()
        piece_bytes = 0
        downloaded = 0
        started = time.monotonic()
        with open(source, "rb") as fh:
            while True:
                if cancel_cb and cancel_cb():
                    raise RuntimeError("Импорт отменён")
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                downloaded += len(chunk)
                file_hasher.update(chunk)
                offset = 0
                while offset < len(chunk):
                    take = min(piece_size - piece_bytes, len(chunk) - offset)
                    part = chunk[offset:offset + take]
                    piece_hasher.update(part)
                    sha1_hasher.update(part)
                    piece_bytes += take
                    offset += take
                    if piece_bytes == piece_size:
                        piece_hashes.append(piece_hasher.hexdigest())
                        sha1_piece_hashes.append(sha1_hasher.hexdigest())
                        piece_hasher = hashlib.sha256()
                        sha1_hasher = hashlib.sha1()
                        piece_bytes = 0
                if progress_cb:
                    elapsed = max(time.monotonic() - started, 0.001)
                    progress_cb(
                        {
                            "downloaded": downloaded,
                            "total": total,
                            "speed": downloaded / elapsed,
                            "path": str(source),
                            "partial": partial,
                        }
                    )
        if piece_bytes > 0:
            piece_hashes.append(piece_hasher.hexdigest())
            sha1_piece_hashes.append(sha1_hasher.hexdigest())
        return self._finish_gguf_import(
            source,
            name=resolved_name,
            release_id=release_id,
            safe_name=safe_name,
            quantization=quantization,
            license=str(license or "").strip() or "unknown",
            piece_size=piece_size,
            layer_count=max(1, int(layers)),
            total=total,
            kept=sum(end - start for start, end in keep_ranges) if keep_ranges else (keep_limit if partial else total),
            partial=partial,
            file_sha256=file_hasher.hexdigest(),
            piece_hashes=piece_hashes,
            sha1_piece_hashes=sha1_piece_hashes,
            source_label=f"Импортировано из файла: {source}",
            auto_publish=auto_publish,
            status_cb=status_cb,
            keep_ranges=keep_ranges,
        )

    def import_model(
        self,
        source: str,
        *,
        kind: str = "auto",
        name: str = "",
        license: str = "Apache-2.0",
        family: str = "llama",
        quantization: str = "Q4_K_M",
        piece_mb: int = 16,
        layers: int = 24,
        size_gb: float = 2.0,
        max_size_gb: float = 0.0,
        auto_publish: bool = False,
        allow_partial: bool = True,
        progress_cb=None,
        cancel_cb=None,
        status_cb=None,
    ) -> TorrentEntry:
        """Единая точка импорта (MODEL-01): URL / файл .gguf / .torrent / magnet."""
        detected, value = validate_import_source(source, kind)
        if detected == "url":
            return self.import_model_from_url(
                value,
                name=name,
                max_size_gb=max_size_gb,
                quantization=quantization,
                piece_mb=piece_mb,
                layers=layers,
                auto_publish=auto_publish,
                allow_partial=allow_partial,
                progress_cb=progress_cb,
                cancel_cb=cancel_cb,
                status_cb=status_cb,
            )
        if detected == "file":
            return self.import_local_model_file(
                value,
                name=name,
                license=license,
                quantization=quantization,
                piece_mb=piece_mb,
                layers=layers,
                auto_publish=auto_publish,
                progress_cb=progress_cb,
                cancel_cb=cancel_cb,
                status_cb=status_cb,
                max_size_gb=max_size_gb,
                allow_partial=allow_partial,
            )
        if detected == "torrent":
            data = Path(value).expanduser().read_bytes()
            manifest = build_manifest_from_torrent_bytes(
                data, name=name, family=family, license=license, layers=layers
            )
            manifest = sign_manifest(manifest, self.signer)
            return self.add_torrent(manifest, torrent_bytes=data)
        manifest = build_manifest_from_magnet(
            value,
            name=name,
            family=family,
            license=license,
            size_gb=size_gb,
            layers=layers,
            piece_mb=piece_mb,
        )
        manifest = sign_manifest(manifest, self.signer)
        return self.add_torrent(manifest)

    def start_url_import_background(
        self,
        url: str,
        *,
        name: str = "",
        max_size_gb: float = 0.0,
        quantization: str = "Q4_K_M",
        piece_mb: int = 16,
        layers: int = 24,
        auto_publish: bool = False,
        allow_partial: bool = True,
    ) -> str:
        """Запустить загрузку по ссылке в фоне и вернуть release_id-заглушку."""
        safe = "".join(ch if ch.isalnum() else "-" for ch in (name or "url-model").lower()).strip("-") or uuid.uuid4().hex[:8]
        release_id = f"local/url/{safe[:32]}-{uuid.uuid4().hex[:6]}"
        title = name or url.rsplit("/", 1)[-1] or "Модель по ссылке"

        placeholder = Manifest(
            release_id=release_id,
            name=title,
            family="llama",
            license="unknown",
            quantization=quantization,
            total_size=0,
            piece_size=max(1, int(piece_mb)) * 1024 * 1024,
            files=[],
            layers=[],
            kind="bundle",
            description=f"Модель по ссылке: {url}",
        )
        entry = TorrentEntry(manifest=placeholder, path="", status=ModelStatus.DOWNLOADING, progress=0.0)
        entry.last_error = "Идёт загрузка..."
        self._pending_entries[release_id] = entry
        # ERR-02: placeholder намеренно НЕ пишется в БД — при ошибке воркера
        # пустой манифест оставался «призрачным» релизом после перезапуска.
        # Настоящий релиз сохранит себя сам по завершении импорта.
        self.bus.publish("torrents", self.entries)
        self.log(f"Запущена загрузка модели: {title}")

        def progress_cb(data: dict) -> None:
            downloaded = int(data.get("downloaded", 0) or 0)
            total = int(data.get("total", 0) or 0)
            entry.downloaded = downloaded
            if total > 0:
                entry.manifest.total_size = total
                entry.progress = min(downloaded / max(total, 1), 0.99)
            else:
                entry.manifest.total_size = downloaded
                entry.progress = 0.0
            entry.status = ModelStatus.DOWNLOADING
            entry.last_error = ""
            self.bus.publish("torrents", self.entries)

        def worker() -> None:
            try:
                real_entry = self.import_model_from_url(
                    url,
                    name=name,
                    release_id=release_id,
                    max_size_gb=max_size_gb,
                    quantization=quantization,
                    piece_mb=piece_mb,
                    layers=layers,
                    auto_publish=auto_publish,
                    allow_partial=allow_partial,
                    progress_cb=progress_cb,
                    status_cb=lambda msg: setattr(entry, "last_error", msg),
                )
                # import_model_from_url уже заменил placeholder на настоящий
                # релиз; убираем временную запись, если идентификаторы разошлись.
                self._pending_entries.pop(entry.id, None)
                if real_entry.id != entry.id:
                    self._pending_entries.pop(real_entry.id, None)
                # Для частичной фоновой загрузки: ждём пиров/сидов, затем авто-продолжаем.
                if real_entry.status == ModelStatus.PARTIAL:
                    self.wait_for_peers(real_entry.id)
                self.bus.publish("torrents", self.entries)
            except Exception as exc:
                entry.status = ModelStatus.ERROR
                entry.last_error = str(exc)
                # ERR-02: не персистим placeholder и в ветке ошибки —
                # запись видна в UI только в текущей сессии (_pending_entries).
                self.bus.publish("torrents", self.entries)
                self.log(f"Ошибка загрузки модели: {exc}")

        threading.Thread(target=worker, daemon=True, name="torrai-url-import").start()
        return release_id

    def pack_bundle(
        self,
        *,
        release_id: str,
        name: str,
        model_path: str | Path,
        agent_path: str | Path = "",
        family: str = "bundle",
        license: str = "Apache-2.0",
        version: str = "1",
        agent_version: str = "1",
        quantization: str = "Q4_K_M",
        piece_mb: int = 16,
        layers: int = 24,
        description: str = "",
        agent_url: str = "",
        agent_sha256: str = "",
    ) -> TorrentEntry:
        """Собрать локальный подписанный бандл «модель + код агента».

        Пакер копирует данные в каталог релиза, считает SHA-256 файлов, кусков
        и компонентов, после чего манифест подписывается. Дальше бандл ведёт
        себя как обычный релиз: его можно перепроверить, сидировать и
        опубликовать.
        """
        from ..pack.bundle import BundleComponent, BundlePacker
        from ..pack.fetch import fetch_agent_archive

        release_id = str(release_id or "").strip()
        name = str(name or "").strip()
        if not release_id:
            raise RuntimeError("release_id не может быть пустым")
        if not name:
            raise RuntimeError("название бандла не может быть пустым")
        existing = self.entry(release_id)
        if existing is not None:
            if not (existing.status == ModelStatus.DOWNLOADING and not existing.manifest.files):
                raise RuntimeError("такой релиз уже добавлен")
            self._pending_entries.pop(release_id, None)
        source_url = str(agent_url or "").strip()
        archive_sha256 = str(agent_sha256 or "").strip().lower()
        if source_url:
            if not archive_sha256:
                raise RuntimeError(
                    "для агента по ссылке нужен SHA-256 архива из подписанного манифеста"
                )
            cache = (
                Path(self.storage.root)
                / "state"
                / "agent_cache"
                / archive_sha256[:16]
            )
            if not cache.exists() or not any(cache.iterdir()):
                fetch_agent_archive(source_url, archive_sha256, cache)
                self.log(
                    f"агент скачан по ссылке и проверен по SHA-256: {source_url}"
                )
            agent_path = cache
        else:
            archive_sha256 = ""
        if not Path(agent_path).is_dir():
            raise RuntimeError(f"нет каталога агента: {agent_path}")
        root = self.storage.release_dir(release_id)
        if root.exists() and any(root.iterdir()):
            raise RuntimeError(f"каталог релиза уже не пуст: {root}")

        def check_quota(total_size: int) -> None:
            ok, reason = self.storage.quota_ok(total_size)
            if not ok:
                raise RuntimeError(reason)

        packer = BundlePacker(
            root,
            piece_size=max(1, int(piece_mb)) * 1024 * 1024,
            layers=max(1, int(layers)),
        )
        components = [
            BundleComponent("model", "model", model_path, "model", version=version),
            BundleComponent(
                "agent",
                "agent",
                agent_path,
                "agent",
                version=agent_version,
                source_url=source_url,
                archive_sha256=archive_sha256,
            ),
        ]
        try:
            result = packer.pack(
                release_id=release_id,
                name=name,
                components=components,
                signer=self.signer,
                family=family,
                license=license,
                version=version,
                quantization=quantization,
                description=description,
                quota_checker=check_quota,
            )
            entry = self.add_torrent(
                result.manifest,
                initial_progress=1.0,
                torrent_bytes=result.torrent_bytes,
            )
            ok, errors = self.verify_pieces(release_id)
            if not ok:
                self.remove_torrent(release_id)
                raise RuntimeError("R1: " + "; ".join(errors[:4]))
            entry.status = ModelStatus.READY
            entry.verification = self.verify(entry.manifest)
            self.store.save_torrent(entry)
            manifests = [
                item
                for item in self.catalog.load()
                if item.release_id != entry.manifest.release_id
            ] + [entry.manifest]
            self.catalog.save(manifests)
            self.bus.publish("torrents", self.entries)
            self.log(
                f"R1: упакован бандл {release_id}: "
                f"{len(entry.manifest.files)} файлов, "
                f"{len(entry.manifest.components)} компонентов"
            )
            return entry
        except Exception:
            shutil.rmtree(root, ignore_errors=True)
            raise

    def set_upload_limit(self, kbps: int) -> int:
        """MODEL-07/R6: лимит upload применяется сразу (libtorrent-сессия и симуляция)."""
        value = max(0, int(kbps))
        self.settings.upload_limit_kbps = value
        real = getattr(self.swarm, "_real", None)
        if real is not None:
            try:
                real.set_upload_limit(value)
            except Exception as exc:
                self.log(f"не удалось применить лимит upload к libtorrent: {exc}")
        return value

    def seed_from_cache(self, release_id: str) -> str:
        """R5/R6/R12: hardlink-вид создаётся только для проверенного релиза."""
        entry = self.entry(release_id)
        if entry is None:
            raise RuntimeError("нет такого релиза")
        allowed, reason = can_seed(entry, self.settings)
        if not allowed:
            raise RuntimeError(reason)
        allowed, reason = check_license(entry.manifest)
        if not allowed:
            raise RuntimeError(reason)
        path = self.storage.hardlink_view(entry.manifest)
        self.log(f"R5/R6: hardlink-сидинг подготовлен: {path}")
        return path

    def publish_release(self, release_id: str, *, consent: bool = False) -> Manifest:
        """R3/R4: опубликовать релиз, дополнив подписанный манифест хешами.

        Для распределения модели вместе с кодом агента важно, что надёжные
        хеши файлов и слоёв вычисляются из уже проверенного локального кэша и
        попадают в подпись. Непроверенные или частичные данные хешироваться
        не должны — иначе другие узлы примут мусор как эталон.

        MODEL-07/R3: без явного согласия пользователя (``consent=True`` —
        диалог согласия в UI или флажок автопубликации) публикация запрещена.
        """
        entry = self.entry(release_id)
        if entry is None:
            raise RuntimeError("нет такого релиза")
        if not consent:
            raise PermissionError("R3: публикация требует явного согласия пользователя")
        allowed, reason = can_seed(entry, self.settings)
        if not allowed:
            raise RuntimeError(reason)
        allowed, reason = check_license(entry.manifest)
        if not allowed:
            raise RuntimeError(reason)
        root = Path(entry.path) if entry.path else None
        if root is not None:
            for info in entry.manifest.files:
                if info.sha256 or not self._pieces_local(entry, info.piece_start, info.piece_end):
                    continue
                try:
                    target = safe_relative_path(root, info.path)
                except ValueError:
                    continue
                if target.exists() and target.stat().st_size >= info.size:
                    info.sha256 = hash_file(target)
            for layer in entry.manifest.layers:
                if layer.sha256 or not self._layer_local(entry, layer):
                    continue
                file = self._file_for_piece(entry, layer.piece_start)
                if file is None:
                    continue
                try:
                    target = safe_relative_path(root, file.path)
                except ValueError:
                    continue
                if target.exists() and target.stat().st_size >= file.size:
                    layer.sha256 = hash_layer_bytes(target, layer, entry.manifest.piece_size)
        signed = self.catalog.publish(entry.manifest, consent=consent)
        entry.manifest = signed
        entry.verification = self.verify(signed)
        self.store.save_torrent(entry)
        self.catalog.upsert(signed)
        self.log(f"R3: опубликован релиз {signed.release_id} с хешами файлов и слоёв")
        try:
            if not self.dht.publish_catalog(signed.to_dict()):
                self.log(
                    "PUB-01: публичный каталог DHT недоступен — релиз опубликован "
                    "только локально (включите публичный DHT и проверьте секрет сети)"
                )
        except Exception as exc:
            self.log(f"PUB-01: не удалось поставить релиз в публичный каталог DHT: {exc}")
        return signed

    def search_public_catalog(
        self,
        *,
        timeout: float = 2.0,
        cancel: Callable[[], bool] | None = None,
    ) -> list[dict]:
        """PUB-01: найти опубликованные релизы в публичном каталоге DHT."""
        if not getattr(self.settings, "layer_node_dht", False):
            return []
        if cancel is not None and cancel():
            return []
        entries = self.dht.search_catalog(timeout=timeout, cancel=cancel)
        if cancel is not None and cancel():
            return []
        local = {entry.id for entry in self.entries}
        for item in entries:
            item["local"] = item.get("release_id") in local
        return entries

    def import_catalog_release(
        self,
        release_id: str,
        *,
        trust_signer: bool = True,
        timeout: float = 2.0,
    ) -> TorrentEntry:
        """PUB-01: получить подписанный манифест из DHT и добавить релиз.

        Манифест обязан иметь проверяемую криптографическую подпись; при
        ``trust_signer=True`` ключ издателя добавляется в закреплённые (R3).
        """
        release_id = str(release_id or "").strip()
        if not release_id:
            raise RuntimeError("не указан release_id")
        if self.entry(release_id) is not None:
            raise RuntimeError(f"релиз уже добавлен: {release_id}")
        data = self.dht.fetch_catalog_manifest(release_id, timeout=timeout)
        if not data:
            raise RuntimeError(
                "не удалось получить подписанный манифест из публичного каталога DHT"
            )
        try:
            manifest = Manifest.from_dict(data)
        except (TypeError, ValueError, KeyError) as exc:
            raise RuntimeError(f"некорректный манифест из каталога: {exc}") from exc
        if manifest.release_id != release_id:
            raise RuntimeError("release_id манифеста не совпадает с каталогом")
        if not manifest.signature or not self.signer.verify(manifest, manifest.signature):
            raise RuntimeError("R3: подпись манифеста из каталога не проходит проверку")
        infohash = str(manifest.infohash or "").strip().lower()
        if infohash:
            for existing in self.entries:
                if str(existing.manifest.infohash or "").strip().lower() == infohash:
                    raise RuntimeError(
                        f"релиз с таким infohash уже добавлен: {existing.manifest.release_id}"
                    )
        if trust_signer:
            signer_key = str(manifest.signer or "").strip().lower()
            pinned = [str(key).strip().lower() for key in self.settings.pinned_public_keys]
            if signer_key and signer_key not in pinned:
                self.settings.pinned_public_keys = list(self.settings.pinned_public_keys) + [
                    signer_key
                ]
                self.settings_store.save(self.settings)
                self.log(f"R3: ключ издателя добавлен в доверенные: {signer_key[:16]}…")
        entry = self.add_torrent(manifest)
        self.catalog.upsert(manifest)
        self.bus.publish("torrents", self.entries)
        self.log(
            f"PUB-01: импортирован релиз из публичного каталога DHT: "
            f"{manifest.name} ({release_id})"
        )
        return entry

    def export_manifest(self, release_id: str, path: str | Path) -> Path:
        """MODEL-08: выгрузить манифест релиза в JSON для передачи другому узлу."""
        entry = self.entry(release_id)
        if entry is None:
            raise RuntimeError("нет такого релиза")
        target = self.catalog.export_manifest(entry.manifest, path)
        self.log(f"Манифест экспортирован: {target}")
        return target

    def import_manifest(
        self,
        path: str | Path,
        *,
        require_valid_signature: bool = False,
    ) -> TorrentEntry:
        """MODEL-08: импортировать manifest.json с дедупликацией по infohash.

        Чужие данные на диске не нужны: релиз добавляется, недостающие файлы
        докачиваются обычным путём. Подпись проверяется через ``verify()``:
        при ``require_valid_signature`` невалидная подпись — отказ импорта,
        иначе релиз добавляется, но остаётся заблокирован для run/seeding
        правилами R13/R6 до валидной подписи.
        """
        manifest = self.catalog.import_manifest_file(path)
        infohash_key = str(manifest.infohash).lower()
        for existing in self.entries:
            if str(existing.manifest.infohash or "").lower() == infohash_key:
                raise RuntimeError(
                    f"релиз с таким infohash уже добавлен: {existing.manifest.release_id}"
                )
            if existing.manifest.release_id == manifest.release_id:
                raise RuntimeError(f"релиз уже добавлен: {manifest.release_id}")
        verdict = self.verify(manifest)
        if manifest.signature and not verdict.origin:
            if require_valid_signature:
                raise RuntimeError(
                    "подпись манифеста не проходит проверку: "
                    + "; ".join(verdict.reasons[:2])
                )
            self.log(
                f"Импорт манифеста с непроверенной подписью ({manifest.release_id}): "
                + "; ".join(verdict.reasons[:2])
            )
        entry = self.add_torrent(manifest, defer_verify=True)
        self.catalog.upsert(manifest)
        if verdict.reasons:
            self.log(f"Манифест импортирован ({verdict.label}): {manifest.release_id}")
        return entry

    def license_decisions(self, manifest) -> list[dict[str, object]]:
        """TRUST-03: журнал лицензионных решений по манифесту (подпись/лицензия/takedown)."""
        decisions: list[dict[str, object]] = []
        allowed, reason = check_license(manifest)
        decisions.append(
            {
                "check": "license",
                "allowed": allowed,
                "reason": reason or "лицензия допускает распространение",
                "license": str(manifest.license or ""),
                "release_id": str(manifest.release_id or ""),
            }
        )
        blocked = is_blocked_release(manifest, self.settings)
        decisions.append(
            {
                "check": "takedown",
                "allowed": not blocked,
                "reason": "R12: релиз заблокирован (takedown)" if blocked else "релизы в takedown-списке отсутствуют",
                "release_id": str(manifest.release_id or ""),
            }
        )
        return decisions

    def block_release(self, release_id_or_infohash: str, *, blocked: bool = True) -> bool:
        """TRUST-03: добавить/убрать релиз из takedown-списка настроек."""
        value = str(release_id_or_infohash or "").strip()
        if not value:
            return False
        current = [str(item) for item in (self.settings.blocked_releases or [])]
        lowered = value.lower()
        current = [item for item in current if item.strip().lower() != lowered]
        if blocked:
            current.append(value)
        self.settings.blocked_releases = current
        self.save_settings()
        self.log(f"TRUST-03: {'заблокирован' if blocked else 'разблокирован'} релиз {value}")
        return True

    def export_trust(self, path: str | Path) -> Path:
        """TRUST-02: подписанный снапшот кредитов/репутации для переноса на другой узел."""
        import json as _json

        from ..trust.export_import import build_trust_export

        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        snapshot = build_trust_export(self.ledger, self.observer_key)
        target.write_text(
            _json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.log(f"Экспорт доверия записан: {target} (записей: {len(snapshot.records)})")
        return target

    def import_trust(self, path: str | Path) -> dict[str, int]:
        """TRUST-02: импортировать подписанный снапшот; локальные лучшие балансы сохраняются."""
        from ..trust.export_import import apply_trust_export, verify_trust_export

        data = Path(path).read_bytes()
        snapshot = verify_trust_export(data)
        result = apply_trust_export(self.ledger, snapshot)
        self.log(
            f"Импорт доверия от {snapshot.node_id}: применено {result['applied']}, "
            f"пропущено {result['skipped']}"
        )
        return result

    def remove_torrent(self, release_id: str, *, delete_files: bool = False) -> dict[str, object]:
        """MODEL-10: удалить релиз из списка; при ``delete_files`` — также кэш,
        seed-вид, .torrent, ядро и историю чатов этого релиза."""
        self._pending_entries.pop(release_id, None)
        self._wait_for_peers.discard(release_id)
        if release_id in self._verify_queue:
            self._verify_queue = [item for item in self._verify_queue if item != release_id]
        self.swarm.remove(release_id)
        self._dht_cache.pop(release_id, None)
        self.store.delete_torrent(release_id)
        result: dict[str, object] = {
            "release_id": release_id,
            "files_deleted": False,
            "bytes_freed": 0,
            "sessions_removed": 0,
        }
        if delete_files:
            from ..inference.node import unregister_layer_kernel

            info = self.storage.delete_release(release_id)
            unregister_layer_kernel(release_id)
            sessions_removed = self.store.delete_sessions_for_release(release_id)
            result.update(
                files_deleted=True,
                bytes_freed=int(info.get("bytes_freed", 0) or 0),
                sessions_removed=int(sessions_removed),
            )
            self.log(
                f"удалён релиз {release_id} с файлами "
                f"({info.get('bytes_freed', 0)} байт, сессий чата удалено: {sessions_removed})"
            )
        else:
            self.log(f"удалён релиз {release_id}")
        self.bus.publish("torrents", self.entries)
        return result

    def pause(self, release_id: str) -> None:
        self._wait_for_peers.discard(release_id)
        self.swarm.pause(release_id)

    def resume(self, release_id: str) -> None:
        self._wait_for_peers.discard(release_id)
        self.swarm.resume(release_id)

    def wait_for_peers(self, release_id: str) -> None:
        """Поставить частичную закачку в ожидание появления сидов/пиров."""
        entry = self.entry(release_id)
        if entry is None:
            return
        self._wait_for_peers.add(release_id)
        try:
            self.swarm.pause(release_id)
        except Exception:
            pass
        entry.status = ModelStatus.PARTIAL
        entry.last_error = "Ожидание других сидов/пиров для докачки..."
        self.store.save_torrent(entry)
        self.bus.publish("torrents", self.entries)

    def poll_waiting_partials(self) -> None:
        """Авто-продолжение частичных закачек при появлении пиров/сидов."""
        if not self._wait_for_peers:
            return
        for release_id in list(self._wait_for_peers):
            entry = self.entry(release_id)
            if entry is None:
                self._wait_for_peers.discard(release_id)
                continue
            if entry.status not in (ModelStatus.PARTIAL, ModelStatus.DOWNLOADING, ModelStatus.PAUSED, ModelStatus.QUEUED):
                self._wait_for_peers.discard(release_id)
                continue
            if entry.peers > 0 or entry.seeds > 0:
                self._wait_for_peers.discard(release_id)
                try:
                    self.swarm.resume(release_id)
                except Exception:
                    pass
                entry.status = ModelStatus.DOWNLOADING
                entry.last_error = "Подключён пир/сид — продолжается докачка."
                self.store.save_torrent(entry)
                self.bus.publish("torrents", self.entries)
                self.log(f"Докачка возобновлена после появления пира: {entry.manifest.name}")

    def set_torrent_priority(self, release_id: str, priority: int) -> None:
        """Ручной приоритет в очереди загрузок; сохраняется между запусками."""
        entry = self.entry(release_id)
        if entry is None:
            raise RuntimeError("нет такого релиза")
        entry.priority = max(0, min(9, int(priority)))
        self.swarm.set_entry_priority(release_id, entry.priority)
        self.store.save_torrent(entry)

    def set_piece_priority(self, release_id: str, indices: list[int], priority: int) -> None:
        self.swarm.set_priority(release_id, indices, priority)

    def set_runtime_loaded(self, release_id: str, loaded: bool) -> None:
        if entry := self.entry(release_id):
            entry.runtime_loaded = loaded
            entry.status = ModelStatus.RUNNING if loaded else ModelStatus.READY
            self.bus.publish("torrents", self.entries)

    @property
    def credit_balance(self) -> float:
        return self.ledger.balance(self.settings)

    def save_settings(self) -> None:
        self.ledger.set_trust(AttestationTrust.from_settings(self.settings))
        self.discovery.require_signed_ads = bool(
            getattr(self.settings, "require_signed_node_ads", False)
        )
        self.discovery.require_self_certified = bool(
            getattr(self.settings, "require_self_certified_node_ids", False)
        )
        if self.discovery.require_self_certified and self.observer_key is not None:
            from ..trust.observer_key import node_id_for_pubkey

            expected = node_id_for_pubkey(self.observer_key.public_hex)
            if expected and self.discovery.node_id != expected:
                self.discovery.node_id = expected
                self.layer_node.node_id = expected
                self.remote_layers.node_id = expected
                self.log(f"R26: самосертифицирующийся node_id {expected}")
        if self.discovery.require_signed_ads:
            self.discovery.set_pubkey_checker(self._node_pubkey_allowed)
        else:
            self.discovery.set_pubkey_checker(None)
        if hasattr(self, "dht"):
            self.dht.refresh_keys()
        if getattr(self, "gateway", None) and getattr(self.gateway, "scheduler", None):
            self.gateway.scheduler.configure(
                max_concurrent=int(self.settings.max_concurrent_generations or 0),
                max_per_session=int(self.settings.max_concurrent_per_session or 0),
                enabled=bool(self.settings.generation_queue_enabled),
            )
        if getattr(self, "swarm", None):
            self.swarm.rebalance()
        self.settings_store.save(self.settings)

    def _node_pubkey_allowed(self, node_id: str, pubkey: str) -> bool:
        """R25: объявление принимается только от закреплённого Ed25519-ключа."""
        try:
            return self.ledger.trust.key_allowed(
                str(node_id or ""), str(pubkey or ""), require_pin=True
            )
        except Exception:
            return False

    # ---------- R21: release-scoped reputation ----------
    def _known_dht_source(self, node_id: str, release_id: str, layer_index: int) -> bool:
        """R22: наблюдатель объявлен в DHT/LAN-каталоге этого релиза и слоя."""
        node_id = str(node_id or "").strip()
        release_id = str(release_id or "").strip()
        if not node_id or not release_id:
            return False
        try:
            index = int(layer_index)
        except (TypeError, ValueError, OverflowError):
            index = -1
        for info in self.discovery.nodes(release_id):
            if info.node_id != node_id or not info.valid:
                continue
            if index >= 0 and index not in info.layers:
                continue
            return True
        return False

    def _release_layer_hash(self, release_id: str, index: int) -> str:
        """SHA-256 слоя, зафиксированный в подписанном и проверенном манифесте."""
        entry = self.entry(str(release_id or "").strip())
        if entry is None or not entry.verification.ok:
            return ""
        try:
            position = int(index)
        except (TypeError, ValueError, OverflowError):
            return ""
        if position < 0 or position >= len(entry.manifest.layers):
            return ""
        return str(entry.manifest.layers[position].sha256 or "").strip().lower()

    def _release_layer_proof(self, target: str = "") -> tuple[str, int]:
        """Выбрать подписанный слой, к которому привязывается gossip-голос."""
        host = node_key(target) if target else ""
        allowed = {
            str(item).strip()
            for item in getattr(self.settings, "attestation_allowed_releases", []) or []
            if str(item).strip()
        }
        best: tuple[int, str, int] | None = None
        for entry in self.entries:
            if allowed and entry.id not in allowed:
                continue
            if not entry.verification.ok:
                continue
            target_layers: set[int] = set()
            if host:
                for info in self.discovery.nodes(entry.id):
                    if node_key(info.address) == host:
                        target_layers.update(info.layers)
                for peer in self.peers_for(entry):
                    if node_key(peer.address) == host:
                        target_layers.update(peer.layers)
            for layer in entry.manifest.layers:
                if not layer.sha256:
                    continue
                # Слой, который реально есть у опрашиваемого узла, предпочтительнее.
                rank = 0 if layer.index in target_layers else 1
                candidate = (rank, entry.id, layer.index)
                if best is None or candidate < best:
                    best = candidate
        if best is None:
            return "", -1
        return best[1], best[2]

    # ---------- distributed layer nodes ----------
    def _register_layer_sources(self) -> None:
        from pathlib import Path

        if not hasattr(self, "_kernel_logged"):
            self._kernel_logged: set[str] = set()
        for entry in self.entries:
            manifest = entry.manifest
            real_path = ""
            if manifest.files:
                candidate = Path(entry.path) / manifest.files[0].path
                if candidate.exists() and candidate.stat().st_size >= manifest.files[0].size:
                    real_path = str(candidate)
            # R1: объявляем и отдаём только полностью проверенные локальные слои.
            available = set(local_ready_layers(entry))
            memory = available if entry.runtime_loaded else set()
            self.layer_node.add_source(
                LayerSource(
                    manifest,
                    real_path,
                    available_layers=available,
                    memory_layers=memory,
                )
            )
            if real_path and entry.id not in self._kernel_logged:
                kernel = ensure_layer_kernel(entry.id, real_path, manifest.layers)
                if kernel:
                    self._kernel_logged.add(entry.id)
                    self.log(f"GGUF: загружен REAL-вычислитель слоёв из {Path(real_path).name}")

    def _advertise_loop(self) -> None:
        while not self._ad_stop.is_set():
            try:
                self._register_layer_sources()
                telemetry = self.layer_node.telemetry()
                for entry in self.entries:
                    layers = local_ready_layers(entry)
                    if not layers:
                        continue
                    source = self.layer_node.sources.get(entry.id)
                    memory = source.layers_memory() if source else []
                    self.discovery.advertise(
                        entry.id,
                        layers,
                        self.settings.layer_node_port,
                        self.settings.layer_node_tls,
                        memory_layers=memory,
                        queue_depth=float(telemetry.get("queue_depth", 0.0)),
                        load=float(telemetry.get("load", 0.0)),
                        bandwidth_mbps=float(
                            telemetry.get("bandwidth_mbps", 0.0)
                        ),
                    )
                    self.dht.publish(
                        entry.id, layers, self.settings.layer_node_port, self.settings.layer_node_tls
                    )
            except Exception as exc:
                self.log(f"ошибка объявления слоёв: {exc}")
            self._ad_stop.wait(5.0)

    def _orchestrator_loop(self) -> None:
        """Пинговать клоны и подтягивать редкие слои без блокировки UI."""
        self._orch_stop.wait(2.0)
        while not self._orch_stop.is_set():
            try:
                self.refresh_orchestrator()
            except Exception as exc:
                self.log(f"оркестратор: {exc}")
            interval = max(
                2.0, float(getattr(self.settings, "orchestrator_interval_s", 8.0) or 8.0)
            )
            self._orch_stop.wait(interval)

    def refresh_orchestrator(self, *, probe_limit: int = 16) -> dict[str, object]:
        """Снять живые пинги и попробовать дозалить дефицитные слои."""
        probed = 0
        failed = 0
        seen: set[str] = set()
        for entry in self.entries:
            for peer in self.peers_for(entry):
                value = str(peer.address or "")
                if not value or value in seen:
                    continue
                seen.add(value)
                if probed >= probe_limit:
                    break
                try:
                    if self.orchestrator.probe(value) is None:
                        failed += 1
                    else:
                        probed += 1
                except Exception:
                    failed += 1
            if probed >= probe_limit:
                break
        replicated: list[dict] = []
        for entry in self.incomplete_entries():
            if not self.settings.auto_replicate_layers:
                break
            result = self.orchestrator.auto_replicate(
                entry,
                self.peers_for(entry),
                fetcher=self._replicate_layer,
            )
            if result.get("fetched"):
                replicated.append({"release_id": entry.id, **result})
                self.store.save_torrent(entry)
                self.bus.publish("torrents", self.entries)
        return {"probed": probed, "failed": failed, "replicated": replicated}

    def replicate_layer(self, release_id: str, index: int) -> bool:
        """UI-07: реплицировать один выбранный слой у лучшего клона (публичная операция UI)."""
        entry = self.entry(release_id)
        if entry is None:
            raise RuntimeError("нет такого релиза")
        layer_index = int(index)
        if not (0 <= layer_index < len(entry.manifest.layers)):
            raise RuntimeError(f"нет слоя с индексом {layer_index}")
        peers = self.peers_for(entry)
        choice = self.orchestrator.select_seed(entry, layer_index, peers, purpose="replication")
        if choice is None:
            self.log(f"репликация: для слоя {layer_index} нет доступного клона")
            return False
        return self._replicate_layer(entry, layer_index, choice.peer)

    def _replicate_layer(self, entry: TorrentEntry, index: int, peer) -> bool:
        """Скачать конкретный слой у выбранного оркестратором клона."""
        layer = entry.manifest.layers[index]
        if reason := self._layer_hash_error(layer):
            self._log_once(("sha256", entry.id, index), reason)
            return False
        try:
            data = self.remote_layers.fetch_layer(
                peer.address, entry.id, index, layer.sha256
            )
        except Exception as exc:
            # ERR-03: дедупликация одинакового отказа в логе (окно 600 с по
            # ключу пир+релиз+слой) — в events живого узла были сотни
            # одинаковых строк «не отдал слой … 404» подряд.
            self._log_once(
                (peer.address, entry.id, index),
                f"репликация: {peer.address} не отдал слой {index}: {exc}",
            )
            return False
        if not self._store_layer(entry, layer, data):
            return False
        previous = self.layer_node.sources.get(entry.id)
        source_path = previous.path if previous is not None else ""
        if entry.manifest.files and entry.path:
            candidate = Path(entry.path) / entry.manifest.files[0].path
            if candidate.exists() and candidate.stat().st_size >= entry.manifest.files[0].size:
                source_path = str(candidate)
        available = set(local_ready_layers(entry))
        self.layer_node.add_source(
            LayerSource(
                entry.manifest,
                source_path,
                available_layers=available,
                memory_layers=available if entry.runtime_loaded else set(),
            )
        )
        return True

    def _gossip_loop(self) -> None:
        # Дать discovery/DHT время найти узлы перед первым обменом.
        self._gossip_stop.wait(10.0)
        while not self._gossip_stop.is_set():
            try:
                accepted = self.gossip_reputation()
                if accepted:
                    self.log(f"R12: принято подписанных наблюдений репутации: {accepted}")
            except Exception as exc:
                self.log(f"ошибка gossip репутации: {exc}")
            self._gossip_stop.wait(60.0)

    def gossip_reputation(self, *, max_nodes: int = 12, max_targets: int = 24) -> int:
        """Обменять подписанные оценки с известными узлами (не консенсус)."""
        if not self.settings.reputation_gossip_enabled:
            return 0
        local_keys = {node_key(self.layer_node.address)} if self.layer_node.address else set()
        nodes: dict[str, str] = {}
        for info in self.discovery.nodes():
            if info.node_id == self.discovery.node_id:
                continue
            key = node_key(info.address)
            if key and key not in local_keys:
                nodes[key] = info.address
        for record in self.ledger.all():
            key = node_key(record.address)
            if key and key not in local_keys and key not in nodes:
                nodes[key] = record.address or key
        targets = set(nodes)
        targets.update(record.key for record in self.ledger.all())
        for entry in self.entries:
            for peer in self.peers_for(entry):
                key = node_key(peer.address)
                if key and key not in local_keys:
                    targets.add(key)
        targets.discard("")
        trust = AttestationTrust.from_settings(self.settings)
        need_proof = (
            trust.require_release
            or bool(trust.allowed_releases)
            or trust.min_release_service_mb > 0
            or trust.require_service_receipt
        )
        accepted = 0
        for target in list(targets)[:max_targets]:
            release_id, layer_index = (
                self._release_layer_proof(target) if need_proof else ("", -1)
            )
            for address in list(nodes.values())[:max_nodes]:
                try:
                    accepted += self.remote_layers.fetch_attestations(
                        address, target, release_id, layer_index
                    )
                except Exception:
                    continue
        return accepted

    def peers_for(self, entry: TorrentEntry) -> list:
        """R12: discovered authenticated nodes + swarm peers + live telemetry."""
        peers = list(entry.peer_list)
        known = {peer.address for peer in peers}
        for peer in self.discovery.peers(entry.id):
            if peer.address not in known:
                peers.append(peer)
        orchestrator = getattr(self, "orchestrator", None)
        if orchestrator is not None:
            return orchestrator.merge_peers(peers)
        return peers

    def inference_peers(self, entry: TorrentEntry | None) -> list:
        """Удалённые узлы нужны только распределённому режиму."""
        if entry is None or self.settings.inference_mode != "distributed":
            return []
        return self.peers_for(entry)

    def apply_download_priorities(self, entry: TorrentEntry) -> None:
        """R7: критические, редкие и дефицитные клоны получают высокий приоритет."""
        orchestrator = getattr(self, "orchestrator", None)
        if orchestrator is not None:
            order = orchestrator.download_order(entry, self.peers_for(entry))
        else:
            order = [layer.index for layer in entry.manifest.layers]
        for rank, index in enumerate(order):
            if index >= len(entry.manifest.layers):
                continue
            layer = entry.manifest.layers[index]
            priority = 7 if layer.critical else max(1, 6 - min(4, rank // 4))
            indices = list(piece_indices(layer.piece_start, layer.piece_end, len(entry.pieces)))
            if indices:
                self.set_piece_priority(entry.id, indices, priority)

    @staticmethod
    def _file_for_piece(entry: TorrentEntry, piece_index: int):
        """Найти файл, покрывающий кусок (для одного файла range может быть не заполнен)."""
        files = entry.manifest.files
        if len(files) == 1:
            return files[0]
        for info in files:
            end = max(info.piece_end, info.piece_start)
            if info.piece_start <= piece_index <= end:
                return info
        return None

    def _pieces_local(self, entry: TorrentEntry, start: int, end: int) -> bool:
        indices = list(piece_indices(start, end, len(entry.pieces)))
        return bool(indices) and all(entry.pieces[i] == PieceStatus.VERIFIED for i in indices)

    def _layer_local(self, entry: TorrentEntry, layer) -> bool:
        return self._pieces_local(entry, layer.piece_start, layer.piece_end)

    def _layer_hash_error(self, layer) -> str:
        """R1: без подписанного хеша слой по сети принимать нельзя."""
        if not getattr(self.settings, "require_layer_sha256", True):
            return ""
        if layer.sha256:
            return ""
        return "R1: у слоя нет SHA-256 в подписанном манифесте, сетевая догрузка запрещена"

    def verify_pieces(self, release_id: str, indices: list[int] | None = None) -> tuple[bool, list[str]]:
        """R1: проверить наличные куски релиза против хешей из манифеста."""
        entry = self.entry(release_id)
        if entry is None:
            return False, ["нет такого релиза"]
        return verify_manifest_pieces(
            self.storage.release_dir(entry.id), entry.manifest, indices
        )

    def recheck_report(self, release_id: str) -> dict[str, object]:
        """MODEL-06: структурированный отчёт перепроверки (файлы/куски/слои + подпись).

        Побочный эффект: обновляет ``entry.verification`` как обычный reverify.
        """
        entry = self.entry(release_id)
        if entry is None:
            raise RuntimeError("нет такого релиза")
        manifest = entry.manifest
        root = Path(entry.path) if entry.path else self.storage.release_dir(entry.id)
        verdict = self.verify(manifest)
        entry.verification = verdict

        files_report: list[dict[str, object]] = []
        for info in manifest.files:
            try:
                target = safe_relative_path(root, info.path)
            except ValueError:
                files_report.append({"path": info.path, "present": False, "size_ok": False, "sha256_ok": False})
                continue
            present = target.exists()
            size_ok = present and target.stat().st_size >= max(0, int(info.size))
            sha256_ok: bool | None = None
            if present and info.sha256:
                sha256_ok = size_ok and hash_file(target) == info.sha256.lower()
            files_report.append(
                {"path": info.path, "present": present, "size_ok": bool(size_ok), "sha256_ok": sha256_ok}
            )

        piece_map = verify_manifest_piece_map(root, manifest) if manifest.piece_hashes else {}
        total_pieces = piece_count(manifest.total_size, manifest.piece_size)
        pieces_report = {
            "total": total_pieces,
            "verified": sum(1 for ok in piece_map.values() if ok),
            "failed": sorted(i for i, ok in piece_map.items() if not ok),
            "missing": max(0, total_pieces - len(piece_map)),
            "has_hashes": bool(manifest.piece_hashes),
        }

        layer_map = layer_integrity_map(root, manifest)
        layers_report = {
            "total": len(manifest.layers),
            "verified": sum(1 for ok in layer_map.values() if ok),
            "failed": sorted(i for i, ok in layer_map.items() if not ok),
            "missing_hash": sum(1 for layer in manifest.layers if not getattr(layer, "sha256", "")),
        }

        ok = bool(
            verdict.ok
            and not pieces_report["failed"]
            and not layers_report["failed"]
            and all(f["present"] and f["size_ok"] and f["sha256_ok"] is not False for f in files_report)
        )
        return {
            "release_id": release_id,
            "ok": ok,
            "verdict": {"label": verdict.label, "signer": verdict.signer, "reasons": list(verdict.reasons)},
            "files": files_report,
            "pieces": pieces_report,
            "layers": layers_report,
        }

    def _dht_holders(self, entry: TorrentEntry, index: int | None = None, *, refresh: bool = False) -> list:
        """Найти держателей слоя через DHT, кэшируя результат на 30 секунд."""
        if not self.settings.layer_node_dht:
            return []
        now = time.monotonic()
        cached = self._dht_cache.get(entry.id)
        nodes = cached[1] if cached and now - cached[0] <= 30.0 and not refresh else None
        if nodes is None:
            nodes = list(self.dht.lookup(entry.id, None))
            self._dht_cache[entry.id] = (now, nodes)
        local = {node_key(self.layer_node.address)} if self.layer_node.address else set()
        return [
            node
            for node in nodes
            if node.node_id != self.discovery.node_id
            and node_key(node.address) not in local
            and (index is None or index in node.layers)
        ]

    def _layer_bytes_ok(self, entry: TorrentEntry, layer) -> bool:
        """TEST-01: байты слоя в локальном кэше совпадают с хешем манифеста."""
        if not layer.sha256:
            return True
        file = self._file_for_piece(entry, layer.piece_start)
        if file is None or not entry.path:
            return False
        try:
            target = safe_relative_path(entry.path, file.path)
        except ValueError:
            return False
        if not target.exists():
            return False
        piece_size = max(1, entry.manifest.piece_size)
        layer_offset = getattr(layer, "offset", 0) or layer.piece_start * piece_size
        offset = layer_offset - file.piece_start * piece_size
        if offset < 0:
            return False
        try:
            with open(target, "rb") as fh:
                fh.seek(offset)
                data = fh.read(layer.size)
        except OSError:
            return False
        if len(data) == layer.size and hashlib.sha256(data).hexdigest() == layer.sha256.lower():
            return True
        # Синтетический источник отдаёт укороченные байты (длина < layer.size):
        # сверяем именно столько байт с начала региона слоя.
        try:
            from ..inference.node import synthetic_layer_bytes

            synth_len = min(
                len(synthetic_layer_bytes(entry.manifest.release_id, layer)),
                layer.size,
            )
        except Exception:
            synth_len = 0
        return (
            0 < synth_len < layer.size
            and hashlib.sha256(data[:synth_len]).hexdigest() == layer.sha256.lower()
        )

    def _layer_piece_complete(self, entry: TorrentEntry, piece_index: int) -> bool:
        """TEST-01: все слои, покрывающие кусок, присутствуют побайтно."""
        for other in entry.manifest.layers:
            if other.piece_start <= piece_index <= other.piece_end and not self._layer_bytes_ok(entry, other):
                return False
        return True

    def _store_layer(self, entry: TorrentEntry, layer, data: bytes) -> bool:
        """Записать проверенные байты слоя в кэш и отметить его куски (R1/R5)."""
        if not data:
            self.log(f"слой {layer.index}: источник вернул пустые байты")
            return False
        file = self._file_for_piece(entry, layer.piece_start)
        if file is None or not entry.path:
            return False
        body = data[: layer.size]
        if layer.sha256 and hashlib.sha256(body).hexdigest() != layer.sha256.lower():
            self.log(f"R1: отклонён слой {layer.index}: SHA-256 не совпал с манифестом")
            return False
        try:
            target = safe_relative_path(entry.path, file.path)
        except ValueError as exc:
            self.log(f"R5: {exc}")
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        piece_size = max(1, entry.manifest.piece_size)
        # TEST-01: пишем по байтовому offset слоя (несколько слоёв в одном
        # куске не должны перезаписывать друг друга с начала куска).
        layer_offset = getattr(layer, "offset", 0) or layer.piece_start * piece_size
        offset = max(0, layer_offset - file.piece_start * piece_size)
        with open(target, "r+b") as fh:
            fh.seek(offset)
            fh.write(body)
        # TEST-01: кусок VERIFIED только когда все слои, покрывающие его,
        # побайтно совпадают с манифестом. Раньше первый слой куска метил
        # весь кусок готовым, и докачка остальных слоёв того же куска
        # пропускалась по _layer_local — файл оставался с дырами.
        for i in piece_indices(layer.piece_start, layer.piece_end, len(entry.pieces)):
            entry.pieces[i] = (
                PieceStatus.VERIFIED
                if self._layer_piece_complete(entry, i)
                else PieceStatus.MISSING
            )
        verified = sum(1 for piece in entry.pieces if piece == PieceStatus.VERIFIED)
        entry.downloaded = min(entry.manifest.total_size, verified * piece_size)
        entry.progress = entry.downloaded / max(entry.manifest.total_size, 1)
        if entry.progress >= 0.999 and entry.status not in (
            ModelStatus.PAUSED,
            ModelStatus.RUNNING,
        ):
            entry.status = ModelStatus.SEEDING
        return True

    def fetch_layer(self, entry: TorrentEntry, index: int) -> bytes:
        layer = entry.manifest.layers[index]
        if reason := self._layer_hash_error(layer):
            self._log_once(("sha256", entry.id, index), reason)
            raise RuntimeError(reason)
        try:
            data = self.webseeds.fetch_layer(entry, index, layer.sha256)
            if data is not None:
                return data
        except Exception as exc:
            self.log(f"web-seed не отдал слой {index}: {exc}")
        candidates = list(self.discovery.nodes(entry.id))
        candidates.extend(self._dht_holders(entry, index))
        seen: set[str] = set()
        unique = []
        for node in candidates:
            if node.address not in seen:
                seen.add(node.address)
                unique.append(node)
        unique.sort(
            key=lambda node: (
                -self.ledger.reputation(node.address, self.settings.mesh_secret),
                node.latency_ms,
            )
        )
        for node in unique:
            if index not in node.layers:
                continue
            try:
                return self.remote_layers.fetch_layer(node.address, entry.id, index, layer.sha256)
            except Exception as exc:
                self.log(f"узел {node.address} не отдал слой {index}: {exc}")
        raise RuntimeError("нет доступных узлов с этим слоем")

    def _refresh_verification_after_download(self, entry: TorrentEntry) -> None:
        """TEST-02: после полной докачки кусков вердикт устаревает в момент add.

        Без рефреша integrity=False (файла ещё не было) блокирует R13-run,
        хотя статус уже READY и куски сверены по хешам манифеста.
        """
        if any(piece != PieceStatus.VERIFIED for piece in entry.pieces):
            return
        if self._has_partial_local_files(entry.manifest, entry.path):
            return
        entry.verification = self.verify(entry.manifest)
        if entry.verification.ok:
            self._sync_local_pieces(entry)
            entry.status = ModelStatus.READY
            entry.last_error = ""

    def download_from_webseeds(self, entry: TorrentEntry, max_layers: int = 4) -> list[int]:
        """Холодный старт: догрузить отсутствующие слои через web-seeds (R1/R6)."""
        if not self.settings.webseeds_enabled:
            return []
        fetched: list[int] = []
        for layer in entry.manifest.layers:
            if len(fetched) >= max_layers:
                break
            if self._layer_local(entry, layer):
                continue
            # TEST-01: слой уже на месте и все его куски полны — не качать повторно.
            if self._layer_bytes_ok(entry, layer) and all(
                self._layer_piece_complete(entry, piece_index)
                for piece_index in piece_indices(layer.piece_start, layer.piece_end, len(entry.pieces))
            ):
                continue
            if reason := self._layer_hash_error(layer):
                self._log_once(
                    ("sha256", entry.id, layer.index),
                    f"слой {layer.index}: {reason}",
                )
                continue
            data = self.webseeds.fetch_layer(entry, layer.index, layer.sha256)
            if data is None or not self._store_layer(entry, layer, data):
                continue
            fetched.append(layer.index)
            self.log(f"web-seed: слой {layer.index} записан в кэш")
        if fetched:
            self._refresh_verification_after_download(entry)
            self.store.save_torrent(entry)
            self.bus.publish("torrents", self.entries)
        return fetched

    def download_from_dht(
        self, entry: TorrentEntry, max_layers: int = 8, *, refresh: bool = False
    ) -> list[int]:
        """Догрузить слои от узлов, найденных в DHT, в порядке R7 (R1/R9/R12)."""
        if not self.settings.layer_node_dht:
            return []
        nodes = self._dht_holders(entry, None, refresh=refresh)
        if not nodes:
            return []
        peers = [
            node.as_peer(self.ledger.reputation(node.address, self.settings.mesh_secret))
            for node in nodes
        ]
        orchestrator = getattr(self, "orchestrator", None)
        order = (
            orchestrator.download_order(entry, peers)
            if orchestrator is not None
            else [layer.index for layer in entry.manifest.layers]
        )
        fetched: list[int] = []
        for index in order:
            if len(fetched) >= max_layers or index >= len(entry.manifest.layers):
                break
            layer = entry.manifest.layers[index]
            if self._layer_local(entry, layer):
                continue
            # TEST-01: слой уже на месте и все его куски полны — не качать повторно.
            if self._layer_bytes_ok(entry, layer) and all(
                self._layer_piece_complete(entry, piece_index)
                for piece_index in piece_indices(layer.piece_start, layer.piece_end, len(entry.pieces))
            ):
                continue
            if reason := self._layer_hash_error(layer):
                self._log_once(
                    ("sha256", entry.id, layer.index),
                    f"слой {layer.index}: {reason}",
                )
                continue
            holders = [node for node in nodes if index in node.layers]
            if orchestrator is not None:
                choice = orchestrator.select_seed(entry, index, peers)
                if choice is not None:
                    holders.sort(
                        key=lambda node: (node.address != choice.peer.address, node.latency_ms)
                    )
            else:
                holders.sort(
                    key=lambda node: (
                        -self.ledger.reputation(node.address, self.settings.mesh_secret),
                        node.latency_ms,
                    )
                )
            for node in holders[: max(1, self.settings.max_remote_hops)]:
                try:
                    data = self.remote_layers.fetch_layer(
                        node.address, entry.id, index, layer.sha256
                    )
                except Exception as exc:
                    if orchestrator is not None:
                        orchestrator.mark_failure(node.address, str(exc))
                    self.log(f"DHT-узел {node.address} не отдал слой {index}: {exc}")
                    continue
                if self._store_layer(entry, layer, data):
                    fetched.append(index)
                    if orchestrator is not None:
                        orchestrator.mark_success(node.address)
                    self.log(f"DHT: слой {index} загружен от {node.address}")
                    break
        if fetched:
            self._refresh_verification_after_download(entry)
            self.store.save_torrent(entry)
            self.bus.publish("torrents", self.entries)
        return fetched

    def incomplete_entries(self) -> list[TorrentEntry]:
        """Модели, у которых не все куски проверены локально."""
        items = [
            entry
            for entry in self.entries
            if entry.progress < 0.999
            or any(piece != PieceStatus.VERIFIED for piece in entry.pieces)
        ]
        items.sort(
            key=lambda e: (-int(e.priority), e.progress, e.manifest.name.lower())
        )
        return items

    def heal_incomplete(self, release_id: str, max_layers: int = 8) -> dict[str, object]:
        """Попытаться докачать недостающие слои выбранной модели (R1/R6/R7)."""
        entry = self.entry(release_id)
        if entry is None:
            raise RuntimeError("нет такого релиза")
        self.resume(release_id)
        self.apply_download_priorities(entry)
        # HEALING выставляем после resume/rebalance, иначе те вернут DOWNLOADING/QUEUED.
        entry.status = ModelStatus.HEALING
        self.store.save_torrent(entry)
        self.bus.publish("torrents", self.entries)
        fetched_web: list[int] = []
        fetched_dht: list[int] = []
        errors: list[str] = []
        try:
            fetched_web = self.download_from_webseeds(entry, max_layers=max_layers)
        except Exception as exc:
            errors.append(f"web-seed: {exc}")
        try:
            fetched_dht = self.download_from_dht(entry, max_layers=max_layers, refresh=True)
        except Exception as exc:
            errors.append(f"DHT: {exc}")
        replicated: list[int] = []
        if self._layer_missing(entry):
            try:
                result = self.orchestrator.auto_replicate(
                    entry,
                    self.peers_for(entry),
                    fetcher=self._replicate_layer,
                    max_layers=max_layers,
                    force=True,
                )
                replicated = list(result.get("fetched", []))
                errors.extend(str(item) for item in result.get("errors", []))
            except Exception as exc:
                errors.append(f"репликация: {exc}")
        self._sync_partial_pieces(entry)
        missing = sum(1 for p in entry.pieces if p != PieceStatus.VERIFIED)
        if missing == 0 and not self._has_partial_local_files(entry.manifest, entry.path):
            entry.verification = self.verify(entry.manifest)
            if entry.verification.ok:
                self._sync_local_pieces(entry)
                entry.status = ModelStatus.READY
                entry.last_error = ""
            else:
                entry.status = ModelStatus.UNVERIFIED
                entry.last_error = "; ".join(entry.verification.reasons[:2])
        else:
            entry.status = ModelStatus.PARTIAL
            entry.last_error = (
                f"Докачка не завершена: не хватает кусков {missing} из {len(entry.pieces)}."
            )
        self.store.save_torrent(entry)
        self.bus.publish("torrents", self.entries)
        return {
            "release_id": release_id,
            "webseed_layers": fetched_web,
            "dht_layers": fetched_dht,
            "replicated_layers": replicated,
            "missing_pieces": missing,
            "progress": entry.progress,
            "status": entry.status.value,
            "errors": errors,
        }

    @staticmethod
    def _layer_missing(entry: TorrentEntry) -> bool:
        return any(piece != PieceStatus.VERIFIED for piece in entry.pieces)

    def storage_status(self) -> dict:
        """Квота и занятость диска в форме, удобной для UI/API."""
        tier = str(getattr(self.settings, "storage_tier", "auto") or "auto").lower()
        quota_gb = float(getattr(self.settings, "quota_gb", 0.0) or 0.0)
        if tier == "hdd":
            quota_gb = float(getattr(self.settings, "quota_hdd_gb", 0.0) or quota_gb)
        elif tier == "ssd":
            quota_gb = float(getattr(self.settings, "quota_ssd_gb", 0.0) or quota_gb)
        return {
            "tier": tier,
            "used_bytes": self.storage.used_bytes(),
            "free_bytes": self.storage.free_bytes(),
            "quota_bytes": max(0, int(quota_gb * 1024**3)),
        }

    def orchestrator_status(
        self, release_id: str = "", *, with_peers: bool = True
    ) -> dict:
        """Полная картина торрент-слоя: клоны, память, пинги, очереди, маршруты."""
        entry = self.entry(release_id) if release_id else None
        queues = (
            self.gateway.scheduler.snapshot()
            if getattr(self.gateway, "scheduler", None)
            else {}
        )
        snapshot = self.orchestrator.snapshot(
            entry,
            self.peers_for(entry) if entry is not None else None,
            queues=queues,
        )
        snapshot["node"] = self.layer_node.telemetry()
        snapshot["storage"] = self.storage_status()
        snapshot["tokens"] = self.token_counters()
        snapshot["network"] = {
            "mode": self.network_mode,
            "hybrid": bool(getattr(self.settings, "hybrid_network", True)),
            "lan": bool(getattr(self.settings, "discovery_enabled", True)),
            "dht": bool(getattr(self.settings, "layer_node_dht", True)),
            "webseeds": bool(getattr(self.settings, "webseeds_enabled", True)),
        }
        snapshot["download_queue"] = [
            {
                "release_id": item.id,
                "name": item.manifest.name,
                "priority": item.priority,
                "progress": round(item.progress, 4),
                "status": item.status.value,
            }
            for item in self.incomplete_entries()[:20]
        ]
        if not with_peers:
            snapshot.pop("peers", None)
        return snapshot

    def node_status(self) -> list[dict]:
        return [
            {
                "address": info.address,
                "release": info.release_id,
                "layers": ", ".join(str(i) for i in sorted(info.layers)[:12]),
                "memory_layers": ", ".join(
                    str(i) for i in sorted(info.layers_memory)[:12]
                ),
                "queue_depth": info.queue_depth,
                "load": info.load,
                "bandwidth_mbps": info.bandwidth_mbps,
                "alive": info.alive,
                "latency_ms": info.latency_ms,
                "last_seen": round(time.time() - info.last_seen, 1),
                "source": info.source,
                "reputation": self.ledger.reputation(info.address, self.settings.mesh_secret),
                "tls": info.tls,
            }
            for info in self.discovery.nodes()
        ]

    def shutdown(self) -> None:
        self._verify_stop.set()
        if self._verify_thread:
            self._verify_thread.join(timeout=2.0)
            self._verify_thread = None
        self._ad_stop.set()
        self._gossip_stop.set()
        self._orch_stop.set()
        if self._ad_thread:
            self._ad_thread.join(timeout=2.0)
            self._ad_thread = None
        if self._gossip_thread:
            self._gossip_thread.join(timeout=2.0)
            self._gossip_thread = None
        if self._orch_thread:
            self._orch_thread.join(timeout=2.0)
            self._orch_thread = None
        self.gateway.runtime.stop()
        self.api.stop()
        self.swarm.shutdown()
        self.discovery.stop()
        self.dht.stop()
        self.layer_node.stop()
        self.store.close()
