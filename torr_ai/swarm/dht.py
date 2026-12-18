"""Публичное обнаружение узлов слоёв через BEP44 mutable items.

Групповой ключ выводится из ``mesh_secret``. Каталог узлов хранится под отдельной
солью ``torr-ai-dir-v1:<release>``; записи имеют версии и сливаются по ``node_id``,
а каждый узел дополнительно пишет персональный шард каталога под своим ключом —
так индекс, перетёртый параллельной публикацией, восстанавливается. Объявления
узлов лежат под ключами из ``mesh_secret`` и ``node_id`` с солью release ID; для
старых клиентов остаётся одна общая запись на релиз. Все payload повторно
проверяются HMAC-подписью ``LayerDiscovery``, поэтому подмена узла без секрета
сети невозможна.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import json
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass

from nacl.exceptions import BadSignatureError
from nacl.signing import SigningKey, VerifyKey

from ..core.events import EventBus
from ..core.models import Settings
from ..inference.node import hmac_hex
from ..trust.credits import credit_network_tag
from ..trust.observer_key import node_id_for_pubkey
from .discovery import LayerDiscovery, LayerNodeInfo

DHT_ITEM_TTL_SECONDS = 300.0
DHT_REPUBLISH_SECONDS = 180.0
DHT_LOOKUP_SECONDS = 60.0
# OPS-15: libtorrent DHT block_ratelimit по умолчанию — 5 пакетов/с на IP
# (усреднение за 10 с, бан на 300 с). Одна BEP44-публикация отправляет get+put
# каждому узлу, поэтому частые повторы быстро банят даже loopback-адрес.
DHT_PUT_RETRY_SECONDS = 2.0
DIRECTORY_SLOTS = 16  # R28: число независимых слотов указателей каталога
DIRECTORY_SLOT_LIMIT = 64

# PUB-01: публичный каталог опубликованных релизов. BEP44-запись ограничена
# ~1000 байтами, поэтому релизы раскладываются по слотам, а сам подписанный
# манифест передаётся сжатыми чанками под отдельными ключами.
CATALOG_SLOTS = 8
CATALOG_SLOT_LIMIT = 4
CATALOG_TTL_SECONDS = 3600.0
CATALOG_MANIFEST_CHUNK_BYTES = 560
CATALOG_MANIFEST_MAX_CHUNKS = 64
CATALOG_MAX_ITEM_BYTES = 960

# локальная сериализация read-modify-write каталога между publish-потоками
_DIRECTORY_LOCK = threading.RLock()


@dataclass(frozen=True)
class DhtKeys:
    seed: bytes
    public_key: bytes
    secret_key: bytes  # 64-byte expanded Ed25519 secret (orlp format, как в libtorrent)


@dataclass(frozen=True)
class SignedDhtItem:
    value: bytes
    seq: int
    signature: bytes


def derive_dht_keys(mesh_secret: str) -> DhtKeys:
    seed = hashlib.sha256(b"torr-ai-dht-v1:" + mesh_secret.encode("utf-8")).digest()
    signing = SigningKey(seed)
    expanded = bytearray(hashlib.sha512(seed).digest())
    expanded[0] &= 248
    expanded[31] &= 63
    expanded[31] |= 64
    return DhtKeys(seed, signing.verify_key.encode(), bytes(expanded))


def derive_node_dht_keys(mesh_secret: str, node_id: str) -> DhtKeys:
    """Персональный ключ узла: один узел не перетирает записи других."""
    seed = hashlib.sha256(
        b"torr-ai-dht-node-v1:"
        + mesh_secret.encode("utf-8")
        + b":"
        + node_id.encode("utf-8")
    ).digest()
    signing = SigningKey(seed)
    expanded = bytearray(hashlib.sha512(seed).digest())
    expanded[0] &= 248
    expanded[31] &= 63
    expanded[31] |= 64
    return DhtKeys(seed, signing.verify_key.encode(), bytes(expanded))


def canonical_json(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def dht_salt(release_id: str) -> bytes:
    raw = release_id.encode("utf-8")
    if len(raw) > 64:
        raw = hashlib.sha256(raw).digest()
    return raw


def directory_salt(release_id: str) -> bytes:
    return dht_salt("torr-ai-dir-v1:" + release_id)


def directory_slot_salt(release_id: str, slot: int) -> bytes:
    """R28: отдельный BEP44-ключ под указатель каталога для одного слота."""
    return dht_salt(f"torr-ai-dir-slot-v1:{release_id}:{int(slot)}")


DIRECTORY_JOURNAL_LIMIT = 16


def directory_journal_salt(release_id: str, node_id: str, seq: int) -> bytes:
    """TRUST-04: append-only запись журнала каталога одного узла."""
    return dht_salt(f"torr-ai-dir-journal-v1:{release_id}:{node_id}:{int(seq)}")


def directory_slot_for(node_id: str) -> int:
    digest = hashlib.sha256(str(node_id or "").encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % DIRECTORY_SLOTS


def catalog_slot_salt(slot: int) -> bytes:
    return dht_salt(f"torr-ai-release-catalog-v1:{int(slot)}")


def catalog_slot_for(release_id: str) -> int:
    raw = f"torr-ai-release-catalog-slot-v1:{release_id}".encode("utf-8")
    return int.from_bytes(hashlib.sha256(raw).digest()[:4], "big") % CATALOG_SLOTS


def catalog_manifest_salt(release_id: str, index: int) -> bytes:
    return dht_salt(f"torr-ai-release-manifest-v1:{release_id}:{int(index)}")


def _signed_payload(mesh_secret: str, payload: dict) -> bytes:
    body = dict(payload)
    body.pop("sig", None)
    body["sig"] = hmac_hex(mesh_secret, canonical_json(body))
    return canonical_json(body)


def _verified_payload(mesh_secret: str, raw: bytes) -> dict | None:
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    signature = str(payload.pop("sig", "") or "")
    if not signature:
        return None
    expected = hmac_hex(mesh_secret, canonical_json(payload))
    if not hmac.compare_digest(signature, expected):
        return None
    return payload


def _catalog_entry(payload: dict) -> dict | None:
    """Нормализовать запись каталога (поддерживает компактные wire-ключи)."""
    try:
        release_id = str(payload.get("release_id") or payload.get("r") or "").strip()
        if not release_id:
            return None
        return {
            "release_id": release_id,
            "name": str(payload.get("name", payload.get("n", "")) or release_id)[:96],
            "size": max(0, int(payload.get("size", payload.get("z", 0)) or 0)),
            "layers": max(0, int(payload.get("layers", payload.get("l", 0)) or 0)),
            "license": str(payload.get("license", payload.get("c", "")) or "")[:40],
            "infohash": str(payload.get("infohash", payload.get("i", "")) or "")
            .strip()
            .lower()[:64],
            "publisher": str(payload.get("publisher", payload.get("p", "")) or "")[:60],
            "signer": str(payload.get("signer", payload.get("s", "")) or "")
            .strip()
            .lower()[:128],
            "chunks": max(0, int(payload.get("chunks", payload.get("m", 0)) or 0)),
            "manifest_sha256": str(
                payload.get("manifest_sha256", payload.get("h", "")) or ""
            )
            .strip()
            .lower()[:64],
            "ts": int(payload.get("ts", payload.get("t", 0)) or 0),
        }
    except (TypeError, ValueError):
        return None


def _catalog_wire(entry: dict) -> dict:
    return {
        "r": entry["release_id"],
        "n": entry["name"],
        "z": int(entry["size"]),
        "l": int(entry["layers"]),
        "c": entry["license"],
        "i": entry["infohash"],
        "p": entry["publisher"],
        "s": entry["signer"],
        "m": int(entry["chunks"]),
        "h": entry["manifest_sha256"],
        "t": int(entry["ts"]),
    }


def build_catalog_slot(
    mesh_secret: str, slot: int, entries: list[dict], version: int | None = None
) -> bytes:
    normalized = [e for e in (_catalog_entry(item) for item in entries) if e is not None]
    payload = {
        "v": 1,
        "slot": int(slot),
        "ver": int(version) if version is not None else int(time.time_ns()),
        "ts": int(time.time()),
        "releases": [_catalog_wire(e) for e in normalized],
    }
    return _signed_payload(mesh_secret, payload)


def verify_catalog_slot(
    mesh_secret: str,
    keys: DhtKeys,
    slot: int,
    item: SignedDhtItem,
    *,
    max_age: float = CATALOG_TTL_SECONDS,
) -> list[dict] | None:
    salt = catalog_slot_salt(slot)
    if not verify_signed_item(keys, salt, item):
        return None
    payload = _verified_payload(mesh_secret, item.value)
    if payload is None or payload.get("v") != 1:
        return None
    try:
        if int(payload.get("slot", -1)) != int(slot):
            return None
        ts = int(payload.get("ts", 0) or 0)
    except (TypeError, ValueError):
        return None
    now = time.time()
    if ts <= 0 or now - ts > max_age or ts - now > 300:
        return None
    releases = payload.get("releases")
    if not isinstance(releases, list):
        return None
    result: list[dict] = []
    for raw in releases:
        if not isinstance(raw, dict):
            continue
        entry = _catalog_entry(raw)
        if entry is None or not entry["release_id"] or not entry["manifest_sha256"]:
            continue
        if entry["ts"] <= 0 or now - entry["ts"] > max_age or entry["ts"] - now > 300:
            continue
        result.append(entry)
    return result


def merge_catalog_entries(
    entries: list[dict],
    extra: list[dict] | None = None,
    *,
    max_age: float = CATALOG_TTL_SECONDS,
) -> list[dict]:
    now = time.time()
    merged: dict[str, dict] = {}
    for item in [*entries, *(extra or [])]:
        entry = _catalog_entry(item)
        if entry is None or not entry["release_id"] or not entry["manifest_sha256"]:
            continue
        if entry["ts"] <= 0 or now - entry["ts"] > max_age or entry["ts"] - now > 300:
            continue
        current = merged.get(entry["release_id"])
        if current is None or (entry["ts"], entry["chunks"]) > (
            current["ts"],
            current["chunks"],
        ):
            merged[entry["release_id"]] = entry
    return sorted(merged.values(), key=lambda e: (-int(e["ts"]), e["release_id"]))


def fit_catalog_slot(
    mesh_secret: str, slot: int, entries: list[dict], own_release_id: str
) -> tuple[list[dict], bytes]:
    """Уложить записи слота в BEP44-лимит, сохраняя прежде всего свой релиз."""
    kept = list(entries)
    while kept:
        data = build_catalog_slot(mesh_secret, slot, kept[:CATALOG_SLOT_LIMIT])
        if len(data) <= CATALOG_MAX_ITEM_BYTES:
            return kept[:CATALOG_SLOT_LIMIT], data
        if any(item["release_id"] != own_release_id for item in kept):
            index = next(
                i
                for i in range(len(kept) - 1, -1, -1)
                if kept[i]["release_id"] != own_release_id
            )
            kept.pop(index)
            continue
        trimmed = []
        for item in kept:
            copy = dict(item)
            copy["name"] = copy["name"][:24]
            copy["publisher"] = copy["publisher"][:16]
            copy["license"] = copy["license"][:16]
            trimmed.append(copy)
        if trimmed == kept:
            return [], b""
        kept = trimmed
    return [], b""


def encode_catalog_manifest(manifest: dict) -> tuple[list[bytes], str]:
    raw = json.dumps(
        manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    compressed = gzip.compress(raw, mtime=0)
    digest = hashlib.sha256(compressed).hexdigest()
    chunks = [
        compressed[i : i + CATALOG_MANIFEST_CHUNK_BYTES]
        for i in range(0, len(compressed), CATALOG_MANIFEST_CHUNK_BYTES)
    ] or [b""]
    return chunks, digest


def build_catalog_manifest_chunk(
    mesh_secret: str,
    release_id: str,
    index: int,
    total: int,
    digest: str,
    chunk: bytes,
) -> bytes:
    return _signed_payload(
        mesh_secret,
        {
            "v": 1,
            "r": release_id,
            "i": int(index),
            "n": int(total),
            "h": digest,
            "d": base64.b64encode(chunk).decode("ascii"),
        },
    )


def verify_catalog_manifest_chunk(
    mesh_secret: str,
    release_id: str,
    index: int,
    total: int,
    digest: str,
    item: SignedDhtItem,
    keys: DhtKeys,
    salt: bytes,
) -> bytes | None:
    if not verify_signed_item(keys, salt, item):
        return None
    payload = _verified_payload(mesh_secret, item.value)
    if payload is None or payload.get("v") != 1:
        return None
    try:
        if str(payload.get("r", "")) != release_id:
            return None
        if int(payload.get("i", -1)) != int(index):
            return None
        if int(payload.get("n", -1)) != int(total):
            return None
        if str(payload.get("h", "")) != digest:
            return None
        return base64.b64decode(str(payload.get("d", "")), validate=True)
    except (TypeError, ValueError):
        return None


def bencode_bytes(value: bytes) -> bytes:
    return str(len(value)).encode("ascii") + b":" + value


def mutable_item_buffer(value: bytes, salt: bytes, seq: int) -> bytes:
    """Канонический буфер BEP44 для проверки подписи mutable item."""
    return (
        (b"4:salt" + bencode_bytes(salt) if salt else b"")
        + b"3:seqi"
        + str(int(seq)).encode("ascii")
        + b"e1:v"
        + bencode_bytes(value)
    )


def verify_signed_item(keys: DhtKeys, salt: bytes, item: SignedDhtItem) -> bool:
    if item.seq < 0 or len(item.signature) != 64:
        return False
    try:
        VerifyKey(keys.public_key).verify(
            mutable_item_buffer(item.value, salt, item.seq), item.signature
        )
        return True
    except (BadSignatureError, ValueError, TypeError):
        return False


def dht_keys_from_signing_key(signing_key) -> DhtKeys:
    """BEP44-ключ из независимого Ed25519-ключа наблюдателя (R32)."""
    seed = bytes(signing_key.encode())
    expanded = bytearray(hashlib.sha512(seed).digest())
    expanded[0] &= 248
    expanded[31] &= 63
    expanded[31] |= 64
    return DhtKeys(seed, bytes(signing_key.verify_key.encode()), bytes(expanded))


def credit_checkpoint_salt(public_hex: str) -> bytes:
    """Отдельный BEP44-ключ под последний ваучер каждого плательщика."""
    return dht_salt("torr-ai-credit-v1:" + str(public_hex or "").strip().lower())


def build_credit_checkpoint(
    mesh_secret: str,
    signing_key,
    seq: int,
    balance_after: float,
    voucher_sig: str,
) -> bytes:
    """Подписать публичный чекпоинт с последним номером ваучера плательщика."""
    public_hex = bytes(signing_key.verify_key).hex()
    payload = {
        "v": 1,
        "payer": node_id_for_pubkey(public_hex),
        "pubkey": public_hex,
        "seq": int(seq),
        "balance_after": round(max(0.0, float(balance_after)), 6),
        "last_voucher_sha256": hashlib.sha256(str(voucher_sig).encode("utf-8")).hexdigest(),
        "network": credit_network_tag(mesh_secret),
        "ts": int(time.time()),
        "nonce": uuid.uuid4().hex,
    }
    signature = base64.b64encode(signing_key.sign(canonical_json(payload)).signature).decode(
        "ascii"
    )
    payload["sig"] = signature
    return canonical_json(payload)


def verify_credit_checkpoint(
    mesh_secret: str, public_hex: str, item: SignedDhtItem
) -> dict | None:
    """Проверить BEP44, метку сети и Ed25519-подпись чекпоинта."""
    try:
        key_hex = str(public_hex or "").strip().lower()
        keys = DhtKeys(b"", bytes.fromhex(key_hex), b"")
    except (ValueError, TypeError):
        return None
    if not verify_signed_item(keys, credit_checkpoint_salt(key_hex), item):
        return None
    try:
        payload = json.loads(item.value)
        if payload.get("v") != 1:
            return None
        if str(payload.get("pubkey", "")).strip().lower() != key_hex:
            return None
        if node_id_for_pubkey(key_hex) != str(payload.get("payer", "")):
            return None
        if abs(time.time() - int(payload["ts"])) > DHT_ITEM_TTL_SECONDS:
            return None
        if str(payload.get("network", "")) != credit_network_tag(mesh_secret):
            return None
        seq = int(payload["seq"])
        if seq <= 0:
            return None
        balance_after = float(payload["balance_after"])
        head = str(payload.get("last_voucher_sha256", ""))
        if len(head) != 64 or any(c not in "0123456789abcdef" for c in head):
            return None
        signature = str(payload.pop("sig", ""))
        if not VerifyKey(bytes.fromhex(key_hex)).verify(
            canonical_json(payload), base64.b64decode(signature, validate=True)
        ):
            return None
        payload["sig"] = signature
        payload["seq"] = seq
        payload["balance_after"] = balance_after
        return payload
    except (
        KeyError,
        TypeError,
        ValueError,
        json.JSONDecodeError,
        BadSignatureError,
    ):
        return None


def build_directory(
    mesh_secret: str,
    release_id: str,
    entries: list[dict],
    version: int | None = None,
    *,
    require_self_certified: bool = False,
) -> bytes:
    """Каталог узлов/release с версиями и HMAC-подписью внутри BEP44-записи."""
    ver = int(version) if version is not None else int(time.time_ns())
    normalized: list[dict] = []
    for entry in entries:
        try:
            node_id = str(entry.get("node_id", ""))
            if not node_id:
                continue
            pubkey = str(entry.get("pubkey", "") or "").strip().lower()
            if require_self_certified and node_id_for_pubkey(pubkey) != node_id:
                # R27: в каталог с self-certified ID попадает только ключ узла.
                continue
            normalized.append(
                {
                    "node_id": node_id,
                    "layers": sorted({int(i) for i in entry.get("layers", [])}),
                    "ts": int(entry.get("ts", int(time.time()))),
                    "ver": int(entry.get("ver", 0)),
                    "pubkey": pubkey,
                }
            )
        except (TypeError, ValueError):
            continue
    payload = {
        "v": 2,
        "ver": ver,
        "release": release_id,
        "nodes": sorted(normalized, key=lambda e: e["node_id"]),
        "ts": int(time.time()),
    }
    payload["sig"] = hmac_hex(mesh_secret, canonical_json(payload))
    return canonical_json(payload)


def verify_directory(
    mesh_secret: str,
    keys: DhtKeys,
    salt: bytes,
    item: SignedDhtItem,
    *,
    require_self_certified: bool = False,
) -> list[dict] | None:
    """Проверить BEP44, HMAC и свежесть каталога; вернуть записи узлов."""
    if not verify_signed_item(keys, salt, item):
        return None
    try:
        payload = json.loads(item.value)
        if payload.get("v") not in (1, 2) or not isinstance(payload.get("release"), str):
            return None
        if abs(time.time() - int(payload["ts"])) > DHT_ITEM_TTL_SECONDS:
            return None
        signature = payload.pop("sig", "")
        expected = hmac_hex(mesh_secret, canonical_json(payload))
        if not hmac.compare_digest(signature, expected):
            return None
        nodes = payload.get("nodes")
        if not isinstance(nodes, list):
            return None
        result: list[dict] = []
        for entry in nodes:
            if not isinstance(entry, dict):
                continue
            node_id = str(entry.get("node_id", ""))
            if not node_id:
                continue
            pubkey = str(entry.get("pubkey", "") or "").strip().lower()
            if require_self_certified and node_id_for_pubkey(pubkey) != node_id:
                # R27: запись каталога обязана соответствовать ключу узла.
                continue
            layers = entry.get("layers", [])
            if not isinstance(layers, list):
                continue
            try:
                result.append(
                    {
                        "node_id": node_id,
                        "layers": sorted({int(i) for i in layers}),
                        "ts": int(entry.get("ts", payload["ts"])),
                        "ver": int(entry.get("ver", 0)),
                        "pubkey": pubkey,
                    }
                )
            except (TypeError, ValueError):
                continue
        return result
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


def merge_directory_entries(
    entries: list[dict],
    extra: list[dict] | None = None,
    *,
    require_self_certified: bool = False,
) -> list[dict]:
    """Слить записи по node_id, выбирая более новую версию и отбрасывая устаревшие."""
    now = int(time.time())
    merged: dict[str, dict] = {}
    for entry in [*entries, *(extra or [])]:
        try:
            node_id = str(entry.get("node_id", ""))
            if not node_id:
                continue
            pubkey = str(entry.get("pubkey", "") or "").strip().lower()
            if require_self_certified and node_id_for_pubkey(pubkey) != node_id:
                continue
            ts = int(entry.get("ts", 0))
            if abs(now - ts) > DHT_ITEM_TTL_SECONDS:
                continue
            ver = int(entry.get("ver", 0))
            layers = sorted({int(i) for i in entry.get("layers", [])})
        except (TypeError, ValueError):
            continue
        candidate = {
            "node_id": node_id,
            "layers": layers,
            "ts": ts,
            "ver": ver,
        }
        if pubkey:
            candidate["pubkey"] = pubkey
        current = merged.get(node_id)
        if current is None:
            merged[node_id] = candidate
        elif (ver, ts) > (int(current["ver"]), int(current["ts"])):
            # R27: при конфликте побеждает более свежая запись с тем же ключом.
            merged[node_id] = candidate
        elif not current.get("pubkey") and pubkey:
            # Равная версия не перетирает запись, но восстанавливает отсутствующий ключ.
            merged[node_id] = candidate
    return sorted(merged.values(), key=lambda e: e["node_id"])


def next_directory_version(entries: list[dict]) -> int:
    """Монотонная версия: время в наносекундах или предыдущая версия + 1."""
    highest = max((int(e.get("ver", 0)) for e in entries), default=0)
    return max(int(time.time_ns()), highest + 1)


class DhtSession(ABC):
    """Минимальный интерфейс над BEP44 mutable items."""

    @abstractmethod
    def put(self, keys: DhtKeys, salt: bytes, value: bytes, timeout: float = 5.0) -> bool: ...

    @abstractmethod
    def get(self, keys: DhtKeys, salt: bytes, timeout: float = 12.0) -> SignedDhtItem | None: ...

    @abstractmethod
    def stop(self) -> None: ...


class FakeDhtSession(DhtSession):
    """Детерминированная DHT в памяти для тестов и офлайн-режима."""

    def __init__(self) -> None:
        self._items: dict[tuple[bytes, bytes], SignedDhtItem] = {}
        self._lock = threading.RLock()

    def put(self, keys: DhtKeys, salt: bytes, value: bytes, timeout: float = 5.0) -> bool:
        with self._lock:
            key = (keys.public_key, salt)
            previous = self._items.get(key)
            seq = (previous.seq + 1) if previous else 1
            signature = SigningKey(keys.seed).sign(
                mutable_item_buffer(value, salt, seq)
            ).signature
            self._items[key] = SignedDhtItem(value, seq, signature)
            return True

    def get(self, keys: DhtKeys, salt: bytes, timeout: float = 12.0) -> SignedDhtItem | None:
        with self._lock:
            return self._items.get((keys.public_key, salt))

    def stop(self) -> None:
        with self._lock:
            self._items.clear()


def _bootstrap_nodes(raw: str) -> list[tuple[str, int]]:
    nodes: list[tuple[str, int]] = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            host, port = part.rsplit(":", 1)
            nodes.append((host.strip(), int(port)))
        except ValueError:
            continue
    return nodes


class LibtorrentDhtSession(DhtSession):
    """Отдельная сессия libtorrent, чтобы не конфликтовать с torrent swarm."""

    def __init__(
        self,
        settings: Settings,
        log=print,
        *,
        listen_host: str = "0.0.0.0",
        extra_settings: dict | None = None,
    ) -> None:
        import libtorrent as lt

        self._lt = lt
        self._log = log
        # ERR-14: UI-поиск каталога и фоновый публикатор используют одну
        # libtorrent-сессию; без сериализации их pop_alerts() крадут чужие
        # dht_put_alert/dht_mutable_item_alert друг у друга.
        self._lock = threading.RLock()
        self._closed = False
        port = int(getattr(settings, "layer_node_dht_port", 6884))
        bind_host = str(listen_host or "0.0.0.0").strip() or "0.0.0.0"
        bootstraps = _bootstrap_nodes(getattr(settings, "dht_bootstrap_nodes", ""))
        params: dict = {
            "listen_interfaces": f"{bind_host}:{port}",
            "connections_limit": 100,
            "enable_dht": True,
        }
        if extra_settings:
            params.update(dict(extra_settings))
        if bootstraps:
            params["dht_bootstrap_nodes"] = ",".join(
                f"{host}:{p}" for host, p in bootstraps
            )
        self._session = lt.session(params)
        self._session.set_alert_mask(lt.alert_category.dht)
        try:
            self._session.start_dht()
        except (AttributeError, TypeError):
            pass
        for host, p in bootstraps:
            try:
                self._session.add_dht_node((host, p))
            except Exception:
                pass
        self._session.pop_alerts()

    def _drain(self) -> None:
        with self._lock:
            if not self._closed:
                self._session.pop_alerts()

    def add_node(self, host: str, port: int) -> None:
        """Добавить bootstrap-узел DHT после запуска сессии."""
        with self._lock:
            if self._closed:
                return
            try:
                self._session.add_dht_node((str(host), int(port)))
            except Exception:
                pass

    def put(self, keys: DhtKeys, salt: bytes, value: bytes, timeout: float = 5.0) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._drain()
            deadline = time.monotonic() + max(0.0, timeout)
            next_attempt = 0.0
            while time.monotonic() < deadline:
                now = time.monotonic()
                if now >= next_attempt:
                    self._session.dht_put_mutable_item(
                        keys.secret_key, keys.public_key, value, salt
                    )
                    # OPS-15: не чаще одного цикла get+put в 2 с — иначе встроенный
                    # DOS-blocker libtorrent банит общий IP на 300 с и все ответы
                    # исчезают (Ubuntu CI с тремя loopback-сессиями).
                    next_attempt = now + DHT_PUT_RETRY_SECONDS
                for alert in self._session.pop_alerts():
                    if isinstance(alert, self._lt.dht_put_alert):
                        # libtorrent reports one completion alert with the number of
                        # remote nodes that accepted the item. A zero count means
                        # that attempt reached no peers, even though the alert text
                        # starts with "DHT put complete". Keep retrying until the
                        # deadline: on slower loopback networks the first attempt can
                        # finish before the routing table becomes useful. A positive
                        # count is the only honest success signal.
                        if int(getattr(alert, "num_success", 0) or 0) > 0:
                            return True
                if self._closed:
                    return False
                time.sleep(0.05)
            return False

    def get(self, keys: DhtKeys, salt: bytes, timeout: float = 12.0) -> SignedDhtItem | None:
        with self._lock:
            if self._closed:
                return None
            self._drain()
            self._session.dht_get_mutable_item(keys.public_key, salt)
            deadline = time.monotonic() + max(0.0, timeout)
            while time.monotonic() < deadline:
                for alert in self._session.pop_alerts():
                    if isinstance(alert, self._lt.dht_mutable_item_alert):
                        data = bytes(alert.item)
                        if not data:
                            continue
                        seq = int(alert.seq)
                        signature = bytes(alert.signature)
                        return SignedDhtItem(data, seq, signature)
                if self._closed:
                    return None
                time.sleep(0.05)
            return None

    def stop(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._session.stop_dht()
            except (AttributeError, TypeError):
                pass


class DhtLayerDiscovery:
    """Публикация и поиск подписанных объявлений узлов в публичном DHT."""

    def __init__(
        self,
        settings: Settings,
        discovery: LayerDiscovery,
        bus: EventBus,
        *,
        session: DhtSession | None = None,
        publish_interval: float = DHT_REPUBLISH_SECONDS,
        lookup_interval: float = DHT_LOOKUP_SECONDS,
    ) -> None:
        self.settings = settings
        self.discovery = discovery
        self.bus = bus
        self.keys = derive_dht_keys(settings.mesh_secret)
        self.node_keys = derive_node_dht_keys(settings.mesh_secret, discovery.node_id)
        self.publish_interval = publish_interval
        self.lookup_interval = lookup_interval
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._session: DhtSession | None = None
        self._publish: dict[str, bytes] = {}
        self._publish_spec: dict[str, tuple[list[int], int, bool | None]] = {}
        self._catalog: dict[str, dict] = {}
        self._catalog_cache: dict[str, dict] = {}
        self._last_catalog_publish = 0.0
        self._lookups: set[str] = set()
        self._cached: dict[str, tuple[SignedDhtItem, float]] = {}
        self._last_publish = 0.0
        self._last_lookup = 0.0
        self._session_failed = False
        self._stopped = False
        self._external_session = session is not None
        if session is not None:
            self._session = session

    def set_session(self, session: DhtSession) -> None:
        """Подменить транспорт DHT (тесты/офлайн-режим)."""
        with self._lock:
            self._session = session
            self._external_session = True
            self._session_failed = False

    def refresh_keys(self) -> None:
        """Пересчитать DHT-ключи после смены mesh_secret/node_id."""
        with self._lock:
            self.keys = derive_dht_keys(self.settings.mesh_secret)
            self.node_keys = derive_node_dht_keys(
                self.settings.mesh_secret, self.discovery.node_id
            )
            self._cached.clear()

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.settings, "layer_node_dht", True))

    def _ensure_session(self) -> DhtSession | None:
        with self._lock:
            if (
                self._session is None
                and not self._external_session
                and not self._session_failed
                and not self._stopped
            ):
                try:
                    self._session = LibtorrentDhtSession(
                        self.settings,
                        log=lambda msg: self.bus.publish("log", str(msg)),
                    )
                    self.bus.publish("log", "публичный DHT запущен (BEP44)")
                    self._session_failed = False
                except Exception as exc:
                    self.bus.publish(
                        "log", f"публичный DHT недоступен ({exc}); доступна только LAN"
                    )
                    self._session = None
                    self._session_failed = True
            return self._session

    def start(self) -> None:
        if not self.enabled or self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._ensure_session()
        self._thread = threading.Thread(
            target=self._loop, name="torr-ai-dht-discovery", daemon=True
        )
        self._thread.start()

    def watch(self, release_id: str) -> None:
        with self._lock:
            self._lookups.add(release_id)

    def publish(
        self,
        release_id: str,
        layers: list[int],
        port: int,
        tls: bool | None = None,
        *,
        immediate: bool = False,
    ) -> None:
        data = self.discovery.advertisement_bytes(release_id, layers, port, tls)
        with self._lock:
            first = release_id not in self._publish
            self._publish[release_id] = data
            self._publish_spec[release_id] = (sorted(set(layers)), int(port), tls)
            self._lookups.add(release_id)
            if not immediate and first:
                self._last_publish = 0.0
        if immediate:
            self._publish_release(release_id, data, timeout=5.0)

    def _put(
        self,
        release_id: str,
        keys: DhtKeys,
        salt: bytes,
        data: bytes,
        *,
        timeout: float,
        label: str,
        quiet: bool = False,
    ) -> bool:
        session = self._ensure_session()
        if session is None:
            return False
        try:
            if session.put(keys, salt, data, timeout=timeout):
                if not quiet:
                    self.bus.publish(
                        "log", f"DHT: опубликован {label} для {release_id}"
                    )
                return True
        except Exception as exc:
            self.bus.publish("log", f"DHT: ошибка публикации {release_id}: {exc}")
        return False

    def _publish_directory(
        self, release_id: str, layers: list[int], *, timeout: float
    ) -> bool:
        session = self._ensure_session()
        if session is None:
            return False
        salt = directory_salt(release_id)
        self_certified = bool(
            getattr(self.discovery, "require_self_certified", False)
        )
        with _DIRECTORY_LOCK:
            entries: list[dict] = []
            try:
                current = session.get(self.keys, salt, timeout=timeout)
                if current is not None:
                    parsed = verify_directory(
                        self.settings.mesh_secret,
                        self.keys,
                        salt,
                        current,
                        require_self_certified=self_certified,
                    )
                    if parsed is not None:
                        entries = parsed
            except Exception:
                entries = []
            now = int(time.time())
            own = {
                "node_id": self.discovery.node_id,
                "layers": sorted(set(layers)),
                "ts": now,
                "ver": next_directory_version(entries),
                "pubkey": str(
                    getattr(
                        getattr(self.discovery, "observer_key", None),
                        "public_hex",
                        "",
                    )
                    or ""
                ).lower(),
            }
            merged = merge_directory_entries(
                entries, [own], require_self_certified=self_certified
            )
            index = build_directory(
                self.settings.mesh_secret,
                release_id,
                merged,
                version=own["ver"],
                require_self_certified=self_certified,
            )
            shard = build_directory(
                self.settings.mesh_secret,
                release_id,
                [own],
                version=own["ver"],
                require_self_certified=self_certified,
            )
            ok_index = self._put(
                release_id,
                self.keys,
                salt,
                index,
                timeout=timeout,
                label="каталог узлов",
            )
            # Персональная запись каталога переживает перетирание общего индекса.
            ok_shard = self._put(
                release_id,
                self.node_keys,
                salt,
                shard,
                timeout=timeout,
                label="запись узла в каталоге",
            )
            # TRUST-04: append-only запись журнала — не перетирается гонкой
            # публикаций общего индекса; читатель берёт свежайшую по seq.
            try:
                seq = own["ver"]
                journal_salt = directory_journal_salt(
                    release_id, self.discovery.node_id, seq
                )
                self._put(
                    release_id,
                    self.keys,
                    journal_salt,
                    shard,
                    timeout=timeout,
                    label="запись журнала каталога",
                )
            except Exception:
                pass
            ok_slot = False
            if getattr(self.settings, "directory_slots_enabled", False):
                # R28: указатель в одном из слотов. Конкурируют только узлы этого
                # слота, а читатель опрашивает все слоты и собирает шарды.
                slot = directory_slot_for(self.discovery.node_id)
                slot_salt = directory_slot_salt(release_id, slot)
                slot_entries: list[dict] = []
                try:
                    slot_item = session.get(self.keys, slot_salt, timeout=timeout)
                    if slot_item is not None:
                        parsed_slot = verify_directory(
                            self.settings.mesh_secret,
                            self.keys,
                            slot_salt,
                            slot_item,
                            require_self_certified=self_certified,
                        )
                        if parsed_slot is not None:
                            slot_entries = parsed_slot
                except Exception:
                    slot_entries = []
                slot_merged = merge_directory_entries(
                    slot_entries, [own], require_self_certified=self_certified
                )
                slot_merged = sorted(
                    slot_merged,
                    key=lambda e: (int(e["ver"]), int(e["ts"])),
                    reverse=True,
                )[:DIRECTORY_SLOT_LIMIT]
                slot_data = build_directory(
                    self.settings.mesh_secret,
                    release_id,
                    slot_merged,
                    version=own["ver"],
                    require_self_certified=self_certified,
                )
                ok_slot = self._put(
                    release_id,
                    self.keys,
                    slot_salt,
                    slot_data,
                    timeout=timeout,
                    label=f"слот каталога {slot}",
                )
            return ok_index or ok_shard or ok_slot

    # R32: публичный указатель последнего номера ваучера плательщика.
    def publish_credit_checkpoint(
        self, voucher: dict, balance_after: float = 0.0
    ) -> bool:
        if not self.enabled:
            return False
        observer_key = getattr(self.discovery, "observer_key", None)
        if observer_key is None:
            return False
        try:
            public_hex = str(voucher["pubkey"]).strip().lower()
            seq = int(voucher["seq"])
            signature = str(voucher["sig"])
        except (KeyError, TypeError, ValueError):
            return False
        if public_hex != observer_key.public_hex:
            return False
        session = self._ensure_session()
        if session is None:
            return False
        keys = dht_keys_from_signing_key(observer_key.signing_key)
        data = build_credit_checkpoint(
            self.settings.mesh_secret, observer_key.signing_key, seq, balance_after, signature
        )
        payer = node_id_for_pubkey(public_hex)
        return self._put(
            payer,
            keys,
            credit_checkpoint_salt(public_hex),
            data,
            timeout=2.0,
            label=f"чекпоинт кредитов {payer}",
        )

    def get_credit_checkpoint(
        self, public_hex: str, timeout: float = 2.0
    ) -> dict | None:
        if not self.enabled:
            return None
        session = self._ensure_session()
        if session is None:
            return None
        try:
            key_hex = str(public_hex or "").strip().lower()
            keys = DhtKeys(b"", bytes.fromhex(key_hex), b"")
        except (ValueError, TypeError):
            return None
        try:
            item = session.get(
                keys, credit_checkpoint_salt(key_hex), timeout=timeout
            )
        except Exception:
            return None
        return verify_credit_checkpoint(self.settings.mesh_secret, key_hex, item) if item else None

    def _publish_release(
        self, release_id: str, data: bytes, *, timeout: float = 2.0
    ) -> bool:
        salt = dht_salt(release_id)
        with self._lock:
            spec = self._publish_spec.get(release_id)
        layers = spec[0] if spec else []
        ok_node = self._put(
            release_id,
            self.node_keys,
            salt,
            data,
            timeout=timeout,
            label="запись узла",
        )
        # старые клиенты читают одну общую запись на релиз — оставляем совместимость
        ok_legacy = self._put(
            release_id,
            self.keys,
            salt,
            data,
            timeout=timeout,
            label="совместимую запись",
        )
        ok_directory = self._publish_directory(release_id, layers, timeout=timeout)
        if ok_node or ok_legacy or ok_directory:
            with self._lock:
                self._last_publish = time.monotonic()
            return True
        return False

    def unpublish(self, release_id: str) -> None:
        with self._lock:
            self._publish.pop(release_id, None)
            self._publish_spec.pop(release_id, None)

    # ---------- PUB-01: публичный каталог опубликованных релизов ----------
    def publish_catalog(
        self, manifest: dict, *, immediate: bool = False, timeout: float = 2.0
    ) -> bool:
        """Поставить подписанный манифест в очередь публичного каталога DHT."""
        if not self.enabled or not isinstance(manifest, dict):
            return False
        release_id = str(manifest.get("release_id", "") or "").strip()
        if not release_id:
            return False
        try:
            chunks, digest = encode_catalog_manifest(manifest)
        except (TypeError, ValueError) as exc:
            self.bus.publish(
                "log", f"DHT: манифест {release_id} не сериализован в каталог: {exc}"
            )
            return False
        if len(chunks) > CATALOG_MANIFEST_MAX_CHUNKS:
            self.bus.publish(
                "log",
                f"DHT: манифест {release_id} слишком большой для каталога "
                f"({len(chunks)} чанков > {CATALOG_MANIFEST_MAX_CHUNKS})",
            )
            return False
        entry = _catalog_entry(
            {
                "release_id": release_id,
                "name": manifest.get("name", "") or release_id,
                "size": manifest.get("total_size", 0) or 0,
                "layers": len(manifest.get("layers") or []),
                "license": manifest.get("license", ""),
                "infohash": manifest.get("infohash", ""),
                "publisher": manifest.get("publisher", ""),
                "signer": manifest.get("signer", ""),
                "chunks": len(chunks),
                "manifest_sha256": digest,
                "ts": int(time.time()),
            }
        )
        if entry is None:
            return False
        with self._lock:
            self._catalog[release_id] = {
                "entry": entry,
                "chunks": chunks,
                "digest": digest,
            }
            self._last_catalog_publish = 0.0
        if immediate:
            return self._publish_catalog_entry(release_id, timeout=timeout)
        return True

    def flush_catalog(self, *, timeout: float = 2.0) -> bool:
        """Немедленно опубликовать все поставленные в очередь релизы."""
        if not self.enabled:
            return False
        with self._lock:
            release_ids = list(self._catalog)
        if not release_ids:
            return False
        ok = True
        for release_id in release_ids:
            if not self._publish_catalog_entry(release_id, timeout=timeout):
                ok = False
        with self._lock:
            self._last_catalog_publish = time.monotonic()
        return ok

    def _publish_catalog_entry(self, release_id: str, *, timeout: float = 2.0) -> bool:
        with self._lock:
            record = self._catalog.get(release_id)
            if record is None:
                return False
            entry = dict(record["entry"])
            chunks = list(record["chunks"])
            digest = str(record["digest"])
        session = self._ensure_session()
        if session is None:
            return False
        for index, chunk in enumerate(chunks):
            data = build_catalog_manifest_chunk(
                self.settings.mesh_secret,
                release_id,
                index,
                len(chunks),
                digest,
                chunk,
            )
            if not self._put(
                release_id,
                self.keys,
                catalog_manifest_salt(release_id, index),
                data,
                timeout=timeout,
                label=f"манифест каталога {index + 1}/{len(chunks)}",
                quiet=True,
            ):
                self.bus.publish(
                    "log",
                    f"DHT: не опубликован чанк манифеста каталога "
                    f"{index + 1}/{len(chunks)} для {release_id}",
                )
                return False
        slot = catalog_slot_for(release_id)
        salt = catalog_slot_salt(slot)
        with _DIRECTORY_LOCK:
            existing: list[dict] = []
            try:
                current = session.get(self.keys, salt, timeout=timeout)
                if current is not None:
                    parsed = verify_catalog_slot(
                        self.settings.mesh_secret, self.keys, slot, current
                    )
                    if parsed is not None:
                        existing = parsed
            except Exception:
                existing = []
            entry["ts"] = int(time.time())
            merged = merge_catalog_entries(existing, [entry])
            kept, data = fit_catalog_slot(
                self.settings.mesh_secret, slot, merged, release_id
            )
            if not kept:
                self.bus.publish(
                    "log", f"DHT: каталог релизов: запись {release_id} не помещается в слот"
                )
                return False
            own = next(
                (item for item in kept if item["release_id"] == release_id), None
            )
            if own is not None:
                with self._lock:
                    if release_id in self._catalog:
                        self._catalog[release_id]["entry"] = dict(own)
            return self._put(
                release_id,
                self.keys,
                salt,
                data,
                timeout=timeout,
                label="каталог релизов",
            )

    def search_catalog(
        self,
        *,
        timeout: float = 2.0,
        cancel: Callable[[], bool] | None = None,
    ) -> list[dict]:
        """Опросить все слоты публичного каталога и вернуть свежие релизы."""
        if not self.enabled:
            return []
        if cancel is not None and cancel():
            return []
        session = self._ensure_session()
        if session is None:
            return []
        found: list[dict] = []
        for slot in range(CATALOG_SLOTS):
            if cancel is not None and cancel():
                return []
            salt = catalog_slot_salt(slot)
            try:
                item = session.get(self.keys, salt, timeout=timeout)
            except Exception:
                item = None
            if item is None:
                continue
            parsed = verify_catalog_slot(
                self.settings.mesh_secret, self.keys, slot, item
            )
            if parsed is None:
                self.bus.publish(
                    "log", f"DHT: отклонена подмена каталога релизов (слот {slot})"
                )
                continue
            found.extend(parsed)
        if cancel is not None and cancel():
            return []
        merged = merge_catalog_entries(found)
        with self._lock:
            self._catalog_cache = {entry["release_id"]: entry for entry in merged}
        return merged

    def fetch_catalog_manifest(
        self,
        release_id: str,
        *,
        entry: dict | None = None,
        timeout: float = 2.0,
    ) -> dict | None:
        """Собрать сжатый подписанный манифест релиза из чанков DHT."""
        if not self.enabled:
            return None
        release_id = str(release_id or "").strip()
        if not release_id:
            return None
        meta = entry
        if meta is None:
            with self._lock:
                meta = self._catalog_cache.get(release_id)
        if meta is None:
            for candidate in self.search_catalog(timeout=timeout):
                if candidate["release_id"] == release_id:
                    meta = candidate
                    break
        if meta is None:
            return None
        total = int(meta.get("chunks", 0) or 0)
        digest = str(meta.get("manifest_sha256", "") or "")
        if total <= 0 or total > CATALOG_MANIFEST_MAX_CHUNKS or len(digest) != 64:
            return None
        session = self._ensure_session()
        if session is None:
            return None
        parts: list[bytes] = []
        for index in range(total):
            salt = catalog_manifest_salt(release_id, index)
            try:
                item = session.get(self.keys, salt, timeout=timeout)
            except Exception:
                item = None
            chunk = (
                verify_catalog_manifest_chunk(
                    self.settings.mesh_secret,
                    release_id,
                    index,
                    total,
                    digest,
                    item,
                    self.keys,
                    salt,
                )
                if item is not None
                else None
            )
            if chunk is None:
                self.bus.publish(
                    "log",
                    f"DHT: не получен чанк манифеста {index + 1}/{total} для {release_id}",
                )
                return None
            parts.append(chunk)
        compressed = b"".join(parts)
        if hashlib.sha256(compressed).hexdigest() != digest:
            self.bus.publish(
                "log", f"DHT: SHA-256 манифеста каталога не совпал для {release_id}"
            )
            return None
        try:
            raw = gzip.decompress(compressed)
            manifest = json.loads(raw)
        except (OSError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(manifest, dict):
            return None
        if str(manifest.get("release_id", "")) != release_id:
            return None
        return manifest

    def lookup(
        self, release_id: str, layer_index: int | None = None, *, timeout: float = 3.0
    ) -> list[LayerNodeInfo]:
        session = self._ensure_session()
        if session is None:
            return []
        directory_key = directory_salt(release_id)
        legacy_key = dht_salt(release_id)
        try:
            root = session.get(self.keys, directory_key, timeout=timeout)
            root_salt = directory_key
            if root is None:
                root = session.get(self.keys, legacy_key, timeout=timeout)
                root_salt = legacy_key
            if root is None and not getattr(self.settings, "directory_slots_enabled", False):
                return []
            entries: list[dict] = []
            if root is not None:
                try:
                    probe = json.loads(root.value) if root.value else {}
                except (ValueError, TypeError):
                    probe = {}
                if probe.get("v") in (1, 2) and "nodes" in probe:
                    entries = verify_directory(
                        self.settings.mesh_secret,
                        self.keys,
                        root_salt,
                        root,
                        require_self_certified=bool(
                            getattr(self.discovery, "require_self_certified", False)
                        ),
                    )
                    if entries is None:
                        self.bus.publish(
                            "log", f"DHT: отклонена подмена каталога {release_id}"
                        )
                        return []
                    with self._lock:
                        self._cached[release_id] = (root, time.monotonic())
                else:
                    # Старая запись на релиз: вместе со слотами читаем и её.
                    legacy_info = self._lookup_legacy(
                        root, root_salt, release_id, layer_index
                    )
                    if not getattr(self.settings, "directory_slots_enabled", False):
                        return legacy_info
                    entries = [
                        {
                            "node_id": info.node_id,
                            "layers": sorted(info.layers),
                            "ts": int(time.time()),
                            "ver": 1,
                            "pubkey": info.pubkey,
                        }
                        for info in legacy_info
                    ]
            if getattr(self.settings, "directory_slots_enabled", False):
                entries = self._merge_slots(entries, release_id, timeout)
            entries = self._merge_shards(entries, release_id, timeout)
            entries = self._merge_journal(entries, release_id, timeout)
            return self._lookup_directory(
                entries, legacy_key, release_id, layer_index, timeout
            )
        except Exception as exc:
            self.bus.publish("log", f"DHT: ошибка поиска {release_id}: {exc}")
            return []

    def _lookup_legacy(
        self,
        item: SignedDhtItem,
        salt: bytes,
        release_id: str,
        layer_index: int | None,
    ) -> list[LayerNodeInfo]:
        if not verify_signed_item(self.keys, salt, item):
            self.bus.publish("log", f"DHT: отклонена подмена записи {release_id}")
            return []
        with self._lock:
            self._cached[release_id] = (item, time.monotonic())
        info = self.discovery.announce(
            item.value,
            max_age=DHT_ITEM_TTL_SECONDS,
            ttl=DHT_ITEM_TTL_SECONDS,
            source="dht",
        )
        if not info or (layer_index is not None and layer_index not in info.layers):
            return []
        return [info]

    def _merge_slots(
        self, entries: list[dict], release_id: str, timeout: float
    ) -> list[dict]:
        """R28: собрать узлы из всех слотов указателей каталога."""
        session = self._ensure_session()
        if session is None:
            return entries
        self_certified = bool(getattr(self.discovery, "require_self_certified", False))
        extra: list[dict] = []
        for slot in range(DIRECTORY_SLOTS):
            salt = directory_slot_salt(release_id, slot)
            try:
                item = session.get(self.keys, salt, timeout=timeout)
            except Exception:
                continue
            if item is None:
                continue
            parsed = verify_directory(
                self.settings.mesh_secret,
                self.keys,
                salt,
                item,
                require_self_certified=self_certified,
            )
            if parsed:
                extra.extend(parsed)
        return merge_directory_entries(entries, extra, require_self_certified=self_certified)

    def _merge_journal(
        self, entries: list[dict], release_id: str, timeout: float
    ) -> list[dict]:
        """TRUST-04: union append-only журнала по известным узлам (seq из ver)."""
        session = self._ensure_session()
        if session is None:
            return entries
        self_certified = bool(getattr(self.discovery, "require_self_certified", False))
        known_ids = {entry["node_id"] for entry in entries}
        try:
            known_ids.update(info.node_id for info in self.discovery.nodes(release_id))
        except Exception:
            pass
        freshest: dict[str, dict] = {}
        for node_id in sorted(known_ids):
            keys = derive_node_dht_keys(self.settings.mesh_secret, node_id)
            best: dict | None = None
            for seq in range(DIRECTORY_JOURNAL_LIMIT, 0, -1):
                salt = directory_journal_salt(release_id, node_id, seq)
                try:
                    item = session.get(keys, salt, timeout=timeout)
                except Exception:
                    item = None
                if item is None:
                    continue
                parsed = verify_directory(
                    self.settings.mesh_secret,
                    keys,
                    salt,
                    item,
                    require_self_certified=self_certified,
                )
                if not parsed:
                    continue
                candidate = next(
                    (e for e in parsed if e.get("node_id") == node_id), None
                )
                if candidate is not None:
                    best = candidate
                    break
            if best is not None:
                freshest[node_id] = best
        if not freshest:
            return entries
        # Журнал моложе индекса по определению (seq = ver публикации):
        # мержим с приоритетом журнальных записей через ver/ts порядок.
        return merge_directory_entries(
            list(freshest.values()) + entries, require_self_certified=self_certified
        )

    def _merge_shards(
        self, entries: list[dict], release_id: str, timeout: float
    ) -> list[dict]:
        """Добавить узлы из персональных записей каталога, даже если индекс устарел."""
        session = self._ensure_session()
        if session is None:
            return entries
        known_ids = {entry["node_id"] for entry in entries}
        try:
            known_ids.update(info.node_id for info in self.discovery.nodes(release_id))
        except Exception:
            pass
        salt = directory_salt(release_id)
        self_certified = bool(getattr(self.discovery, "require_self_certified", False))
        extra: list[dict] = []
        for node_id in sorted(known_ids):
            keys = derive_node_dht_keys(self.settings.mesh_secret, node_id)
            try:
                item = session.get(keys, salt, timeout=timeout)
            except Exception:
                continue
            if item is None:
                continue
            shard = verify_directory(
                self.settings.mesh_secret,
                keys,
                salt,
                item,
                require_self_certified=self_certified,
            )
            if shard:
                extra.extend(shard)
        return merge_directory_entries(
            entries, extra, require_self_certified=self_certified
        )

    def _lookup_directory(
        self,
        entries: list[dict],
        node_salt: bytes,
        release_id: str,
        layer_index: int | None,
        timeout: float,
    ) -> list[LayerNodeInfo]:
        session = self._ensure_session()
        if session is None:
            return []
        results: list[LayerNodeInfo] = []
        for entry in entries:
            node_id = entry["node_id"]
            if layer_index is not None and layer_index not in entry["layers"]:
                continue
            keys = derive_node_dht_keys(self.settings.mesh_secret, node_id)
            try:
                item = session.get(keys, node_salt, timeout=timeout)
            except Exception:
                item = None
            if item is None or not verify_signed_item(keys, node_salt, item):
                self.bus.publish(
                    "log", f"DHT: отклонена запись узла {node_id[:8]} для {release_id}"
                )
                continue
            with self._lock:
                self._cached[f"{release_id}/{node_id}"] = (item, time.monotonic())
            info = self.discovery.announce(
                item.value,
                max_age=DHT_ITEM_TTL_SECONDS,
                ttl=DHT_ITEM_TTL_SECONDS,
                source="dht",
            )
            listed_key = str(entry.get("pubkey", "") or "").strip().lower()
            if info and listed_key and listed_key != info.pubkey:
                self.bus.publish(
                    "log",
                    f"DHT: ключ узла {node_id[:8]} не совпадает с каталогом для {release_id}",
                )
                continue
            if info and (layer_index is None or layer_index in info.layers):
                results.append(info)
        return results

    def cached_item(self, release_id: str) -> SignedDhtItem | None:
        with self._lock:
            cached = self._cached.get(release_id)
            return cached[0] if cached else None

    def _loop(self) -> None:
        while not self._stop.wait(1.0):
            if not self.enabled:
                continue
            now = time.monotonic()
            with self._lock:
                publish = dict(self._publish)
                lookups = set(self._lookups) | set(publish)
                do_publish = now - self._last_publish >= self.publish_interval
                do_lookup = now - self._last_lookup >= self.lookup_interval
                do_catalog = (
                    bool(self._catalog)
                    and now - self._last_catalog_publish >= self.publish_interval
                )
            if do_publish and publish:
                for release_id in publish:
                    with self._lock:
                        spec = self._publish_spec.get(release_id)
                    if spec is None:
                        continue
                    data = self.discovery.advertisement_bytes(release_id, *spec)
                    with self._lock:
                        self._publish[release_id] = data
                    self._publish_release(release_id, data, timeout=2.0)
            if do_catalog:
                self.flush_catalog(timeout=2.0)
            if do_lookup and lookups:
                for release_id in lookups:
                    self.lookup(release_id, timeout=2.0)
                self._last_lookup = now

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._stopped = True
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._session is not None and not self._external_session:
            try:
                self._session.stop()
            except Exception:
                pass
            self._session = None


def select_dht_host(settings: Settings) -> str:
    """Явный host имеет приоритет, иначе определяется локальный IP."""
    return (getattr(settings, "layer_node_host", "") or LayerDiscovery.local_ip()).strip()
