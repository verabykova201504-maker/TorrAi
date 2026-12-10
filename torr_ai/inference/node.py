"""Authenticated layer node: verified layer transfer and signed compute RPC (R1/R9/R12).

The transform below is a deterministic stand-in used only when no supported GGUF
kernel is registered. It keeps the RPC path (signing, routing, hashing, KV state,
error handling) testable end-to-end without real weights.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
from collections import OrderedDict
import hmac
import json
import logging
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import numpy as np
except ImportError:  # pragma: no cover - numpy есть в requirements
    np = None  # type: ignore[assignment]

from ..core.models import LayerInfo, Manifest, Settings
from ..trust.credits import (
    MAX_VOUCHER_CAP,
    make_credit_spend_receipt,
    make_credit_voucher,
    verify_credit_spend_receipt,
    verify_credit_voucher,
)
from ..trust.observer_key import node_id_for_pubkey
from .gguf import GGUFLayerKernel
from .tls import client_context, derive_certificate, server_context, tls_available

_LOG = logging.getLogger(__name__)

SYNTHETIC_MAGIC = b"TORRAI-LAYER-v1\n"
MAX_SYNTHETIC_BYTES = 64 * 1024
MAX_REAL_BYTES = 64 * 1024 * 1024
# DIST-11: лимит активации RPC равен лимиту локального ядра (PERF-01 поднял
# его до 16384). Раньше 256 резал все реальные модели (hidden 576+)
# с ошибкой «активация должна содержать 1..256 чисел» на первом же RPC-слое.
MAX_ACTIVATION_DIM = 16384
# Тело forward: сессионный KV (DIST-05) держит запрос малым; запас нужен
# stateless-режиму и широким активациям. Гигантский stateless-KV всё равно
# не влезет — для него предназначен сессионный режим.
MAX_FORWARD_BODY = 16 * 1024 * 1024
MAX_KV_TOKENS = 128
MAX_KV_SESSIONS = 128  # DIST-05: LRU-хранилище сессионного KV на владельце слоя
FRESHNESS_SECONDS = 30
FORWARD_PATH = "/v1/forward"
PING_PATH = "/v1/ping"
REPUTATION_PATH = "/v1/reputation"
REPUTATION_GOSSIP_PATH = "/v1/reputation/gossip"
OBSERVER_CHALLENGE_PATH = "/v1/observer/challenge"
MAX_REPUTATION_ITEMS = 64
POW_MAX_BITS = 16
POW_MAX_ATTEMPTS = 2_000_000


class NodeUnavailable(Exception):
    pass


def hmac_hex(secret: str, payload: str | bytes) -> str:
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    return hmac.new(secret.encode("utf-8"), data, hashlib.sha256).hexdigest()


def _pow_ok(pubkey: str, challenge: str, nonce: str, bits: int) -> bool:
    digest = hashlib.sha256(f"{pubkey}:{challenge}:{nonce}".encode("utf-8")).digest()
    return int.from_bytes(digest, "big") >> (256 - bits) == 0


def solve_observer_pow(pubkey: str, challenge: str, bits: int) -> str:
    """R24: подобрать nonce с требуемым числом ведущих нулевых бит SHA-256."""
    try:
        bits = max(0, min(POW_MAX_BITS, int(bits)))
    except (TypeError, ValueError, OverflowError):
        bits = 0
    if not bits:
        return ""
    for value in range(POW_MAX_ATTEMPTS):
        nonce = str(value)
        if _pow_ok(pubkey, challenge, nonce, bits):
            return nonce
    return ""


def verify_observer_pow(pubkey: str, challenge: str, nonce: str, bits: int) -> bool:
    """R24: убедиться, что nonce действительно стоит наблюдателю вычислений."""
    try:
        bits = int(bits)
    except (TypeError, ValueError, OverflowError):
        return False
    if bits < 0 or bits > POW_MAX_BITS:
        return False
    if bits == 0:
        return True
    return _pow_ok(pubkey, challenge, str(nonce or ""), bits)


def canonical_json(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _target_key(value: str) -> str:
    """Нормализация адреса узла, совместимая с ``trust.reputation.node_key``."""
    return str(value).split("://", 1)[-1].rstrip("/").strip()


def synthetic_layer_bytes(release_id: str, layer: LayerInfo) -> bytes:
    """Deterministic stand-in for tensor bytes when no real weights are present."""
    size = min(max(layer.size // 1024, 1024), MAX_SYNTHETIC_BYTES)
    digest = hashlib.sha256(f"{release_id}:{layer.index}:{layer.name}".encode("utf-8")).digest()
    body = bytearray(SYNTHETIC_MAGIC)
    while len(body) < size:
        body.extend(digest)
    return bytes(body[:size])


def layer_sha256(release_id: str, layer: LayerInfo) -> str:
    return hashlib.sha256(synthetic_layer_bytes(release_id, layer)).hexdigest()


def layer_transform(release_id: str, index: int, activation: list[float]) -> list[float]:
    """Deterministic fallback transform when a release has no supported GGUF."""
    seed = hashlib.sha256(f"torr-ai-rpc-v1:{release_id}:{index}".encode("utf-8")).digest()
    result: list[float] = []
    for position, value in enumerate(activation[:MAX_ACTIVATION_DIM]):
        if not math.isfinite(value):
            raise ValueError("некорректное значение активации")
        weight = seed[position % len(seed)] / 255.0
        bias = seed[(position * 7 + 3) % len(seed)] / 255.0 - 0.5
        result.append(round(math.tanh(value * (0.8 + 0.4 * weight) + 0.15 * bias), 6))
    return result


KVState = list[list[float]] | dict[str, list[list[float]]]


def _kv_rows(value, dim: int, window: int) -> list[list[float]]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > window:
        raise ValueError(f"KV должен содержать не более {window} токенов")
    # PERF-05: однородная матрица — один asarray вместо Python-циклов по
    # элементам; рваные/нечисловые строки уходят в прежний поэлементный путь.
    if np is not None and value:
        try:
            array = np.asarray(value, dtype=np.float64)
        except (TypeError, ValueError):
            array = None
        if array is not None and array.ndim == 2:
            if array.shape[1] > dim:
                raise ValueError("KV-вектор больше активации")
            if not np.isfinite(array).all():
                raise ValueError("активация содержит нечисловые значения")
            return array.tolist()[-window:]
    rows = [_clean_activation(row) for row in value]
    if any(len(row) > dim for row in rows):
        raise ValueError("KV-вектор больше активации")
    return rows[-window:]


def _clean_kv(value, dim: int, window: int) -> KVState:
    """Normalize legacy list KV or the new split ``{'k': ..., 'v': ...}`` form."""
    if value is None:
        return []
    if isinstance(value, dict):
        if set(value) != {"k", "v"}:
            raise ValueError("KV-состояние должно содержать ключи k и v")
        keys = _kv_rows(value["k"], dim, window)
        values = _kv_rows(value["v"], dim, window)
        if len(keys) != len(values):
            raise ValueError("KV: число K и V-векторов не совпадает")
        return {"k": keys, "v": values}
    if isinstance(value, list):
        return _kv_rows(value, dim, window)
    raise ValueError("некорректное KV-состояние")


def _kv_length(state: KVState) -> int:
    if isinstance(state, dict):
        return len(state.get("k", []))
    return len(state)


def _kv_for_stub(state: KVState, dim: int) -> list[list[float]]:
    """Legacy stub expects one vector per token; pad split K/V to activation size."""
    rows = state["k"] if isinstance(state, dict) else state
    result: list[list[float]] = []
    for row in rows:
        padded = list(row[:dim]) + [0.0] * max(0, dim - len(row))
        result.append(padded)
    return result


_KERNELS: dict[str, GGUFLayerKernel] = {}


def register_layer_kernel(release_id: str, kernel: GGUFLayerKernel) -> None:
    """Bind a real GGUF kernel to a release; missing layers still use the stub."""
    old = _KERNELS.get(release_id)
    if old is not None and old is not kernel:
        try:
            old.close()
        except Exception:
            pass
    _KERNELS[release_id] = kernel


def clear_layer_kernels() -> None:
    _KERNELS.clear()


def unregister_layer_kernel(release_id: str) -> bool:
    """MODEL-10: снять ядро релиза (например при удалении файлов) и закрыть его."""
    kernel = _KERNELS.pop(release_id, None)
    if kernel is None:
        return False
    try:
        kernel.close()
    except Exception:
        pass
    return True


def ensure_layer_kernel(release_id: str, path: str, layers: list[LayerInfo] | None = None) -> GGUFLayerKernel | None:
    """Load a real kernel if the local file is a supported GGUF; never throws."""
    if not path:
        return None
    current = _KERNELS.get(release_id)
    if current is not None and str(current.file.path) == path:
        return current
    try:
        kernel = GGUFLayerKernel(path, layers)
        if not any(kernel.supports(i) for i in range(len(layers or []))):
            # INFER-07: аккуратный fallback с предупреждением, а не молча.
            _LOG.warning(
                "GGUF kernel for %s: no supported quantized layers in %s; "
                "falling back to stub transform",
                release_id,
                path,
            )
            kernel.close()
            return None
        try:
            # DIST-02: присутствующие embedding/output обязаны быть согласованными.
            kernel.file.embedding_info()
        except ValueError as exc:
            _LOG.warning(
                "GGUF kernel for %s rejected (%s); falling back to stub transform",
                release_id,
                exc,
            )
            kernel.close()
            return None
        register_layer_kernel(release_id, kernel)
        return kernel
    except Exception as exc:
        _LOG.warning(
            "GGUF kernel for %s unavailable (%s: %s); falling back to stub transform",
            release_id,
            type(exc).__name__,
            exc,
        )
        return None


def layer_transform_with_kv(
    release_id: str,
    index: int,
    activation: list[float],
    kv: KVState | None = None,
    window: int = MAX_KV_TOKENS,
) -> tuple[list[float], KVState]:
    """Layer transform with a rolling KV state owned by the layer's holder."""
    window = max(1, min(window, MAX_KV_TOKENS))
    kernel = _KERNELS.get(release_id)
    if kernel is not None and kernel.supports(index):
        return kernel.forward(index, activation, _clean_kv(kv, len(activation), window), window)
    result = layer_transform(release_id, index, activation)
    rows = _kv_for_stub(_clean_kv(kv, len(result), window), len(result))
    if rows:
        previous = rows[-1]
        result = [round(0.75 * current + 0.25 * past, 6) for current, past in zip(result, previous)]
    updated = (rows + [result])[-window:]
    return result, updated


def _sign_params(secret: str, method: str, path: str, params: dict[str, str]) -> str:
    canonical = "|".join([method, path] + [f"{k}={params[k]}" for k in sorted(params)])
    return hmac_hex(secret, canonical)


def _base_url(address: str, secure: bool = True) -> str:
    """Адрес узла может быть ``host:port`` или уже содержать схему."""
    text = str(address).strip()
    if "://" in text:
        return text.rstrip("/")
    return f"{'https' if secure else 'http'}://{text}"


def _signed_get(
    base_url: str,
    secret: str,
    path: str,
    params: dict[str, str] | None = None,
    timeout: float = 3.0,
    context=None,
):
    params = dict(params or {})
    params["ts"] = str(int(time.time()))
    params["nonce"] = uuid.uuid4().hex
    params["sig"] = _sign_params(secret, "GET", path, {k: v for k, v in params.items() if k != "sig"})
    url = f"{base_url.rstrip('/')}{path}?{urllib.parse.urlencode(params)}"
    return urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=timeout, context=context)


def _signed_post(base_url: str, secret: str, path: str, payload: dict) -> urllib.request.Request:
    body = canonical_json(payload)
    signature = hmac_hex(secret, body)
    return urllib.request.Request(
        f"{base_url.rstrip('/')}{path}",
        data=body,
        headers={"Content-Type": "application/json", "X-TorrAi-Sig": signature},
        method="POST",
    )


def _clean_activation(value) -> list[float]:
    if not isinstance(value, list) or not value or len(value) > MAX_ACTIVATION_DIM:
        raise ValueError(f"активация должна содержать 1..{MAX_ACTIVATION_DIM} чисел")
    if np is not None:
        try:
            array = np.asarray(value, dtype=np.float64)
        except (TypeError, ValueError) as exc:
            raise ValueError("активация содержит нечисловые значения") from exc
        if array.shape != (len(value),) or not np.isfinite(array).all():
            raise ValueError("активация содержит нечисловые значения")
        return array.tolist()
    result = [float(item) for item in value]
    if any(not math.isfinite(item) for item in result):
        raise ValueError("активация содержит нечисловые значения")
    return result


@dataclass
class LayerSource:
    """Локальный источник слоёв для узла.

    ``available_layers`` ограничивает отдачу только проверенными слоями (R1):
    узел не должен объявлять и отдавать недокачанный слой. ``memory_layers``
    отделяет холодный диск от слоёв, уже загруженных в RAM/VRAM, чтобы
    оркестратор не считал диск быстрым маршрутом.
    """

    manifest: Manifest
    path: str = ""
    available_layers: set[int] | None = None
    memory_layers: set[int] | None = None
    available: bool = True

    def all_layers(self) -> list[LayerInfo]:
        return list(self.manifest.layers)

    def layers(self) -> list[LayerInfo]:
        """Отдаваемые слои: только проверенные и разрешённые к публикации."""
        if not self.available:
            return []
        if self.available_layers is None:
            return list(self.manifest.layers)
        return [
            layer
            for layer in self.manifest.layers
            if layer.index in self.available_layers
        ]

    def layer(self, index: int) -> LayerInfo | None:
        for layer in self.layers():
            if layer.index == index:
                return layer
        return None

    def layers_memory(self) -> list[int]:
        """Слои, готовые без чтения с диска (RAM/VRAM или синтетический источник)."""
        indices = {layer.index for layer in self.layers()}
        if not indices:
            return []
        if self.memory_layers is not None:
            return sorted(indices & {int(value) for value in self.memory_layers})
        # Синтетический источник вычисляется в памяти; реальный файл холодный,
        # пока сервис явно не сообщит, что слой прогрет.
        return sorted(indices) if not self.path else []

    def read(self, layer: LayerInfo) -> bytes:
        if self.layer(layer.index) is None:
            raise ValueError(f"слой {layer.index} недоступен на этом узле")
        if self.path:
            # TEST-01: отдаём ровно layer.size байт с layer.offset — ту
            # область, которую хэширует hash_layer_bytes и сверяет клиент
            # fetch_layer. Раньше отдавался весь диапазон кусков от
            # piece_start*piece_size, и sha256 не совпадал с манифестом.
            offset = getattr(layer, "offset", 0) or layer.piece_start * self.manifest.piece_size
            with open(self.path, "rb") as fh:
                fh.seek(offset)
                return fh.read(min(max(0, int(layer.size)), MAX_REAL_BYTES))
        return synthetic_layer_bytes(self.manifest.release_id, layer)


class LayerNodeServer:
    def __init__(
        self,
        settings: Settings,
        node_id: str,
        sources: dict[str, LayerSource] | None = None,
        ledger=None,
        observer_key=None,
        credit_checkpoint_lookup=None,
    ) -> None:
        self.settings = settings
        self.node_id = node_id
        self.sources: dict[str, LayerSource] = sources or {}
        self.ledger = ledger
        self.observer_key = observer_key
        self.credit_checkpoint_lookup = credit_checkpoint_lookup
        self.observer_pubkey = (
            observer_key.public_hex if observer_key is not None else ""
        )
        self._seen_nonces: dict[str, float] = {}
        self._kv_store: OrderedDict[tuple[str, int, str], KVState] = OrderedDict()
        self._lock = threading.Lock()
        # Лимит одновременных тяжёлых RPC на узел (слои и forward).
        self._max_concurrency = max(
            1, int(getattr(settings, "max_remote_layer_concurrency", 4) or 1)
        )
        self._request_slots = threading.BoundedSemaphore(self._max_concurrency)
        # Телеметрия для логического оркестратора: очередь, загрузка, отдача.
        self._started_at = time.time()
        self._in_flight = 0
        self._served_requests = 0
        self._served_bytes = 0
        self._served_tokens = 0
        self._failed_requests = 0
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.scheme = "https" if settings.layer_node_tls else "http"
        self.handler = self._make_handler()

    @staticmethod
    def _trim_kv(kv: KVState, window: int) -> KVState:
        """Скользящее окно: последние ``window`` строк (dict-форма — k и v)."""
        if isinstance(kv, dict):
            return {
                "k": list(kv.get("k") or [])[-window:],
                "v": list(kv.get("v") or [])[-window:],
            }
        if isinstance(kv, list):
            return kv[-window:]
        return kv

    def _kv_load(self, key: tuple[str, int, str], dim: int, window: int) -> KVState:
        """DIST-05: KV сессии с владельца слоя (LRU, скользящее окно)."""
        with self._lock:
            kv = self._kv_store.get(key)
            if kv is None:
                return []
            self._kv_store.move_to_end(key)
            return _clean_kv(self._trim_kv(kv, window), dim, window)

    def _kv_put(self, key: tuple[str, int, str], kv: KVState, dim: int, window: int) -> KVState:
        cleaned = _clean_kv(self._trim_kv(kv, window), dim, window)
        with self._lock:
            self._kv_store[key] = cleaned
            self._kv_store.move_to_end(key)
            while len(self._kv_store) > MAX_KV_SESSIONS:
                self._kv_store.popitem(last=False)
        return cleaned

    @contextlib.contextmanager
    def _slot(self):
        timeout = max(
            1.0,
            float(getattr(self.settings, "remote_layer_timeout_ms", 3000) or 3000)
            / 1000.0
            * 2.0,
        )
        acquired = self._request_slots.acquire(timeout=timeout)
        if acquired:
            with self._lock:
                self._in_flight += 1
        try:
            yield acquired
        finally:
            if acquired:
                with self._lock:
                    self._in_flight = max(0, self._in_flight - 1)
                self._request_slots.release()

    def _record_served(
        self, release_id: str, index: int, size: int, *, forward: bool = False
    ) -> None:
        with self._lock:
            self._served_requests += 1
            self._served_bytes += max(0, int(size))
            if forward:
                # Один forward-RPC соответствует одному токену на удалённом слое.
                self._served_tokens += 1
        if self.ledger is None:
            return
        try:
            self.ledger.record_success(
                self.address,
                node_id=self.node_id,
                bytes_count=size,
                served=True,
                settings=self.settings,
                release_id=release_id,
                layer_index=index,
            )
        except Exception:
            pass

    def add_source(self, source: LayerSource) -> None:
        self.sources[source.manifest.release_id] = source
        if source.path:
            ensure_layer_kernel(source.manifest.release_id, source.path, source.layers())

    def telemetry(self) -> dict:
        """Снимок состояния узла для ``/v1/node/info`` и ``/v1/ping``."""
        with self._lock:
            in_flight = self._in_flight
            served = self._served_requests
            served_bytes = self._served_bytes
            served_tokens = self._served_tokens
            failed = self._failed_requests
            uptime = max(0.0, time.time() - self._started_at)
        return {
            "node_id": self.node_id,
            "queue_depth": float(in_flight),
            "in_flight": int(in_flight),
            "max_concurrency": int(self._max_concurrency),
            "load": round(min(1.0, in_flight / max(1, self._max_concurrency)), 3),
            # Мбит/с, а не МиБ/с: UI переводит обратно в байты делением на 8.
            "bandwidth_mbps": round(
                served_bytes * 8.0 / max(1.0, uptime) / 1_000_000.0, 3
            ),
            "served_requests": served,
            "served_tokens": served_tokens,
            "failed_requests": failed,
            "uptime_s": round(uptime, 1),
            "alive": True,
        }

    def layer_details(self) -> dict[str, dict[str, list[int]]]:
        details: dict[str, dict[str, list[int]]] = {}
        for release_id, source in self.sources.items():
            layers = [layer.index for layer in source.layers()]
            details[release_id] = {
                "disk": layers,
                "memory": source.layers_memory(),
            }
        return details

    def release_totals(self) -> dict[str, int]:
        """Общее число слоёв каждого релиза: основа доли готовности у пира."""
        return {
            release_id: len(source.manifest.layers)
            for release_id, source in self.sources.items()
        }

    def _consume_nonce(self, ts: str, nonce: str) -> bool:
        try:
            timestamp = int(ts)
        except (TypeError, ValueError):
            return False
        if abs(time.time() - timestamp) > FRESHNESS_SECONDS or not nonce:
            return False
        with self._lock:
            now = time.time()
            for key, value in list(self._seen_nonces.items()):
                if now - value > FRESHNESS_SECONDS * 2:
                    self._seen_nonces.pop(key, None)
            if nonce in self._seen_nonces:
                return False
            self._seen_nonces[nonce] = now
        return True

    def _forget_nonce(self, nonce: str) -> None:
        with self._lock:
            self._seen_nonces.pop(nonce, None)

    def _vouchers_required(self) -> bool:
        return bool(
            self.settings.enable_credits
            and (
                getattr(self.settings, "credit_vouchers_enabled", False)
                or getattr(self.settings, "credit_checkpoints_enabled", False)
                or getattr(self.settings, "credit_spend_receipts_enabled", False)
            )
        )

    def _voucher_allowed(
        self, value, release_id: str = "", layer_index: int = -1
    ) -> bool:
        """R31: принять подписанное разрешение на списание, rejected — fail closed."""
        if not self._vouchers_required():
            return True
        if self.ledger is None:
            return False
        if (
            getattr(self.settings, "credit_spend_receipts_enabled", False)
            and self.observer_key is None
        ):
            return False
        identities = (self.node_id, self.address)
        voucher = verify_credit_voucher(
            value,
            self.settings.mesh_secret,
            payee_identities=identities,
            now=time.time(),
        )
        if voucher is None:
            return False
        if voucher.release_id and voucher.release_id != release_id:
            return False
        if voucher.layer_index not in (-1, int(layer_index)):
            return False
        if getattr(self.settings, "credit_checkpoints_enabled", False):
            if self.credit_checkpoint_lookup is None:
                return False
            try:
                checkpoint = self.credit_checkpoint_lookup(voucher.pubkey)
            except Exception:
                return False
            if not checkpoint:
                return False
            head = hashlib.sha256(voucher.sig.encode("utf-8")).hexdigest()
            if int(checkpoint.get("seq", -1)) != voucher.seq:
                return False
            if not hmac.compare_digest(
                str(checkpoint.get("last_voucher_sha256", "")), head
            ):
                return False
        return self.ledger.accept_credit_voucher(
            voucher,
            self.settings.mesh_secret,
            payee_identities=identities,
        )

    def _spend_receipt(self, value, release_id: str, layer_index: int) -> str:
        """R33: выдать подписанную квитанцию за уже принятый ваучер."""
        if not getattr(self.settings, "credit_spend_receipts_enabled", False):
            return ""
        if self.observer_key is None or self.ledger is None:
            return ""
        voucher = verify_credit_voucher(
            value,
            self.settings.mesh_secret,
            payee_identities=(self.node_id, self.address),
            now=time.time(),
        )
        if voucher is None:
            return ""
        if voucher.release_id and voucher.release_id != release_id:
            return ""
        if voucher.layer_index not in (-1, int(layer_index)):
            return ""
        receipt = make_credit_spend_receipt(
            self.settings.mesh_secret, voucher, self.observer_key.signing_key
        )
        if not self.ledger.record_credit_spend_receipt(
            receipt,
            self.settings.mesh_secret,
            expected_payer=voucher.payer,
            expected_voucher_sig=voucher.sig,
        ):
            return ""
        return canonical_json(receipt.to_dict()).decode("utf-8")

    def _valid_request(self, path: str, params: dict[str, str]) -> bool:
        if not self._consume_nonce(params.get("ts", ""), params.get("nonce", "")):
            return False
        expected = _sign_params(self.settings.mesh_secret, "GET", path, {k: v for k, v in params.items() if k != "sig"})
        if not hmac.compare_digest(params.get("sig", ""), expected):
            self._forget_nonce(params.get("nonce", ""))
            return False
        return True

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args) -> None:
                pass

            def _send(
                self,
                code: int,
                body: bytes,
                content_type: str = "application/json",
                headers: dict[str, str] | None = None,
            ) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-TorrAi-Sig", hmac_hex(outer.settings.mesh_secret, hashlib.sha256(body).digest()))
                self.send_header("X-TorrAi-Sha256", hashlib.sha256(body).hexdigest())
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                if parsed.path in ("/v1/node/info", PING_PATH):
                    if not outer._valid_request(parsed.path, params):
                        self._send(403, b'{"error":"bad signature"}')
                        return
                    details = outer.layer_details()
                    payload = {
                        **outer.telemetry(),
                        "version": "4",
                        "observer_pubkey": outer.observer_pubkey,
                        # Совместимость: старые клиенты читают плоскую карту релизов.
                        "releases": {
                            rid: list(state["disk"])
                            for rid, state in details.items()
                        },
                        "layers": details,
                        "release_totals": outer.release_totals(),
                        "forward": True,
                    }
                    self._send(200, canonical_json(payload))
                    return
                if parsed.path in (REPUTATION_PATH, REPUTATION_GOSSIP_PATH):
                    if not outer._valid_request(parsed.path, params):
                        self._send(403, b'{"error":"bad signature"}')
                        return
                    target = _target_key(params.get("target", ""))
                    if not target:
                        self._send(400, b'{"error":"target required"}')
                        return
                    items: list[dict] = []
                    if outer.ledger is not None:
                        from ..trust.reputation import AttestationTrust

                        trust = AttestationTrust.from_settings(outer.settings)
                        # R21: привязка к релизу и хешу слоя из нашего манифеста.
                        proof_release = str(params.get("release", "") or "").strip()
                        try:
                            proof_index = int(params.get("layer", "-1"))
                        except ValueError:
                            proof_index = -1
                        if (
                            trust.allowed_releases
                            and proof_release not in trust.allowed_releases
                        ):
                            proof_release, proof_index = "", -1
                        proof_sha = ""
                        source = outer.sources.get(proof_release)
                        proof_layer = source.layer(proof_index) if source else None
                        if proof_layer is not None:
                            proof_sha = str(proof_layer.sha256 or "")
                        if not proof_sha:
                            proof_release, proof_index = "", -1
                        needs_release = trust.require_release or bool(trust.allowed_releases)
                        key_source = str(
                            getattr(outer.settings, "observer_key_source", "independent")
                            or "independent"
                        ).lower()
                        # R29: приложить переносимую квитанцию, если она есть хотя
                        # бы для одного реально скачанного слоя этого узла.
                        receipt_json = outer.ledger.service_receipt_for(
                            outer.node_id, target, proof_release, proof_index
                        )
                        if not receipt_json:
                            receipt_json = outer.ledger.service_receipt_for(
                                outer.node_id, target
                            )
                        if receipt_json:
                            try:
                                receipt_data = json.loads(receipt_json)
                                proof_release = str(receipt_data.get("release_id", ""))
                                proof_index = int(receipt_data.get("layer_index", -1))
                                proof_sha = str(receipt_data.get("layer_sha256", ""))
                            except (TypeError, ValueError):
                                receipt_json = ""
                        own = outer.ledger.attestation_for(
                            target,
                            outer.settings.mesh_secret,
                            outer.node_id,
                            observer_key=(
                                outer.observer_key if key_source != "derived" else None
                            ),
                            release_id=proof_release,
                            layer_index=proof_index,
                            layer_sha256=proof_sha,
                            service_receipt=receipt_json,
                        )
                        if own:
                            items.append(own.to_dict())
                        if parsed.path == REPUTATION_GOSSIP_PATH:
                            filtered = [
                                item.to_dict()
                                for item in outer.ledger.attestations(target)
                                if trust.allows(item.observer, item.node_id)
                                and (
                                    not needs_release
                                    or (proof_release and item.release_id == proof_release)
                                )
                            ]
                            items.extend(filtered[:MAX_REPUTATION_ITEMS])
                    self._send(
                        200,
                        canonical_json(
                            {"node_id": outer.node_id, "target": target, "attestations": items}
                        ),
                    )
                    return
                if parsed.path == OBSERVER_CHALLENGE_PATH:
                    # R20: живое подтверждение контроля над ключом наблюдателя.
                    if not outer._valid_request(parsed.path, params):
                        self._send(403, b'{"error":"bad signature"}')
                        return
                    challenge = str(params.get("challenge", "")).strip()
                    if not challenge or len(challenge) > 200:
                        self._send(400, b'{"error":"challenge required"}')
                        return
                    try:
                        pow_bits = max(
                            0, min(POW_MAX_BITS, int(params.get("bits", 0)))
                        )
                    except (TypeError, ValueError, OverflowError):
                        pow_bits = 0
                    from ..trust.reputation import attestation_signing_key

                    key_source = str(
                        getattr(outer.settings, "observer_key_source", "independent")
                        or "independent"
                    ).lower()
                    if key_source != "derived" and outer.observer_key is not None:
                        key = outer.observer_key.signing_key
                        public_hex = outer.observer_key.public_hex
                        key_source = "independent"
                    else:
                        key = attestation_signing_key(
                            outer.settings.mesh_secret, outer.node_id
                        )
                        public_hex = bytes(key.verify_key).hex()
                        key_source = "derived"
                    signed = {
                        "node_id": outer.node_id,
                        "pubkey": public_hex,
                        "key_source": key_source,
                        "nonce": challenge,
                        "ts": int(time.time()),
                    }
                    if pow_bits:
                        # R24: работа сделана наблюдателем, nonce покрыт подписью.
                        signed["pow_bits"] = pow_bits
                        signed["pow_nonce"] = solve_observer_pow(
                            public_hex, challenge, pow_bits
                        )
                    signed["sig"] = base64.b64encode(
                        key.sign(canonical_json(signed)).signature
                    ).decode("ascii")
                    self._send(200, canonical_json(signed))
                    return
                if parsed.path == "/v1/layer":
                    if not outer._valid_request(parsed.path, params):
                        self._send(403, b'{"error":"bad signature"}')
                        return
                    source = outer.sources.get(params.get("release", ""))
                    try:
                        index = int(params.get("index", "-1"))
                    except ValueError:
                        index = -1
                    layer = source.layer(index) if source else None
                    if layer is None:
                        self._send(404, b'{"error":"layer not found"}')
                        return
                    if not outer._voucher_allowed(
                        params.get("voucher"), params.get("release", ""), index
                    ):
                        self._send(403, b'{"error":"credit voucher required"}')
                        return
                    with outer._slot() as admitted:
                        if not admitted:
                            self._send(503, b'{"error":"node busy"}')
                            return
                        data = source.read(layer)
                        receipt = outer._spend_receipt(
                            params.get("voucher"), params.get("release", ""), index
                        )
                        extra = {"X-TorrAi-Credit-Receipt": receipt} if receipt else None
                        # Учитываем отдачу до записи ответа: клиент, получивший
                        # байты, должен сразу видеть их в телеметрии и балансе.
                        outer._record_served(params.get("release", ""), index, len(data))
                        self._send(200, data, "application/octet-stream", headers=extra)
                    return
                self._send(404, b'{"error":"not found"}')

            def do_POST(self) -> None:
                if urllib.parse.urlparse(self.path).path != FORWARD_PATH:
                    self._send(404, b'{"error":"not found"}')
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = -1
                if length <= 0 or length > MAX_FORWARD_BODY:
                    self._send(413, b'{"error":"bad body size"}')
                    return
                raw = self.rfile.read(length)
                nonce = ""
                try:
                    payload = json.loads(raw)
                    nonce = str(payload.get("nonce", ""))
                    expected = hmac_hex(outer.settings.mesh_secret, raw)
                    if not hmac.compare_digest(self.headers.get("X-TorrAi-Sig", ""), expected):
                        outer._forget_nonce(nonce)
                        self._send(403, b'{"error":"bad signature"}')
                        return
                    if not outer._consume_nonce(str(payload.get("ts", "")), nonce):
                        self._send(403, b'{"error":"stale request"}')
                        return
                    release_id = str(payload["release"])
                    index = int(payload["index"])
                    activation = _clean_activation(payload["activation"])
                    window = max(1, min(int(payload.get("window", MAX_KV_TOKENS)), MAX_KV_TOKENS))
                    # DIST-05: если клиент прислал session, KV берётся из
                    # хранилища владельца слоя, а не из тела запроса.
                    session_id = str(payload.get("session") or "").strip()[:128]
                    kv_key = (release_id, index, session_id) if session_id else None
                    kv = (
                        outer._kv_load(kv_key, len(activation), window)
                        if kv_key is not None
                        else _clean_kv(payload.get("kv"), len(activation), window)
                    )
                    source = outer.sources.get(release_id)
                    if not source or source.layer(index) is None:
                        self._send(404, b'{"error":"layer not found"}')
                        return
                    if not outer._voucher_allowed(
                        payload.get("voucher"), release_id, index
                    ):
                        self._send(403, b'{"error":"credit voucher required"}')
                        return
                    with outer._slot() as admitted:
                        if not admitted:
                            self._send(503, b'{"error":"node busy"}')
                            return
                        result, updated_kv = layer_transform_with_kv(
                            release_id, index, activation, kv, window
                        )
                        if kv_key is not None:
                            updated_kv = outer._kv_put(
                                kv_key, updated_kv, len(result), window
                            )
                        # PERF-06: клиент с kv_accept в сессионном режиме не
                        # нуждается в теле KV (хранит владелец) — отдаём пустой
                        # список и длину; хеш настоящего KV остаётся для логов.
                        omit_kv = bool(session_id and payload.get("kv_accept"))
                        response_data = {
                            "release": release_id,
                            "index": index,
                            "activation": result,
                            "sha256": hashlib.sha256(canonical_json(result)).hexdigest(),
                            "kv": [] if omit_kv else updated_kv,
                            "kv_len": _kv_length(updated_kv),
                            # PERF-07: в omit-режиме клиент хеш не сверяет
                            # (тело под HMAC) — не сериализуем KV ради хеша.
                            "kv_sha256": ""
                            if omit_kv
                            else hashlib.sha256(canonical_json(updated_kv)).hexdigest(),
                            "window": window,
                            "session": session_id,
                        }
                        receipt = outer._spend_receipt(
                            payload.get("voucher"), release_id, index
                        )
                        if receipt:
                            response_data["credit_receipt"] = json.loads(receipt)
                        body = canonical_json(response_data)
                        # См. GET-ветку: запись до ответа убирает гонку, когда
                        # клиент опрашивает телеметрию сразу после получения.
                        outer._record_served(
                            release_id, index, len(body), forward=True
                        )
                        self._send(200, body)
                except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
                    outer._forget_nonce(nonce)
                    self._send(400, canonical_json({"error": str(exc)}))
                    return

        return Handler

    @property
    def address(self) -> str:
        if not self.server:
            return ""
        port = self.server.server_address[1]
        return f"{self.scheme}://127.0.0.1:{port}"

    def start(self, host: str = "0.0.0.0", port: int | None = None) -> str:
        if self.server:
            return self.address
        self.server = ThreadingHTTPServer((host, port if port is not None else self.settings.layer_node_port), self.handler)
        if self.settings.layer_node_tls:
            from pathlib import Path

            _, _, fingerprint = derive_certificate(self.settings.mesh_secret)
            cert_dir = Path(self.settings.data_dir) / "state" / "tls" / fingerprint[:12]
            self.server.socket = server_context(self.settings.mesh_secret, cert_dir).wrap_socket(
                self.server.socket, server_side=True
            )
            self.scheme = "https"
        self.thread = threading.Thread(target=self.server.serve_forever, name="torr-ai-layer-node", daemon=True)
        self.thread.start()
        return self.address

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
            self.thread = None


class RemoteLayerClient:
    def __init__(
        self,
        settings: Settings,
        ledger=None,
        *,
        node_id: str = "",
        local_address: str = "",
        observer_key=None,
        credit_checkpoint_publisher=None,
        forward_retries: int = 1,
    ) -> None:
        self.settings = settings
        self.forward_retries = max(0, int(forward_retries))
        self.ledger = ledger
        self.node_id = node_id
        self.local_address = local_address
        self.observer_key = observer_key
        self.credit_checkpoint_publisher = credit_checkpoint_publisher
        self._ssl_context = None
        # Счётчик токенов, запрошенных у удалённых слоёв (forward-RPC).
        self._requested_tokens = 0
        self._token_lock = threading.Lock()

    @property
    def requested_tokens(self) -> int:
        with self._token_lock:
            return self._requested_tokens

    def _ssl(self):
        if not self.settings.layer_node_tls:
            return None
        if self._ssl_context is None:
            if not tls_available():
                raise NodeUnavailable("для TLS нужен пакет cryptography")
            self._ssl_context = client_context(self.settings.mesh_secret)
        return self._ssl_context

    def _check_credit(self, amount: float) -> None:
        if self.ledger is None:
            return
        if not self.ledger.can_spend(amount, self.settings):
            raise NodeUnavailable(
                "кредит сидинга исчерпан: раздайте слои или пополните баланс в настройках"
            )

    def _make_credit_voucher(
        self, payee: str, amount_hint: float, release_id: str, layer_index: int
    ) -> dict | None:
        """R31: подписать разрешение на списание для конкретного узла."""
        if not self.settings.enable_credits or not (
            getattr(self.settings, "credit_vouchers_enabled", False)
            or getattr(self.settings, "credit_checkpoints_enabled", False)
            or getattr(self.settings, "credit_spend_receipts_enabled", False)
        ):
            return None
        if self.ledger is None or self.observer_key is None:
            return None
        balance = float(self.ledger.balance(self.settings))
        cap = min(float(amount_hint), balance, MAX_VOUCHER_CAP)
        if cap <= 0:
            return None
        payer = node_id_for_pubkey(self.observer_key.public_hex)
        if not payer:
            return None
        for _ in range(3):
            seq = self.ledger.next_credit_voucher_seq(payer, "issued")
            try:
                voucher = make_credit_voucher(
                    self.settings.mesh_secret,
                    payer,
                    payee,
                    cap,
                    balance,
                    seq,
                    release_id=release_id,
                    layer_index=layer_index,
                    signing_key=self.observer_key.signing_key,
                    pubkey=self.observer_key.public_hex,
                )
            except ValueError:
                return None
            if not self.ledger.store_credit_voucher(voucher, "issued"):
                continue
            value = voucher.to_dict()
            if getattr(self.settings, "credit_checkpoints_enabled", False):
                if self.credit_checkpoint_publisher is None:
                    raise NodeUnavailable(
                        "R32: не опубликован чекпоинт кредитов в DHT"
                    )
                published = self.credit_checkpoint_publisher(
                    value, round(balance - cap, 6)
                )
                if not published:
                    raise NodeUnavailable(
                        "R32: не удалось опубликовать чекпоинт кредитов в DHT"
                    )
            return value
        return None

    def _require_voucher(
        self, payee: str, amount_hint: float, release_id: str, layer_index: int
    ) -> dict:
        voucher = self._make_credit_voucher(payee, amount_hint, release_id, layer_index)
        if voucher is None:
            raise NodeUnavailable(
                "R31: не удалось подписать разрешение на списание кредитов"
            )
        return voucher

    def _accept_spend_receipt(self, value, voucher: dict | None) -> None:
        if not getattr(self.settings, "credit_spend_receipts_enabled", False):
            return
        if self.ledger is None or voucher is None:
            raise NodeUnavailable("R33: нет ваучера для проверки квитанции")
        receipt = verify_credit_spend_receipt(
            value,
            self.settings.mesh_secret,
            expected_payer=str(voucher.get("payer", "")),
            expected_voucher_sig=str(voucher.get("sig", "")),
        )
        if receipt is None:
            raise NodeUnavailable("R33: квитанция провайдера не прошла проверку")
        self.ledger.record_credit_spend_receipt(
            receipt,
            self.settings.mesh_secret,
            expected_payer=str(voucher.get("payer", "")),
            expected_voucher_sig=str(voucher.get("sig", "")),
        )

    def _record_ok(
        self,
        address: str,
        *,
        bytes_count: int = 0,
        latency_ms: float = 0.0,
        forward: bool = False,
        release_id: str = "",
        layer_index: int = -1,
    ) -> None:
        if forward:
            with self._token_lock:
                self._requested_tokens += 1
        if self.ledger is None:
            return
        try:
            if forward:
                self.ledger.record_forward(
                    address,
                    latency_ms=latency_ms,
                    settings=self.settings,
                    release_id=release_id,
                    layer_index=layer_index,
                )
            else:
                self.ledger.record_success(
                    address,
                    bytes_count=bytes_count,
                    latency_ms=latency_ms,
                    settings=self.settings,
                    release_id=release_id,
                    layer_index=layer_index,
                )
        except Exception:
            pass

    def _record_fail(self, address: str, reason: str) -> None:
        if self.ledger is None:
            return
        try:
            self.ledger.record_failure(address, reason=reason)
        except Exception:
            pass

    def _store_service_receipt(
        self,
        address: str,
        release_id: str,
        index: int,
        bytes_count: int,
        layer_sha256: str,
    ) -> None:
        """R29: локальный наблюдатель подписывает факт полученной раздачи."""
        if self.ledger is None or not self.node_id or bytes_count <= 0:
            return
        try:
            from ..trust.reputation import make_service_receipt

            derived = (
                str(getattr(self.settings, "observer_key_source", "independent") or "").lower()
                == "derived"
            )
            signing_key = (
                None
                if derived or self.observer_key is None
                else self.observer_key.signing_key
            )
            receipt = make_service_receipt(
                self.settings.mesh_secret,
                self.node_id,
                _target_key(address),
                bytes_served=bytes_count,
                release_id=release_id,
                layer_index=index,
                layer_sha256=layer_sha256,
                signing_key=signing_key,
                pubkey="" if signing_key is None else self.observer_key.public_hex,
            )
            self.ledger.store_service_receipt(receipt)
        except Exception:
            pass

    def _verify_response(self, response, body: bytes) -> dict:
        signature = response.headers.get("X-TorrAi-Sig", "")
        expected = hmac_hex(self.settings.mesh_secret, hashlib.sha256(body).digest())
        if not hmac.compare_digest(signature, expected):
            raise NodeUnavailable("неверная подпись ответа узла (R12)")
        return {"sha256": response.headers.get("X-TorrAi-Sha256", ""), "signature": signature}

    def probe(self, address: str) -> dict:
        """Запросить телеметрию узла и измерить реальный RTT до него."""
        started = time.perf_counter()
        try:
            with _signed_get(
                _base_url(address, self.settings.layer_node_tls),
                self.settings.mesh_secret,
                "/v1/node/info",
                timeout=max(0.5, self.settings.ping_probe_timeout_ms / 1000.0),
                context=self._ssl(),
            ) as response:
                body = response.read()
            latency_ms = (time.perf_counter() - started) * 1000.0
            meta = self._verify_response(response, body)
            info = json.loads(body)
            if not isinstance(info, dict):
                raise NodeUnavailable("некорректный ответ телеметрии узла")
            info["latency_ms"] = round(latency_ms, 3)
            # Плоский список тёплых слоёв для discovery/телеметрии.
            memory: list[int] = []
            details = info.get("layers") or {}
            if isinstance(details, dict):
                for state in details.values():
                    if isinstance(state, dict):
                        memory.extend(
                            int(value)
                            for value in state.get("memory", []) or []
                            if isinstance(value, (int, float))
                        )
            info["_memory_layers"] = sorted(set(memory))
            info.update(meta)
            return info
        except Exception as exc:
            raise NodeUnavailable(str(exc)) from exc

    def ping(self, address: str) -> dict:
        """Лёгкий пинг клона слоя с измерением RTT (без передачи данных)."""
        started = time.perf_counter()
        try:
            with _signed_get(
                _base_url(address, self.settings.layer_node_tls),
                self.settings.mesh_secret,
                PING_PATH,
                timeout=max(0.5, self.settings.ping_probe_timeout_ms / 1000.0),
                context=self._ssl(),
            ) as response:
                body = response.read()
            latency_ms = (time.perf_counter() - started) * 1000.0
            meta = self._verify_response(response, body)
            data = json.loads(body)
            if not isinstance(data, dict):
                raise NodeUnavailable("некорректный ответ ping")
            data["latency_ms"] = round(latency_ms, 3)
            data.update(meta)
            return data
        except Exception as exc:
            raise NodeUnavailable(str(exc)) from exc

    def verify_observer(
        self,
        address: str,
        *,
        trust=None,
        min_service_mb=None,
        release_id: str = "",
        layer_index: int = -1,
    ) -> bool:
        """R20: подтвердить контроль над ключом наблюдателя и отметить его голос.

        Узел подписывает наш случайный nonce своим observer-ключом; ответ
        дополнительно защищён HMAC и SHA-256. Голос засчитывается только если
        ключ закреплён (для независимого ключа — явно) и есть подтверждённая
        отдача данных, если она требуется настройками.
        """
        if self.ledger is None:
            return False
        from ..trust.observer_key import ObserverKey
        from ..trust.reputation import AttestationTrust

        active = trust if trust is not None else AttestationTrust.from_settings(self.settings)
        challenge = uuid.uuid4().hex
        params = {"challenge": challenge}
        if active.pow_bits:
            # R24: запрашиваем у наблюдателя доказательство работы за identity.
            params["bits"] = str(active.pow_bits)
        try:
            with _signed_get(
                _base_url(address, self.settings.layer_node_tls),
                self.settings.mesh_secret,
                OBSERVER_CHALLENGE_PATH,
                params,
                timeout=min(2.0, self.settings.remote_layer_timeout_ms / 1000.0),
                context=self._ssl(),
            ) as response:
                body = response.read(MAX_FORWARD_BODY + 1)
            if len(body) > MAX_FORWARD_BODY:
                return False
            meta = self._verify_response(response, body)
            if meta["sha256"] != hashlib.sha256(body).hexdigest():
                return False
            data = json.loads(body)
            if not isinstance(data, dict):
                return False
            node_id = str(data.get("node_id", "")).strip()
            pubkey = str(data.get("pubkey", "")).strip().lower()
            key_source = str(data.get("key_source", "independent")).lower()
            pow_bits = 0
            pow_nonce = ""
            if active.pow_bits:
                try:
                    pow_bits = int(data.get("pow_bits", -1))
                except (TypeError, ValueError, OverflowError):
                    pow_bits = -1
                pow_nonce = str(data.get("pow_nonce", ""))
                if pow_bits != active.pow_bits:
                    return False
                if not verify_observer_pow(
                    pubkey, challenge, pow_nonce, pow_bits
                ):
                    return False
            signed = {
                "node_id": node_id,
                "pubkey": pubkey,
                "key_source": key_source,
                "nonce": str(data.get("nonce", "")),
                "ts": int(float(data.get("ts", 0))),
            }
            if active.pow_bits:
                # Подпись покрывает и доказательство, иначе его можно подменить.
                signed["pow_bits"] = pow_bits
                signed["pow_nonce"] = pow_nonce
            if (
                signed["nonce"] != challenge
                or abs(time.time() - signed["ts"]) > FRESHNESS_SECONDS
            ):
                return False
            if not active.allows(node_id, node_id):
                return False
            if not active.observer_key_allowed(
                node_id,
                pubkey,
                require_pin=(key_source != "derived"),
                self_certified=(key_source != "derived"),
            ):
                return False
            if not ObserverKey.verify(
                pubkey, canonical_json(signed), str(data.get("sig", ""))
            ):
                return False
            minimum = (
                getattr(self.settings, "attestation_min_service_mb", 0.0)
                if min_service_mb is None
                else min_service_mb
            )
            return self.ledger.mark_voter(
                node_id,
                pubkey,
                address,
                ttl_seconds=active.voter_ttl_seconds,
                min_service_mb=minimum,
                release_id=release_id,
                layer_index=layer_index,
                skip_service_proof=bool(getattr(active, "require_service_receipt", False)),
            )
        except Exception:
            return False

    def fetch_attestations(
        self, address: str, target: str, release_id: str = "", layer_index: int = -1
    ) -> int:
        """Забрать подписанные наблюдения узла о ``target``; вернуть число принятых."""
        if self.ledger is None:
            return 0
        params = {"target": _target_key(target)}
        if release_id and layer_index >= 0:
            params["release"] = release_id
            params["layer"] = str(layer_index)
        try:
            with _signed_get(
                _base_url(address, self.settings.layer_node_tls),
                self.settings.mesh_secret,
                REPUTATION_GOSSIP_PATH,
                params,
                timeout=min(2.0, self.settings.remote_layer_timeout_ms / 1000.0),
                context=self._ssl(),
            ) as response:
                body = response.read(MAX_FORWARD_BODY + 1)
            if len(body) > MAX_FORWARD_BODY:
                raise NodeUnavailable("слишком большой ответ репутации")
            meta = self._verify_response(response, body)
            if meta["sha256"] != hashlib.sha256(body).hexdigest():
                raise NodeUnavailable("R1: хеш ответа репутации не совпал")
            data = json.loads(body)
            items = data.get("attestations", []) if isinstance(data, dict) else None
            if not isinstance(items, list):
                raise NodeUnavailable("некорректный формат аттестаций")
            accepted = 0
            from ..trust.reputation import AttestationTrust

            trust = AttestationTrust.from_settings(self.settings)
            if trust.require_voter:
                # R20/R23: подтверждение ключа с привязкой proof к запрошенному слою.
                self.verify_observer(
                    address,
                    trust=trust,
                    release_id=release_id,
                    layer_index=layer_index,
                )
            for item in items[:MAX_REPUTATION_ITEMS]:
                if self.ledger.import_attestation(
                    item,
                    self.settings.mesh_secret,
                    local_node_id=self.node_id,
                    local_addresses=tuple(
                        value for value in (self.local_address,) if value
                    ),
                    trust=trust,
                ):
                    accepted += 1
            return accepted
        except Exception as exc:
            # Gossip — best-effort: отсутствие поддержки не должно портить репутацию узла.
            if isinstance(exc, NodeUnavailable):
                raise
            raise NodeUnavailable(str(exc)) from exc

    def fetch_layer(self, address: str, release_id: str, index: int, expected_sha: str = "") -> bytes:
        params = {"release": release_id, "index": str(index)}
        voucher_data: dict | None = None
        started = time.perf_counter()
        try:
            self._check_credit(self.settings.credit_per_forward)
            if (
                getattr(self.settings, "credit_vouchers_enabled", False)
                or getattr(self.settings, "credit_checkpoints_enabled", False)
                or getattr(self.settings, "credit_spend_receipts_enabled", False)
            ) and self.settings.enable_credits:
                cap = self.settings.credit_per_forward + (
                    self.settings.credit_per_mb * MAX_REAL_BYTES / (1024 * 1024)
                )
                voucher_data = self._require_voucher(address, cap, release_id, index)
                params["voucher"] = json.dumps(
                    voucher_data, sort_keys=True, separators=(",", ":")
                )
            with _signed_get(
                _base_url(address, self.settings.layer_node_tls),
                self.settings.mesh_secret,
                "/v1/layer",
                params,
                timeout=self.settings.remote_layer_timeout_ms / 1000.0,
                context=self._ssl(),
            ) as response:
                body = response.read(MAX_REAL_BYTES + 1)
            if self.settings.enable_credits:
                self._check_credit(
                    len(body) / (1024 * 1024) * self.settings.credit_per_mb
                )
            meta = self._verify_response(response, body)
            if expected_sha and meta["sha256"] != expected_sha:
                raise NodeUnavailable("R1: хеш слоя от узла не совпал с манифестом")
            if getattr(self.settings, "credit_spend_receipts_enabled", False):
                raw_receipt = response.headers.get("X-TorrAi-Credit-Receipt", "")
                if not raw_receipt:
                    raise NodeUnavailable("R33: узел не вернул квитанцию о списании")
                self._accept_spend_receipt(raw_receipt, voucher_data)
            self._record_ok(
                address,
                bytes_count=len(body),
                latency_ms=(time.perf_counter() - started) * 1000.0,
                release_id=release_id,
                layer_index=index,
            )
            self._store_service_receipt(
                address,
                release_id,
                index,
                len(body),
                expected_sha or str(meta.get("sha256") or ""),
            )
            return body
        except Exception as exc:
            self._record_fail(address, str(exc))
            if isinstance(exc, NodeUnavailable):
                raise
            raise NodeUnavailable(str(exc)) from exc

    def _forward_raw(
        self,
        address: str,
        release_id: str,
        index: int,
        activation: list[float],
        kv: KVState | None,
        window: int,
        session: str | None = None,
        cancel=None,
    ) -> tuple[list[float], KVState]:
        clean_activation = _clean_activation(activation)
        window = max(1, min(window, MAX_KV_TOKENS))
        clean_kv = _clean_kv(kv, len(clean_activation), window)
        # DIST-06: каждая попытка заново подписывает запрос (свежие ts/nonce
        # и voucher), повторяются только транзиентные сбои до ответа.
        attempts = self.forward_retries + 1
        body = b""
        response = None
        voucher_data: dict | None = None
        for attempt in range(attempts):
            if cancel is not None and cancel.is_set():
                raise NodeUnavailable("генерация отменена пользователем")
            payload = {
                "release": release_id,
                "index": int(index),
                "activation": clean_activation,
                # DIST-14: в сессионном режиме KV хранит владелец слоя и
                # сервер игнорирует тело — не тащим его в обе стороны зря.
                "kv": [] if session else clean_kv,
                "window": window,
                "ts": int(time.time()),
                "nonce": uuid.uuid4().hex,
            }
            if session:
                payload["session"] = str(session)[:128]
                # PERF-06: узел знаком с флагом отвечает kv=[] + kv_len;
                # старые узлы его игнорируют и шлют полный KV (совместимо).
                payload["kv_accept"] = True
            voucher_data = None
            try:
                if (
                    getattr(self.settings, "credit_vouchers_enabled", False)
                    or getattr(self.settings, "credit_checkpoints_enabled", False)
                    or getattr(self.settings, "credit_spend_receipts_enabled", False)
                ) and self.settings.enable_credits:
                    voucher_data = self._require_voucher(
                        address, self.settings.credit_per_forward, release_id, index
                    )
                    payload["voucher"] = voucher_data
                request = _signed_post(
                    _base_url(address, self.settings.layer_node_tls), self.settings.mesh_secret, FORWARD_PATH, payload
                )
                with urllib.request.urlopen(
                    request, timeout=self.settings.remote_layer_timeout_ms / 1000.0, context=self._ssl()
                ) as response:
                    body = response.read()
                break
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace").strip()[:200]
                except Exception:
                    detail = ""
                if exc.code in (502, 503, 504) and attempt < attempts - 1:
                    time.sleep(0.25 * (attempt + 1))
                    continue
                raise NodeUnavailable(
                    f"узел вернул HTTP {exc.code}: {detail or exc.reason}"
                ) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt == attempts - 1:
                    raise NodeUnavailable(str(exc)) from exc
                time.sleep(0.25 * (attempt + 1))
        meta = self._verify_response(response, body)
        if meta["sha256"] != hashlib.sha256(body).hexdigest():
            raise NodeUnavailable("R1: хеш ответа узла не совпал")
        try:
            result = json.loads(body)
        except json.JSONDecodeError as exc:
            raise NodeUnavailable("некорректный ответ узла") from exc
        if result.get("release") != release_id or result.get("index") != int(index):
            raise NodeUnavailable("узел ответил не за запрошенный слой")
        try:
            values = _clean_activation(result.get("activation"))
            raw_kv = result.get("kv")
            kv_len_header = result.get("kv_len")
            # PERF-06: сессионный ответ без тела KV — валидируем длину;
            # целостность тела уже покрыта HMAC-подписью ответа.
            omit_kv = bool(
                session
                and raw_kv == []
                and isinstance(kv_len_header, int)
                and not isinstance(kv_len_header, bool)
                and kv_len_header >= 0
            )
            updated_kv = [] if omit_kv else _clean_kv(raw_kv, len(values), window)
        except ValueError as exc:
            raise NodeUnavailable(str(exc)) from exc
        if len(values) != len(clean_activation):
            raise NodeUnavailable("узел вернул активацию неверной формы")
        if result.get("sha256") != hashlib.sha256(canonical_json(values)).hexdigest():
            raise NodeUnavailable("R1: хеш активации от узла не совпал")
        if not omit_kv and result.get("kv_sha256") != hashlib.sha256(canonical_json(updated_kv)).hexdigest():
            raise NodeUnavailable("R1: хеш KV от узла не совпал")
        if session:
            # DIST-05: длину сессионного KV клиент не знает — проверяем только окно.
            kv_length = int(kv_len_header) if omit_kv else _kv_length(updated_kv)
            if kv_length > window:
                raise NodeUnavailable("узел вернул слишком длинный KV-контекст")
        elif _kv_length(updated_kv) > _kv_length(clean_kv) + 1:
            raise NodeUnavailable("узел вернул слишком длинный KV-контекст")
        if getattr(self.settings, "credit_spend_receipts_enabled", False):
            receipt = result.get("credit_receipt")
            if not receipt:
                raise NodeUnavailable("R33: узел не вернул квитанцию о списании")
            self._accept_spend_receipt(receipt, voucher_data)
        return values, updated_kv

    def forward(self, address: str, release_id: str, index: int, activation: list[float]) -> list[float]:
        """Signed RPC without KV state (backwards-compatible helper)."""
        values, _ = self.forward_state(address, release_id, index, activation)
        return values

    def forward_state(
        self,
        address: str,
        release_id: str,
        index: int,
        activation: list[float],
        kv: KVState | None = None,
        window: int = MAX_KV_TOKENS,
        session: str | None = None,
        cancel=None,
    ) -> tuple[list[float], KVState]:
        """Signed RPC with rolling KV state; both activation and KV are verified.

        DIST-05: при ``session`` KV хранит владелец слоя и возвращает его
        только для проверки SHA-256; клиентский ``kv`` игнорируется сервером.
        DIST-06: ``cancel`` (threading.Event) проверяется перед каждой
        попыткой; in-flight запрос ограничен remote_layer_timeout.
        """
        started = time.perf_counter()
        try:
            self._check_credit(self.settings.credit_per_forward)
            values, updated_kv = self._forward_raw(
                address, release_id, index, activation, kv, window, session=session, cancel=cancel
            )
            self._record_ok(
                address,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                forward=True,
                release_id=release_id,
                layer_index=index,
            )
            return values, updated_kv
        except Exception as exc:
            self._record_fail(address, str(exc))
            if isinstance(exc, NodeUnavailable):
                raise
            raise NodeUnavailable(str(exc)) from exc
