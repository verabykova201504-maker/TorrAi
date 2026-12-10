from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any

from .multimodal import ChatAttachment
from .pieces import piece_indices


class ModelStatus(str, Enum):
    NEW = "новый"
    CHECKING = "проверка"
    DOWNLOADING = "скачиваю"
    QUEUED = "в очереди"
    PAUSED = "пауза"
    SEEDING = "сидирую"
    READY = "готов"
    RUNNING = "инференс"
    UNVERIFIED = "без подписи"
    PARTIAL = "недокачанная"
    HEALING = "лечение"
    ERROR = "ошибка"


class PieceStatus(str, Enum):
    MISSING = "missing"
    DOWNLOADING = "downloading"
    VERIFIED = "verified"
    REMOTE = "remote"


@dataclass
class FileInfo:
    path: str
    size: int
    priority: int = 5  # 0 = don't download, 1..7
    piece_start: int = 0
    piece_end: int = 0
    sha256: str = ""  # R1: хеш готового файла из подписанного манифеста


@dataclass
class LayerInfo:
    index: int
    name: str
    size: int
    piece_start: int
    piece_end: int
    holders: list[str] = field(default_factory=list)
    sha256: str = ""  # R1: хеш диапазона слоя для проверки удалённой передачи
    # TEST-01: байтовое смещение слоя в файле модели. 0 = легаси-семантика
    # (начало от piece_start*piece_size) и не попадает в подпись манифеста.
    offset: int = 0

    @property
    def critical(self) -> bool:
        return self.index == 0 or self.name.startswith("tok_embeddings") or "output" in self.name or "lm_head" in self.name


@dataclass
class ComponentInfo:
    """Компонент бандла: модель, код агента, конфиг и т.п."""

    name: str
    kind: str
    path: str
    size: int = 0
    file_count: int = 0
    sha256: str = ""
    version: str = ""
    # Провенанс: откуда взят компонент и SHA-256 исходного архива.
    # Для локальных компонентов поля пустые и не мешают старым манифестам.
    source_url: str = ""
    archive_sha256: str = ""


@dataclass
class Manifest:
    release_id: str
    name: str
    family: str = "llama"
    version: str = "1"
    license: str = "Apache-2.0"
    quantization: str = "Q4_K_M"
    runtime_min_version: str = "b4000"
    total_size: int = 0
    piece_size: int = 16 * 1024 * 1024
    files: list[FileInfo] = field(default_factory=list)
    layers: list[LayerInfo] = field(default_factory=list)
    infohash: str = ""
    magnet: str = ""
    # R1: хеши кусков из .torrent (SHA-1) или из собственного пакера (SHA-256).
    # Пустые значения не попадают в подпись, чтобы старые манифесты оставались
    # подлинными после обновления формата.
    piece_hashes: list[str] = field(default_factory=list)
    piece_hash_alg: str = "sha256"
    webseeds: list[str] = field(default_factory=list)
    # kind="bundle" — модель вместе с кодом агента. Для обычных моделей поле
    # не сериализуется, поэтому старые подписи остаются действительными.
    kind: str = "model"
    components: list[ComponentInfo] = field(default_factory=list)
    publisher: str = "community"
    signer: str = ""
    signature: str = ""
    created_at: float = field(default_factory=time.time)
    description: str = ""

    def to_dict(self, *, with_signature: bool = True) -> dict[str, Any]:
        data = asdict(self)
        # TEST-01: offset=0 не сериализуем — старые подписи остаются верны.
        for layer_data in data.get("layers") or []:
            if not layer_data.get("offset"):
                layer_data.pop("offset", None)
        if not with_signature:
            data["signature"] = ""
        if not data.get("piece_hashes"):
            data.pop("piece_hashes", None)
            data.pop("piece_hash_alg", None)
        if data.get("kind", "model") == "model":
            data.pop("kind", None)
        if not data.get("components"):
            data.pop("components", None)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Manifest":
        data = dict(data)
        files = [FileInfo(**f) for f in data.pop("files", [])]
        layers = [LayerInfo(**l) for l in data.pop("layers", [])]
        components = [ComponentInfo(**c) for c in data.pop("components", [])]
        return cls(files=files, layers=layers, components=components, **data)


@dataclass
class TorrentEntry:
    manifest: Manifest
    path: str = ""
    status: ModelStatus = ModelStatus.NEW
    progress: float = 0.0
    downloaded: int = 0
    uploaded: int = 0
    dl_speed: float = 0.0
    ul_speed: float = 0.0
    seeds: int = 0
    peers: int = 0
    eta: float = -1.0
    priority: int = 5
    pieces: list[PieceStatus] = field(default_factory=list)
    peer_list: list["PeerInfo"] = field(default_factory=list)
    verification: VerificationVerdict | None = None
    runtime_loaded: bool = False
    last_error: str = ""
    added_at: float = field(default_factory=time.time)

    @property
    def id(self) -> str:
        return self.manifest.release_id

    @property
    def ratio(self) -> float:
        return self.uploaded / max(self.downloaded, 1)

    @property
    def layers_ready(self) -> int:
        if not self.manifest.layers:
            return int(self.progress >= 1.0)
        result = 0
        for layer in self.manifest.layers:
            indices = piece_indices(layer.piece_start, layer.piece_end, len(self.pieces))
            if indices and all(self.pieces[i] == PieceStatus.VERIFIED for i in indices):
                result += 1
        return result

    @property
    def health(self) -> str:
        if self.seeds >= 5:
            return "отлично"
        if self.seeds >= 2:
            return "нормально"
        return "низкое"


@dataclass
class PeerInfo:
    address: str
    client: str = "TorrAi"
    layers: list[int] = field(default_factory=list)
    dl_speed: float = 0.0
    ul_speed: float = 0.0
    latency_ms: float = 0.0
    reputation: int = 0
    # Логический оркестратор различает «слой лежит на диске» и «слой уже
    # загружен в RAM/VRAM»: холодный диск нельзя выдавать за быстрый маршрут.
    layers_memory: list[int] = field(default_factory=list)
    queue_depth: float = 0.0
    load: float = 0.0
    bandwidth_mbps: float = 0.0
    alive: bool = True
    node_id: str = ""
    source: str = "lan"
    last_seen: float = field(default_factory=time.time)
    failures: int = 0
    # Причина последнего выбора пира/сида (для телеметрии UI и API).
    last_reason: str = ""
    # Доля готовой модели на пире по каждому релизу: сколько слоёв из
    # объявленного общего числа лежит на диске и уже загружено в RAM/VRAM.
    release_totals: dict[str, int] = field(default_factory=dict)
    release_shares: dict[str, float] = field(default_factory=dict)
    release_memory_shares: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def memory_layers(self) -> set[int]:
        return set(self.layers_memory)

    def has_layer(self, index: int, *, memory_only: bool = False) -> bool:
        if memory_only:
            return index in self.layers_memory
        return index in self.layers or index in self.layers_memory

    def layer_cost_ms(
        self, index: int, settings: "Settings", release_id: str = ""
    ) -> float:
        """Стоимость одного прыжка до клона: пинг + очередь + загрузка + диск.

        Репутация мягко снижает эффективную задержку (R8/R12), но не обнуляет
        пинг: вредный, но быстрый узел не должен выглядеть бесплатным.
        Для конкретного релиза учитывается доля готовой модели на пире: узел,
        у которого лежит лишь половина слоёв, хуже узла с полной копией.
        Полоса (Мбит/с) даёт небольшой бонус: быстрый клон отдаёт слой раньше.
        """
        ping = max(0.05, float(self.latency_ms or 0.05))
        reputation = max(-10, min(10, int(self.reputation or 0)))
        ping *= 1.0 - reputation * 0.04
        queue = max(0.0, float(self.queue_depth or 0.0)) * float(
            getattr(settings, "queue_wait_ms", 3.0) or 0.0
        )
        load = max(0.0, min(1.0, float(self.load or 0.0))) * float(
            getattr(settings, "load_penalty_ms", 8.0) or 0.0
        )
        cold = 0.0 if self.has_layer(index, memory_only=True) else float(
            getattr(settings, "cold_layer_penalty_ms", 4.0) or 0.0
        )
        incomplete = 0.0
        if release_id:
            share = float(self.release_shares.get(release_id, 0.0) or 0.0)
            if 0.0 < share < 1.0:
                incomplete = (1.0 - share) * float(
                    getattr(settings, "incomplete_model_penalty_ms", 6.0) or 0.0
                )
        bandwidth = max(0.0, float(self.bandwidth_mbps or 0.0))
        bonus = 0.0
        if bandwidth > 0:
            reference = max(
                0.1, float(getattr(settings, "reference_bandwidth_mbps", 100.0) or 100.0)
            )
            bonus = min(
                float(getattr(settings, "bandwidth_bonus_ms", 3.0) or 0.0),
                bandwidth / reference * float(getattr(settings, "bandwidth_bonus_ms", 3.0) or 0.0),
            )
        return max(0.05, ping + queue + load + cold + incomplete - bonus)


@dataclass
class VerificationVerdict:
    label: str  # Verified / Unverified / Invalid
    signer: str = ""
    integrity: bool = False
    origin: bool = False
    provenance: str = ""
    reasons: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.integrity and self.origin

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RouteHop:
    node: str
    layers: str
    latency_ms: float = 0.0
    remote: bool = False
    # Телеметрия выбора: почему узел попал в маршрут и что он держит.
    reason: str = ""
    cost_ms: float = 0.0
    queue_depth: float = 0.0
    load: float = 0.0
    memory_ready: bool = False
    node_id: str = ""


@dataclass
class GenerationStats:
    ttft_ms: int = 0
    prefill_ms: int = 0
    tokens: int = 0
    tokens_per_sec: float = 0.0
    route: list[RouteHop] = field(default_factory=list)
    demo: bool = False  # INFER-04: токены сгенерированы демо-заглушкой, не моделью

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ChatMessage:
    role: str
    content: str
    created_at: float = field(default_factory=time.time)
    stats: GenerationStats | None = None
    incomplete: bool = False
    attachments: list[ChatAttachment] = field(default_factory=list)
    media: list[ChatAttachment] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "content": self.content,
            "created_at": self.created_at,
            "stats": self.stats.to_dict() if self.stats else None,
            "incomplete": self.incomplete,
            "attachments": [item.to_dict() for item in self.attachments],
            "media": [item.to_dict() for item in self.media],
        }


@dataclass
class ChatParams:
    temperature: float = 0.7
    top_p: float = 0.9
    max_tokens: int = 512
    context: int = 8192
    system_prompt: str = "Ты полезный локальный ИИ-помощник TorrAi."
    seed: int = -1
    top_k: int = 0  # DIST-03: 0 = выключен
    repetition_penalty: float = 1.0  # DIST-03: 1.0 = выключен
    stop: tuple[str, ...] = ()  # DIST-03: stop-строки генерации
    local_only: bool = False
    context_policy: str = "скользящее окно"
    priority: int = 5  # 0 = низший, 9 = высший приоритет в очереди генерации

    # Авто-режимы: когда True, приложение использует рекомендуемое значение.
    auto_temperature: bool = True
    auto_top_p: bool = True
    auto_max_tokens: bool = True
    auto_context: bool = True
    auto_seed: bool = True


@dataclass
class ChatSession:
    id: str
    title: str
    release_id: str = ""
    messages: list[ChatMessage] = field(default_factory=list)
    params: ChatParams = field(default_factory=ChatParams)
    created_at: float = field(default_factory=time.time)


@dataclass
class Settings:
    data_dir: str = ""
    model_cache: str = "models"
    torrent_dir: str = "torrents"
    seed_dir: str = "seeds"
    state_db: str = "state/torrai.sqlite3"
    quota_gb: float = 200.0
    # Раздельные квоты/папки для HDD и SSD. 0 = использовать quota_gb.
    # tier выбирает, какой каталог реально используется: auto (data_dir),
    # hdd или ssd. Смена каталога применяется после перезапуска.
    quota_hdd_gb: float = 0.0
    quota_ssd_gb: float = 0.0
    per_model_quota_gb: float = 0.0  # 0 = без отдельного лимита на релиз
    storage_tier: str = "auto"  # auto | hdd | ssd
    data_dir_hdd: str = ""
    data_dir_ssd: str = ""
    max_active_downloads: int = 2  # 0 = без ограничения
    download_queue_enabled: bool = True
    download_limit_kbps: int = 0
    upload_limit_kbps: int = 0
    max_peers: int = 100
    listen_port: int = 6881
    enable_dht: bool = True
    enable_upnp: bool = True
    webseeds_enabled: bool = True
    webseed_urls: list[str] = field(default_factory=list)  # HTTP(S)-источники для холодного старта
    # R1: сетевая догрузка слоя без SHA-256 в подписанном манифесте запрещена.
    require_layer_sha256: bool = True
    webseed_timeout_ms: int = 5000
    use_real_libtorrent: bool = True
    refresh_hz: int = 5
    api_enabled: bool = True
    api_port: int = 8080
    api_host: str = "127.0.0.1"
    llama_port: int = 8081
    inference_mode: str = "demo"  # demo | distributed | openai | llama-server
    inference_base_url: str = "http://127.0.0.1:11434/v1"
    inference_model: str = "llama3"
    # Отдельный таймаут HTTP-запроса к OpenAI-совместимому рантайму.
    # Не должен зависеть от таймаута удалённых слоёв: загрузка «уснувшей»
    # модели в Ollama/llama-server часто занимает больше 30 секунд.
    runtime_request_timeout_ms: int = 300_000
    # Простой режим: основные параметры считаются автоматически, остальное скрыто.
    simple_mode: bool = True
    # Гибридная сеть: LAN + Интернет (DHT, пиры, web-seeds) включаются вместе,
    # переключение источников и перестроение маршрута выполняются автоматически.
    hybrid_network: bool = True
    onboarding_accepted: bool = False  # согласие на нагрузку ПК и хранение данных
    ui_language: str = "ru"  # UI-01: ru | en, переключается без перезапуска
    ui_theme: str = "dark"  # UI-10: dark | light | system
    ui_font_scale: float = 1.0  # UI-09: масштаб шрифта интерфейса (0.8–1.6)
    blocked_releases: list[str] = field(default_factory=list)  # TRUST-03: takedown-список release_id/infohash
    speed_profile: str = "auto"  # auto | moderate | slow
    resource_profile: str = "auto"  # auto | low | high
    remote_nodes_allowed: bool = True  # инверсия ChatParams.local_only по умолчанию
    # auto | text | vision | audio | multimodal | imagegen | audiogen | all
    capability_mode: str = "auto"
    generation_model: str = ""  # пусто = использовать inference_model
    chat_media_dir: str = "chat_media"
    max_attachment_mb: int = 32
    llama_server_path: str = ""
    llama_server_args: str = "-c 8192 -ngl 99"
    llama_port: int = 8081
    llama_health_timeout_s: float = 30.0  # INFER-01: ожидание GET /health после запуска
    llama_auto_restart: bool = False  # INFER-02: один повторный запуск при crash/timeout
    # Точная настройка GPU. -1 = авто (по профилю/VRAM).
    gpu_device: int = -1
    gpu_layers: int = -1
    vram_budget_gb: float = 0.0  # 0 = использовать весь объём выбранной GPU
    tensor_split: str = ""  # например "0.5,0.5" для нескольких GPU
    demo_tokens_per_sec: float = 28.0
    unload_idle_minutes: int = 15
    remote_layer_timeout_ms: int = 3000
    max_remote_hops: int = 3
    # Логический оркестратор: пинг-маршрутизация и репликация клонов слоёв.
    max_hop_latency_ms: float = 400.0  # максимум пинга на один прыжок; 0 = без лимита
    route_ping_budget_ms: float = 0.0  # 0 = без общего бюджета задержки маршрута
    route_transition_ms: float = 6.0  # цена смены узла в цепочке слоёв
    queue_wait_ms: float = 3.0  # штраф за одну задачу в очереди клона
    load_penalty_ms: float = 8.0  # штраф за полную загрузку клона
    cold_layer_penalty_ms: float = 4.0  # слой на диске, но не в RAM/VRAM
    incomplete_model_penalty_ms: float = 6.0  # штраф за неполную копию модели у пира
    bandwidth_bonus_ms: float = 3.0  # бонус за быструю полосу клона
    reference_bandwidth_mbps: float = 100.0  # полоса, дающая полный бонус
    seed_usage_penalty_ms: float = 2.0  # распределение нагрузки между клонами
    hot_layer_demand_threshold: float = 2.0  # с какого спроса слой считается горячим
    hot_layer_load_threshold: float = 0.75  # с какой нагрузки клонов слой перегружен
    prefer_local_ping_ms: float = 80.0  # выше этого пинга локальные слои выгоднее
    layer_replication_target: int = 2  # минимальное число живых клонов слоя
    layer_replication_max_target: int = 8
    auto_replicate_layers: bool = True
    replication_interval_s: float = 20.0
    replication_retry_s: float = 90.0
    replication_max_layers: int = 4
    orchestrator_interval_s: float = 8.0
    ping_probe_timeout_ms: int = 1500
    # Очередь генерации: сколько запросов/сессий выполняется одновременно.
    max_concurrent_generations: int = 2  # 0 = без ограничения
    max_concurrent_per_session: int = 1
    max_remote_layer_concurrency: int = 4  # одновременных RPC на узел слоёв
    generation_queue_enabled: bool = True
    enable_credits: bool = True  # локальный учёт кредитов за сидинг слоёв
    initial_credits: float = 200.0
    credit_per_mb: float = 1.0
    credit_per_forward: float = 0.05
    # R31: требовать подписанное разрешение на списание кредитов от клиента.
    credit_vouchers_enabled: bool = False
    # R32: публиковать последний номер ваучера в DHT и требовать его у провайдера.
    credit_checkpoints_enabled: bool = False
    # R33: провайдер выдаёт подписанную квитанцию за принятый кредитный ваучер.
    credit_spend_receipts_enabled: bool = False
    reputation_gossip_enabled: bool = True  # обмен подписанными оценками узлов
    # R12: по умолчанию чужие att-атестации не учитываются, пока наблюдатель не закреплён.
    attestation_trust_mode: str = "pinned"  # pinned | secret | off
    trusted_observers: list[str] = field(default_factory=list)  # node_id/host:port, которым доверяем
    blocked_observers: list[str] = field(default_factory=list)  # репутационный бан-лист наблюдателей
    pinned_observer_keys: list[str] = field(default_factory=list)  # "observer=HEX" или просто HEX
    attestation_max_observers: int = 8  # сколько разных наблюдателей влияют на оценку
    attestation_quorum: int = 0  # 0 = сумма с ограничением; N = нужно N голосов большинства
    # R20: защита от Sybil — голос учитывается только после challenge-response.
    sybil_guard_enabled: bool = True
    observer_challenge_ttl_minutes: int = 60
    # R24: стоимость создания identity — proof-of-work за подтверждение наблюдателя.
    sybil_pow_bits: int = 0  # 0 = выкл; максимум 16 бит
    # R25: объявления узлов подписываются независимым ключом и проверяются по пинкам.
    require_signed_node_ads: bool = False
    # R26: node_id выводится из pubkey, подпись сама подтверждает личность узла.
    require_self_certified_node_ids: bool = False
    # R28: указатели каталога распределены по слотам, чтобы не терять узлы без CAS.
    directory_slots_enabled: bool = False
    attestation_min_service_mb: float = 0.0  # минимум проверенно скачанных от наблюдателя данных
    # R21: привязка голоса к релизу и хешу слоя из подписанного манифеста.
    attestation_require_release: bool = False
    attestation_allowed_releases: list[str] = field(default_factory=list)
    # R22: голос должен исходить от узла, найденного в DHT/LAN-каталоге релиза.
    attestation_require_dht_source: bool = False
    # R23: голос учитывается только при подтверждённой раздаче этого релиза/слоя.
    attestation_min_release_service_mb: float = 0.0
    # R29: доказательство раздачи переносится в подписанной квитанции, а не только
    # в локальной SQLite-таблице проверяющего узла.
    attestation_require_service_receipt: bool = False
    # Независимый локальный Ed25519-ключ наблюдателя (не выводится из mesh_secret).
    observer_key_source: str = "independent"  # independent | derived (legacy)
    local_observer_pubkey: str = ""  # публикуется в /v1/node/info и в UI
    discovery_enabled: bool = True
    discovery_port: int = 6882
    discovery_multicast: str = "239.255.42.42"
    mesh_secret: str = "torr-ai-lan"
    layer_node_enabled: bool = True
    layer_node_port: int = 6883
    layer_node_tls: bool = True  # TLS поверх HMAC-подписей; сертификат выводится из mesh_secret
    layer_node_dht: bool = True  # публикация узлов в публичном DHT (BEP44)
    layer_node_dht_port: int = 6884
    layer_node_host: str = ""  # внешний IP/hostname для DHT; пусто = локальный IP
    dht_bootstrap_nodes: str = (
        "router.bittorrent.com:6881,dht.transmissionbt.com:6881,router.utorrent.com:6881"
    )
    log_prompts: bool = False
    pinned_public_keys: list[str] = field(default_factory=list)
    trusted_peers: list[str] = field(default_factory=list)
    banned_peers: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.data_dir:
            import os

            self.data_dir = os.path.join(os.path.expanduser("~"), ".torrai")
