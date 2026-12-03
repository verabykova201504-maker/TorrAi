"""Репутация узлов, учёт кредитов и подписанные gossip-аттестации (R8/R12/R16).

Кредиты остаются локальной бухгалтерией: раздача слоёв приносит кредиты,
потребление удалённых слоёв их списывает. Репутация же может переноситься между
машинами: узел подписывает свои наблюдения о других узлах либо независимым
локальным Ed25519-ключом (``observer_key.py``), либо — для совместимости —
ключом, выведенным из ``mesh_secret`` и ``node_id``. Получатель проверяет
подпись, свежесть и отсутствие самоаттестации, хранит только последнюю запись
от каждого наблюдателя и учитывает её с ограниченным весом. Политика
``AttestationTrust`` закрепляет известных наблюдателей, проверяет их pubkey,
ведёт бан-лист и ограничивает число влияющих источников. Это gossip, а не
консенсус.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass

from ..core.models import Settings
from ..swarm.discovery import LayerNodeInfo
from .credits import (
    CreditSpendReceipt,
    CreditVoucher,
    parse_credit_spend_receipt,
    verify_credit_spend_receipt,
    verify_credit_voucher,
)
from .observer_key import ObserverKey, is_public_hex, node_id_for_pubkey

try:
    from nacl.exceptions import BadSignatureError
    from nacl.signing import SigningKey, VerifyKey

    HAS_NACL = True
except ImportError:  # pragma: no cover
    HAS_NACL = False
    SigningKey = VerifyKey = None  # type: ignore
    BadSignatureError = Exception  # type: ignore

_BASE_REPUTATION = 3
_MIN_REPUTATION = -5
_MAX_REPUTATION = 10
_SERVED_BONUS_BYTES = 10 * 1024 * 1024
_ATTESTATION_TTL_SECONDS = 600.0
_ATTESTATION_FUTURE_SECONDS = 30.0
_ATTESTATION_MAX_COUNT = 100_000
_ATTESTATION_MAX_BYTES = 1024 * 1024 * 1024
_ATTESTATION_MAX_ADJUSTMENT = 3
_RECEIPT_TTL_SECONDS = 3600.0
_RECEIPT_KIND = "torr-ai-service-v1"


def node_key(address: str) -> str:
    return LayerNodeInfo.host_of(address).rstrip("/")


@dataclass(frozen=True)
class AttestationTrust:
    """R12: политика доверия к чужим подписанным наблюдениям.

    ``pinned`` — учитываются только закреплённые наблюдатели (fail-closed),
    ``secret`` — старая модель «любой с секретом сети», ``off`` — игнорировать
    все чужие наблюдения. Бан-лист действует во всех режимах.
    """

    mode: str = "secret"
    trusted_observers: tuple[str, ...] = ()
    blocked_observers: tuple[str, ...] = ()
    pinned_observer_keys: tuple[str, ...] = ()
    max_observers: int = 8
    quorum: int = 0  # 0 = ограниченная сумма; N = минимум голосов согласного большинства
    require_voter: bool = False  # R20: учитывать только прошедших challenge наблюдателей
    voter_ttl_seconds: float = 3600.0
    pow_bits: int = 0  # R24: требуемая сложность PoW за подтверждение наблюдателя
    require_release: bool = False  # R21: голос должен быть привязан к релизу/слою
    allowed_releases: tuple[str, ...] = ()  # пусто = любой известный подписанный релиз
    require_dht_source: bool = False  # R22: только известный узел из каталога релиза
    # R23: минимум отданных/полученных байт именно для этого релиза/слоя.
    min_release_service_mb: float = 0.0
    # R29: обязать переносимую подписанную квитанцию о раздаче вместо
    # локального доказательства в SQLite проверяющего узла.
    require_service_receipt: bool = False
    # R30: при R26 ключ может быть принят без ручного пинка, если node_id
    # самосертифицирован как SHA-256(pubkey).
    require_self_certified: bool = False

    @classmethod
    def from_settings(cls, settings: Settings | None) -> "AttestationTrust":
        if settings is None:
            return cls()
        mode = str(getattr(settings, "attestation_trust_mode", "secret") or "secret").lower()
        if mode not in ("pinned", "secret", "off"):
            mode = "secret"
        try:
            maximum = int(getattr(settings, "attestation_max_observers", 8))
        except (TypeError, ValueError, OverflowError):
            maximum = 8
        try:
            quorum = int(getattr(settings, "attestation_quorum", 0))
        except (TypeError, ValueError, OverflowError):
            quorum = 0
        try:
            ttl_minutes = int(getattr(settings, "observer_challenge_ttl_minutes", 60))
        except (TypeError, ValueError, OverflowError):
            ttl_minutes = 60
        try:
            pow_bits = max(0, min(16, int(getattr(settings, "sybil_pow_bits", 0))))
        except (TypeError, ValueError, OverflowError):
            pow_bits = 0
        try:
            release_service_mb = max(
                0.0, float(getattr(settings, "attestation_min_release_service_mb", 0.0))
            )
        except (TypeError, ValueError, OverflowError):
            release_service_mb = 0.0
        return cls(
            mode=mode,
            trusted_observers=tuple(getattr(settings, "trusted_observers", []) or []),
            blocked_observers=tuple(getattr(settings, "blocked_observers", []) or []),
            pinned_observer_keys=tuple(getattr(settings, "pinned_observer_keys", []) or []),
            max_observers=max(0, maximum),
            quorum=max(0, quorum),
            require_voter=bool(getattr(settings, "sybil_guard_enabled", True)),
            voter_ttl_seconds=max(30.0, ttl_minutes * 60.0),
            pow_bits=pow_bits,
            # R23 без R21-привязки означал бы отбросить все голоса с пустым release_id.
            require_release=(
                bool(getattr(settings, "attestation_require_release", False))
                or release_service_mb > 0
                or bool(getattr(settings, "attestation_require_service_receipt", False))
            ),
            allowed_releases=tuple(
                getattr(settings, "attestation_allowed_releases", []) or []
            ),
            require_dht_source=bool(
                getattr(settings, "attestation_require_dht_source", False)
            ),
            min_release_service_mb=release_service_mb,
            require_service_receipt=bool(
                getattr(settings, "attestation_require_service_receipt", False)
            ),
            require_self_certified=bool(
                getattr(settings, "require_self_certified_node_ids", False)
            ),
        )

    @staticmethod
    def _identities(values: tuple[str, ...] | list[str]) -> frozenset[str]:
        result: set[str] = set()
        for value in values:
            text = str(value).strip()
            if not text:
                continue
            result.add(text)
            result.add(node_key(text))
        return frozenset(result)

    @staticmethod
    def _ids(observer: str, node_id: str = "") -> frozenset[str]:
        result = {observer, node_key(observer)}
        if node_id:
            result.update({node_id, node_key(node_id)})
        return frozenset(result)

    def allows(self, observer: str, node_id: str = "") -> bool:
        if self.mode == "off":
            return False
        identities = self._ids(observer, node_id)
        if identities & self._identities(self.blocked_observers):
            return False
        if self.mode == "pinned":
            return bool(identities & self._identities(self.trusted_observers))
        return True

    def key_allowed(
        self, observer: str, public_hex: str, *, require_pin: bool = False
    ) -> bool:
        """Проверить HEX-ключ наблюдателя.

        ``require_pin=True`` используется для независимых ключей: без явного
        ``observer=HEX`` они не принимаются ни в одном режиме.
        """
        relevant: list[str] = []
        identities = self._ids(observer)
        for raw in self.pinned_observer_keys:
            text = str(raw).strip()
            if not text:
                continue
            if "=" in text:
                name, key = text.split("=", 1)
            else:
                name, key = "*", text
            key = key.strip().lower()
            if len(key) != 64:
                continue
            if name.strip() in identities or name.strip() == "*":
                relevant.append(key)
        if not relevant:
            return not require_pin
        return public_hex.lower() in relevant

    def observer_key_allowed(
        self,
        observer: str,
        public_hex: str,
        *,
        require_pin: bool = False,
        self_certified: bool = False,
    ) -> bool:
        """R30: самосертифицированный `node_id` заменяет ручной HEX-пин."""
        if (
            self_certified
            and self.require_self_certified
            and is_public_hex(public_hex)
            and node_id_for_pubkey(public_hex) == str(observer).strip()
        ):
            return True
        return self.key_allowed(observer, public_hex, require_pin=require_pin)


@dataclass
class ReputationRecord:
    key: str
    node_id: str = ""
    address: str = ""
    successes: int = 0
    failures: int = 0
    bytes_served: int = 0
    bytes_fetched: int = 0
    credits_earned: float = 0.0
    credits_spent: float = 0.0
    latency_ms: float = 0.0
    last_seen: float = 0.0
    last_failure: str = ""

    @property
    def score(self) -> int:
        raw = (
            _BASE_REPUTATION
            + self.successes
            - 2 * self.failures
            + min(5, self.bytes_served // _SERVED_BONUS_BYTES)
        )
        return max(_MIN_REPUTATION, min(_MAX_REPUTATION, int(raw)))


def _canonical(payload: dict) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _bounded_int(value, maximum: int = _ATTESTATION_MAX_COUNT) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return -1
    if number < 0 or number > maximum:
        return -1
    return number


@dataclass
class ServiceReceipt:
    """R29: подписанная квитанция получателя о раздаче слоя узлом ``target``.

    Подпись ставит наблюдатель ``observer``, получивший байты. Такая квитанция
    переносится вместе с gossip-голосом и проверяется любым узлом, который
    закрепил ключ наблюдателя, без доступа к локальной SQLite проверяющего.
    """

    observer: str
    target: str
    bytes_served: int
    ts: int
    nonce: str
    pubkey: str = ""
    key_source: str = "independent"
    release_id: str = ""
    layer_index: int = -1
    layer_sha256: str = ""
    sig: str = ""

    @property
    def payload(self) -> dict:
        return {
            "kind": _RECEIPT_KIND,
            "observer": str(self.observer),
            "target": str(self.target),
            "bytes_served": max(0, int(self.bytes_served)),
            "ts": int(self.ts),
            "nonce": str(self.nonce),
            "pubkey": str(self.pubkey or "").strip().lower(),
            "key_source": str(self.key_source or "independent"),
            "release_id": str(self.release_id),
            "layer_index": int(self.layer_index),
            "layer_sha256": str(self.layer_sha256 or "").lower(),
        }

    def to_dict(self) -> dict:
        result = self.payload
        result["sig"] = self.sig
        return result


def _normalize_receipt(value) -> str:
    """Канонический JSON квитанции для подписи и хранения в attestation."""
    if not value:
        return ""
    if isinstance(value, ServiceReceipt):
        data = value.to_dict()
    elif isinstance(value, dict):
        data = value
    else:
        try:
            data = json.loads(str(value))
        except (TypeError, ValueError):
            return ""
    if not isinstance(data, dict):
        return ""
    return _canonical(data).decode("utf-8")


@dataclass
class ReputationAttestation:
    """Одно подписанное наблюдение наблюдателя ``observer`` о узле ``target``."""

    observer: str
    target: str
    node_id: str = ""
    successes: int = 0
    failures: int = 0
    bytes_served: int = 0
    latency_ms: float = 0.0
    ts: float = 0.0
    nonce: str = ""
    sig: str = ""
    pubkey: str = ""  # независимый ключ наблюдателя; пусто = legacy из mesh_secret
    release_id: str = ""  # R21: голос привязан к подписанному релизу
    layer_index: int = -1
    layer_sha256: str = ""
    service_receipt: str = ""  # R29: канонический JSON подписанной квитанции
    receipt_bytes: int = 0  # R29: байты из проверенной квитанции

    @property
    def payload(self) -> dict:
        result = {
            "observer": self.observer,
            "target": self.target,
            "node_id": self.node_id,
            "successes": self.successes,
            "failures": self.failures,
            "bytes_served": self.bytes_served,
            "latency_ms": self.latency_ms,
            "ts": self.ts,
            "nonce": self.nonce,
        }
        # ``pubkey`` входит в подпись только для новых аттестаций: старые
        # подписанные payload-ы обязаны остаться совместимыми.
        if self.pubkey:
            result["pubkey"] = self.pubkey.lower()
        if self.release_id:
            result["release_id"] = self.release_id
            result["layer_index"] = int(self.layer_index)
            result["layer_sha256"] = self.layer_sha256.lower()
        if self.service_receipt:
            # R29: квитанция входит в подпись, её нельзя подменить при пересылке.
            result["service_receipt"] = self.service_receipt
        return result

    def to_dict(self) -> dict:
        result = self.payload
        result["sig"] = self.sig
        result["pubkey"] = self.pubkey.lower()
        result["release_id"] = self.release_id
        result["layer_index"] = int(self.layer_index)
        result["layer_sha256"] = self.layer_sha256.lower()
        result["service_receipt"] = self.service_receipt
        return result


def attestation_signing_key(mesh_secret: str, observer: str) -> SigningKey:
    """Детерминированный Ed25519-ключ наблюдателя из секрета сети и node_id."""
    if not HAS_NACL:
        raise RuntimeError("PyNaCl нужен для подписанных аттестаций репутации")
    seed = hashlib.sha256(
        f"torr-ai-rep-v1:{mesh_secret}:{observer}".encode("utf-8")
    ).digest()
    return SigningKey(seed)


def attestation_public_hex(mesh_secret: str, observer: str) -> str:
    return bytes(attestation_signing_key(mesh_secret, observer).verify_key).hex()


def make_service_receipt(
    mesh_secret: str,
    observer: str,
    target: str,
    *,
    bytes_served: int,
    release_id: str,
    layer_index: int,
    layer_sha256: str,
    signing_key=None,
    pubkey: str = "",
    ts: float | None = None,
    nonce: str = "",
) -> ServiceReceipt:
    """R29: подписать квитанцию о получении байтов от ``target``.

    ``observer`` — получатель и будущий голосующий наблюдатель; ``target`` —
    раздавший узел. Без ``signing_key`` используется legacy-ключ из mesh_secret.
    """
    release = str(release_id or "").strip()
    sha = str(layer_sha256 or "").strip().lower()
    try:
        index = int(layer_index)
    except (TypeError, ValueError, OverflowError):
        index = -1
    if not release or index < 0 or not is_public_hex(sha):
        raise ValueError("квитанция требует релиз, слой и SHA-256 слоя")
    payload = {
        "kind": _RECEIPT_KIND,
        "observer": str(observer or "").strip(),
        "target": str(target or "").strip(),
        "bytes_served": max(0, int(bytes_served)),
        "ts": int(time.time() if ts is None else ts),
        "nonce": str(nonce or uuid.uuid4().hex),
        "pubkey": "",
        "key_source": "independent",
        "release_id": release,
        "layer_index": index,
        "layer_sha256": sha,
    }
    if not payload["observer"] or not payload["target"]:
        raise ValueError("observer и target обязательны для квитанции")
    if signing_key is None:
        payload["key_source"] = "derived"
        payload["pubkey"] = attestation_public_hex(mesh_secret, payload["observer"])
        key = attestation_signing_key(mesh_secret, payload["observer"])
    else:
        derived = bytes(signing_key.verify_key).hex()
        chosen = str(pubkey or derived).strip().lower()
        if not is_public_hex(chosen) or chosen != derived:
            raise ValueError("pubkey не совпадает с ключом подписанта квитанции")
        payload["pubkey"] = chosen
        key = signing_key
    signature = key.sign(_canonical(payload)).signature
    return ServiceReceipt(
        observer=payload["observer"],
        target=payload["target"],
        bytes_served=payload["bytes_served"],
        ts=payload["ts"],
        nonce=payload["nonce"],
        pubkey=payload["pubkey"],
        key_source=payload["key_source"],
        release_id=release,
        layer_index=index,
        layer_sha256=sha,
        sig=base64.b64encode(signature).decode("ascii"),
    )


def verify_service_receipt(
    value: ServiceReceipt | dict | str,
    mesh_secret: str,
    *,
    trust: AttestationTrust | None = None,
    proof_checker=None,
    local_node_id: str = "",
    local_addresses: tuple[str, ...] | list[str] = (),
    now: float | None = None,
    ttl: float = _RECEIPT_TTL_SECONDS,
    expected_observer: str = "",
    expected_target: str = "",
    expected_release: str = "",
    expected_layer: int = -1,
    expected_sha: str = "",
) -> ServiceReceipt | None:
    """Проверить R29-квитанцию и её привязку к голосу/слою."""
    if not HAS_NACL or not mesh_secret:
        return None
    if isinstance(value, ServiceReceipt):
        data = value.to_dict()
    elif isinstance(value, dict):
        data = value
    else:
        try:
            data = json.loads(str(value))
        except (TypeError, ValueError):
            return None
    if not isinstance(data, dict) or str(data.get("kind", "")) != _RECEIPT_KIND:
        return None
    observer = str(data.get("observer", "") or "").strip()
    target = str(data.get("target", "") or "").strip()
    if not observer or not target or len(observer) > 200 or len(target) > 200:
        return None
    local_keys = {node_key(str(item)) for item in local_addresses if item}
    if (
        observer == target
        or observer == local_node_id
        or target in local_keys
        or (local_node_id and target == local_node_id)
    ):
        return None
    bytes_served = _bounded_int(data.get("bytes_served"), _ATTESTATION_MAX_BYTES)
    if bytes_served <= 0:
        return None
    nonce = str(data.get("nonce", "") or "")
    if not nonce or len(nonce) > 200:
        return None
    try:
        timestamp = int(float(data.get("ts", 0.0)))
    except (TypeError, ValueError, OverflowError):
        return None
    current = time.time() if now is None else now
    if abs(current - timestamp) > ttl or timestamp - current > _ATTESTATION_FUTURE_SECONDS:
        return None
    release = str(data.get("release_id", "") or "").strip()
    sha = str(data.get("layer_sha256", "") or "").strip().lower()
    try:
        index = int(data.get("layer_index", -1))
    except (TypeError, ValueError, OverflowError):
        return None
    if not release or index < 0 or not is_public_hex(sha):
        return None
    if trust is not None:
        if not trust.allows(observer, target):
            return None
        if trust.allowed_releases and release not in trust.allowed_releases:
            return None
    if proof_checker is None:
        return None
    try:
        expected_sha_from_manifest = str(
            proof_checker(release, index) or ""
        ).strip().lower()
    except Exception:
        expected_sha_from_manifest = ""
    if not expected_sha_from_manifest or not hmac.compare_digest(
        expected_sha_from_manifest, sha
    ):
        return None
    if (
        (expected_observer and observer != expected_observer)
        or (expected_target and target != expected_target)
        or (expected_release and release != expected_release)
        or (expected_layer >= 0 and index != expected_layer)
        or (expected_sha and not hmac.compare_digest(expected_sha, sha))
    ):
        return None

    pubkey = str(data.get("pubkey", "") or "").strip().lower()
    key_source = str(data.get("key_source", "") or "independent").strip().lower()
    payload = {
        "kind": _RECEIPT_KIND,
        "observer": observer,
        "target": target,
        "bytes_served": bytes_served,
        "ts": timestamp,
        "nonce": nonce,
        "pubkey": pubkey,
        "key_source": key_source,
        "release_id": release,
        "layer_index": index,
        "layer_sha256": sha,
    }
    signature = str(data.get("sig", "") or "")
    if key_source == "independent":
        if not is_public_hex(pubkey) or trust is None:
            return None
        if not trust.observer_key_allowed(
            observer,
            pubkey,
            require_pin=True,
            self_certified=str(data.get("key_source", "")) == "independent",
        ):
            return None
        if not ObserverKey.verify(pubkey, _canonical(payload), signature):
            return None
    elif key_source == "derived":
        derived = attestation_public_hex(mesh_secret, observer)
        if not hmac.compare_digest(pubkey, derived):
            return None
        if trust is not None and not trust.key_allowed(observer, pubkey):
            return None
        try:
            VerifyKey(bytes(attestation_signing_key(mesh_secret, observer).verify_key)).verify(
                _canonical(payload), base64.b64decode(signature, validate=True)
            )
        except (BadSignatureError, ValueError, TypeError):
            return None
    else:
        return None
    return ServiceReceipt(
        observer=observer,
        target=target,
        bytes_served=bytes_served,
        ts=timestamp,
        nonce=nonce,
        pubkey=pubkey,
        key_source=key_source,
        release_id=release,
        layer_index=index,
        layer_sha256=sha,
        sig=signature,
    )


def make_attestation(
    mesh_secret: str,
    observer: str,
    target: str,
    *,
    node_id: str = "",
    successes: int = 0,
    failures: int = 0,
    bytes_served: int = 0,
    latency_ms: float = 0.0,
    ts: float | None = None,
    nonce: str = "",
    signing_key=None,
    pubkey: str = "",
    release_id: str = "",
    layer_index: int = -1,
    layer_sha256: str = "",
    service_receipt: ServiceReceipt | dict | str = "",
) -> ReputationAttestation:
    """Подписать наблюдение; ``target`` — обычно ``node_key(address)``.

    С ``signing_key`` (независимый ключ наблюдателя) pubkey включается в
    подписанный payload. Без него сохраняется legacy-подпись из ``mesh_secret``.
    """
    payload = {
        "observer": str(observer),
        "target": str(target),
        "node_id": str(node_id),
        "successes": max(0, int(successes)),
        "failures": max(0, int(failures)),
        "bytes_served": max(0, int(bytes_served)),
        "latency_ms": round(max(0.0, float(latency_ms)), 3),
        "ts": int(time.time() if ts is None else ts),
        "nonce": str(nonce or uuid.uuid4().hex),
    }
    if release_id:
        payload["release_id"] = str(release_id)
        payload["layer_index"] = int(layer_index)
        payload["layer_sha256"] = str(layer_sha256 or "").strip().lower()
    receipt_json = _normalize_receipt(service_receipt)
    if receipt_json:
        payload["service_receipt"] = receipt_json
    if signing_key is None:
        if pubkey:
            raise ValueError("для явного pubkey нужен signing_key")
        signature = attestation_signing_key(mesh_secret, payload["observer"]).sign(
            _canonical(payload)
        ).signature
        public_hex = ""
    else:
        derived = bytes(signing_key.verify_key).hex()
        public_hex = str(pubkey or derived).strip().lower()
        if not is_public_hex(public_hex) or public_hex != derived:
            raise ValueError("pubkey не совпадает с signing_key наблюдателя")
        payload["pubkey"] = public_hex
        signature = signing_key.sign(_canonical(payload)).signature
    fields = dict(payload)
    for extra in ("pubkey", "release_id", "layer_index", "layer_sha256", "service_receipt"):
        fields.pop(extra, None)
    return ReputationAttestation(
        **fields,
        sig=base64.b64encode(signature).decode("ascii"),
        pubkey=public_hex,
        release_id=str(release_id),
        layer_index=int(layer_index),
        layer_sha256=str(layer_sha256 or "").strip().lower(),
        service_receipt=receipt_json,
    )


def verify_attestation(
    value: ReputationAttestation | dict,
    mesh_secret: str,
    *,
    local_node_id: str = "",
    local_addresses: tuple[str, ...] | list[str] = (),
    now: float | None = None,
    ttl: float = _ATTESTATION_TTL_SECONDS,
    trust: AttestationTrust | None = None,
    proof_checker=None,
    source_checker=None,
) -> ReputationAttestation | None:
    """Проверить подпись, свежесть и отсутствие самоаттестации.

    ``proof_checker(release_id, layer_index)`` должен вернуть SHA-256 слоя из
    подписанного манифеста; ``source_checker(observer, release_id, layer_index)``
    подтверждает, что наблюдатель известен в каталоге релиза (R22).
    """
    if not HAS_NACL or not mesh_secret:
        return None
    data = value.to_dict() if isinstance(value, ReputationAttestation) else value
    if not isinstance(data, dict):
        return None
    observer = str(data.get("observer", "")).strip()
    target = str(data.get("target", "")).strip()
    node_id = str(data.get("node_id", ""))[:200]
    if not observer or not target or len(observer) > 200 or len(target) > 200:
        return None
    if trust is not None and not trust.allows(observer, node_id):
        return None
    local_keys = {node_key(str(item)) for item in local_addresses if item}
    if (
        observer == target
        or observer == node_id
        or observer == local_node_id
        or target in local_keys
        or node_id and node_id == local_node_id
    ):
        return None
    successes = _bounded_int(data.get("successes"))
    failures = _bounded_int(data.get("failures"))
    bytes_served = _bounded_int(data.get("bytes_served"), _ATTESTATION_MAX_BYTES)
    if successes < 0 or failures < 0 or bytes_served < 0:
        return None
    try:
        latency_ms = round(max(0.0, float(data.get("latency_ms", 0.0))), 3)
        timestamp = int(float(data.get("ts", 0.0)))
    except (TypeError, ValueError, OverflowError):
        return None
    current = time.time() if now is None else now
    if abs(current - timestamp) > ttl or timestamp - current > _ATTESTATION_FUTURE_SECONDS:
        return None
    nonce = str(data.get("nonce", ""))
    if not nonce or len(nonce) > 200:
        return None

    release_id = str(data.get("release_id", "") or "").strip()
    layer_sha256 = str(data.get("layer_sha256", "") or "").strip().lower()
    try:
        layer_index = int(data.get("layer_index", -1))
    except (TypeError, ValueError, OverflowError):
        layer_index = -1
    if bool(release_id) != bool(layer_sha256) or (release_id and layer_index < 0):
        return None
    if release_id:
        if trust is not None:
            if trust.allowed_releases and release_id not in trust.allowed_releases:
                return None
        if proof_checker is None or not is_public_hex(layer_sha256):
            return None
        try:
            expected = str(proof_checker(release_id, layer_index) or "").strip().lower()
        except Exception:
            expected = ""
        if not expected or not hmac.compare_digest(expected, layer_sha256):
            return None
        if trust is not None and trust.require_dht_source:
            # R22: голос принимается только от узла из каталога этого релиза/слоя.
            if not observer or source_checker is None:
                return None
            try:
                if not source_checker(observer, release_id, layer_index):
                    return None
            except Exception:
                return None
    elif trust is not None and (
        trust.require_release or trust.allowed_releases or trust.require_dht_source
    ):
        # Непривязанный голос не проходит при включённом R21/R22 или списке релизов.
        return None

    receipt_json = _normalize_receipt(data.get("service_receipt", ""))
    receipt_bytes = 0
    if receipt_json:
        # R29: квитанция подписана наблюдателем и привязана к тому же голосу/слою.
        checked_receipt = verify_service_receipt(
            receipt_json,
            mesh_secret,
            trust=trust,
            proof_checker=proof_checker,
            local_node_id=local_node_id,
            local_addresses=local_addresses,
            now=now,
            expected_observer=observer,
            expected_target=target,
            expected_release=release_id,
            expected_layer=layer_index,
            expected_sha=layer_sha256,
        )
        if checked_receipt is None or checked_receipt.bytes_served > bytes_served:
            return None
        receipt_bytes = checked_receipt.bytes_served
    elif trust is not None and trust.require_service_receipt:
        return None

    payload = {
        "observer": observer,
        "target": target,
        "node_id": node_id,
        "successes": successes,
        "failures": failures,
        "bytes_served": bytes_served,
        "latency_ms": latency_ms,
        "ts": timestamp,
        "nonce": nonce,
    }
    if release_id:
        payload["release_id"] = release_id
        payload["layer_index"] = layer_index
        payload["layer_sha256"] = layer_sha256
    if receipt_json:
        payload["service_receipt"] = receipt_json
    signature = str(data.get("sig", ""))
    pubkey = str(data.get("pubkey", "") or "").strip().lower()
    if pubkey:
        # Независимый ключ: нужен явный пин или самосертифицированный R26-ID.
        if not is_public_hex(pubkey) or trust is None:
            return None
        if not trust.observer_key_allowed(
            observer, pubkey, require_pin=True, self_certified=True
        ):
            return None
        payload["pubkey"] = pubkey
        if not ObserverKey.verify(pubkey, _canonical(payload), signature):
            return None
        fields = dict(payload)
        for extra in (
            "pubkey",
            "release_id",
            "layer_index",
            "layer_sha256",
            "service_receipt",
        ):
            fields.pop(extra, None)
        return ReputationAttestation(
            **fields,
            sig=signature,
            pubkey=pubkey,
            release_id=release_id,
            layer_index=layer_index,
            layer_sha256=layer_sha256,
            service_receipt=receipt_json,
            receipt_bytes=receipt_bytes,
        )

    # Legacy: ключ выводится из секрета сети; в pinned-режиме тоже нужен пин.
    signing_key = attestation_signing_key(mesh_secret, observer)
    public_hex = bytes(signing_key.verify_key).hex()
    if trust is not None and not trust.key_allowed(observer, public_hex):
        return None
    try:
        VerifyKey(bytes(signing_key.verify_key)).verify(
            _canonical(payload), base64.b64decode(signature, validate=True)
        )
    except (BadSignatureError, ValueError, TypeError):
        return None
    fields = dict(payload)
    for extra in ("release_id", "layer_index", "layer_sha256", "service_receipt"):
        fields.pop(extra, None)
    return ReputationAttestation(
        **fields,
        sig=signature,
        release_id=release_id,
        layer_index=layer_index,
        layer_sha256=layer_sha256,
        service_receipt=receipt_json,
        receipt_bytes=receipt_bytes,
    )


def _attestation_weight(item: ReputationAttestation) -> int:
    raw = (
        item.successes
        - 2 * item.failures
        + min(3, item.bytes_served // _SERVED_BONUS_BYTES)
    )
    if not raw:
        return 0
    magnitude = (abs(raw) + 1) // 2
    return max(-2, min(2, magnitude if raw > 0 else -magnitude))


def attestation_adjustment(
    target: str,
    items: list[ReputationAttestation],
    trust: AttestationTrust | None = None,
    mesh_secret: str = "",
    voters: dict[str, str] | None = None,
    source_checker=None,
    voter_proofs: dict[str, tuple[str, int]] | None = None,
) -> int:
    """Ограниченная поправка к репутации от чужих наблюдений (максимум ±3)."""
    latest: dict[str, ReputationAttestation] = {}
    for item in items:
        if item.target != target:
            continue
        if trust is not None and not trust.allows(item.observer, item.node_id):
            continue
        if trust is not None and (
            trust.require_release or trust.allowed_releases or trust.require_dht_source
        ):
            # R21/R22: старые непривязанные записи не влияют на оценку после включения политики.
            if not item.release_id:
                continue
            if trust.allowed_releases and item.release_id not in trust.allowed_releases:
                continue
            if trust.require_dht_source and source_checker is not None:
                try:
                    if not source_checker(item.observer, item.release_id, item.layer_index):
                        continue
                except Exception:
                    continue
        if trust is not None and trust.require_voter:
            # R20: голос без живого подтверждения ключа не влияет на оценку.
            if voters is None:
                continue
            voter_key = voters.get(item.observer)
            if not voter_key or (item.pubkey and voter_key != item.pubkey):
                continue
        if trust is not None and trust.require_service_receipt:
            # R29: переносимая квитанция заменяет локальную запись R23. Байты и
            # привязка к релизу/слою уже проверены подписью при импорте голоса.
            if not item.service_receipt or item.receipt_bytes <= 0:
                continue
            if trust.min_release_service_mb > 0:
                required = int(trust.min_release_service_mb * 1024 * 1024)
                if item.receipt_bytes < required:
                    continue
        elif trust is not None and trust.min_release_service_mb > 0:
            # R23: proof должен относиться к тому же релизу/слою, что и голос.
            # layer_index=-1 в proof означает подтверждение сразу всего релиза.
            proof = voter_proofs.get(item.observer) if voter_proofs else None
            if not proof or proof[0] != item.release_id:
                continue
            if proof[1] not in (-1, item.layer_index):
                continue
        if item.pubkey:
            # R30: самосертифицированный R26-ID заменяет пин; иначе нужен HEX-пин.
            if trust is None or not trust.observer_key_allowed(
                item.observer, item.pubkey, require_pin=True, self_certified=True
            ):
                continue
        elif mesh_secret and trust is not None and not trust.key_allowed(
            item.observer, attestation_public_hex(mesh_secret, item.observer)
        ):
            continue
        previous = latest.get(item.observer)
        if previous is None or (item.ts, item.nonce) > (previous.ts, previous.nonce):
            latest[item.observer] = item
    ordered = sorted(latest.values(), key=lambda item: (item.ts, item.nonce), reverse=True)
    if trust is not None and trust.max_observers > 0:
        ordered = ordered[: trust.max_observers]

    if trust is not None and trust.quorum > 0:
        # Только соглатное большинство: один observer не может перевернуть оценку.
        positive = [weight for weight in map(_attestation_weight, ordered) if weight > 0]
        negative = [weight for weight in map(_attestation_weight, ordered) if weight < 0]
        if len(positive) > len(negative) and len(positive) >= trust.quorum:
            return min(_ATTESTATION_MAX_ADJUSTMENT, round(sum(positive) / len(positive)))
        if len(negative) > len(positive) and len(negative) >= trust.quorum:
            return max(-_ATTESTATION_MAX_ADJUSTMENT, round(sum(negative) / len(negative)))
        return 0

    total = sum(_attestation_weight(item) for item in ordered)
    return max(-_ATTESTATION_MAX_ADJUSTMENT, min(_ATTESTATION_MAX_ADJUSTMENT, total))


class ReputationLedger:
    """Thread-safe SQLite-backed reputation/credit ledger."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._lock = threading.RLock()
        self.trust: AttestationTrust | None = None
        self.proof_checker = None
        self.source_checker = None
        self._create()

    def set_trust(self, trust: AttestationTrust | None) -> None:
        """Установить политику R12; ``None`` сохраняет прежнюю модель «секрет сети»."""
        with self._lock:
            self.trust = trust

    def set_proof_checker(self, checker) -> None:
        """R21: источник SHA-256 слоя из подписанного манифеста релиза."""
        with self._lock:
            self.proof_checker = checker

    def set_source_checker(self, checker) -> None:
        """R22: проверка, что наблюдатель известен в каталоге релиза/слоя."""
        with self._lock:
            self.source_checker = checker

    def store_service_receipt(self, receipt: ServiceReceipt) -> bool:
        """R29: сохранить подписанную локальным наблюдателем квитанцию."""
        data = _normalize_receipt(receipt)
        if not data:
            return False
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO service_receipts (
                    observer, target, release_id, layer_index, bytes_served,
                    ts, nonce, data
                ) VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(observer, target, release_id, layer_index) DO UPDATE SET
                    bytes_served = MAX(service_receipts.bytes_served, excluded.bytes_served),
                    ts = MAX(service_receipts.ts, excluded.ts),
                    nonce = excluded.nonce,
                    data = excluded.data
                """,
                (
                    receipt.observer,
                    receipt.target,
                    receipt.release_id,
                    int(receipt.layer_index),
                    max(0, int(receipt.bytes_served)),
                    float(receipt.ts),
                    receipt.nonce,
                    data,
                ),
            )
            self.conn.commit()
            return True

    def service_receipt_for(
        self,
        observer: str,
        target: str,
        release_id: str = "",
        layer_index: int = -1,
    ) -> str:
        """R29: последняя квитанция для пары наблюдатель/узел и релиза/слоя."""
        clauses = ["observer=?", "target=?"]
        params: list = [str(observer), node_key(target)]
        if str(release_id or "").strip():
            clauses.append("release_id=?")
            params.append(str(release_id).strip())
        try:
            index = int(layer_index)
        except (TypeError, ValueError, OverflowError):
            index = -1
        if index >= 0:
            clauses.append("layer_index=?")
            params.append(index)
        with self._lock:
            row = self.conn.execute(
                "SELECT data FROM service_receipts WHERE "
                + " AND ".join(clauses)
                + " ORDER BY ts DESC, bytes_served DESC LIMIT 1",
                tuple(params),
            ).fetchone()
            return str(row["data"] or "") if row else ""

    # R31: подписанные разрешения на списание кредитов. Выданные ваучеры
    # хранятся плательщиком, принятые — провайдером; обе стороны используют
    # один и тот же монотонный номер ``seq`` для защиты от повторов.
    def next_credit_voucher_seq(self, payer: str, direction: str = "issued") -> int:
        if direction not in ("issued", "accepted"):
            raise ValueError("direction должен быть issued или accepted")
        with self._lock:
            row = self.conn.execute(
                "SELECT MAX(seq) AS seq FROM credit_vouchers WHERE direction=? AND payer=?",
                (direction, str(payer).strip()),
            ).fetchone()
        return int(row["seq"] or 0) + 1 if row else 1

    def store_credit_voucher(
        self, voucher: CreditVoucher, direction: str = "issued"
    ) -> bool:
        if direction not in ("issued", "accepted"):
            return False
        with self._lock:
            try:
                self.conn.execute(
                    """
                    INSERT INTO credit_vouchers (
                        direction, payer, seq, payee, amount_cap, balance_before,
                        release_id, layer_index, network, ts, nonce, pubkey, sig
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        direction,
                        voucher.payer,
                        voucher.seq,
                        voucher.payee,
                        voucher.amount_cap,
                        voucher.balance_before,
                        voucher.release_id,
                        voucher.layer_index,
                        voucher.network,
                        voucher.ts,
                        voucher.nonce,
                        voucher.pubkey,
                        voucher.sig,
                    ),
                )
                self.conn.commit()
            except sqlite3.IntegrityError:
                return False
        return True

    def accept_credit_voucher(
        self,
        value: CreditVoucher | dict | str | None,
        mesh_secret: str,
        *,
        payee_identities: tuple[object, ...] | list[object] = (),
        now: float | None = None,
    ) -> bool:
        voucher = verify_credit_voucher(
            value, mesh_secret, payee_identities=payee_identities, now=now
        )
        if voucher is None:
            return False
        with self._lock:
            if self.credit_receipt_conflict(voucher.payer, voucher.seq):
                return False
            row = self.conn.execute(
                "SELECT MAX(seq) AS seq FROM credit_vouchers "
                "WHERE direction='accepted' AND payer=?",
                (voucher.payer,),
            ).fetchone()
            if row and voucher.seq <= int(row["seq"] or 0):
                return False
            return self.store_credit_voucher(voucher, "accepted")

    def credit_vouchers(self, payer: str = "", direction: str = "") -> list[CreditVoucher]:
        clauses: list[str] = []
        params: list = []
        if direction in ("issued", "accepted"):
            clauses.append("direction=?")
            params.append(direction)
        if str(payer or "").strip():
            clauses.append("payer=?")
            params.append(str(payer).strip())
        sql = "SELECT * FROM credit_vouchers"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY payer, seq"
        with self._lock:
            rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [
            CreditVoucher(
                payer=row["payer"],
                payee=row["payee"],
                amount_cap=float(row["amount_cap"]),
                balance_before=float(row["balance_before"]),
                seq=int(row["seq"]),
                release_id=row["release_id"] or "",
                layer_index=int(row["layer_index"]),
                network=row["network"] or "",
                ts=int(row["ts"]),
                nonce=row["nonce"] or "",
                pubkey=row["pubkey"] or "",
                sig=row["sig"] or "",
            )
            for row in rows
        ]

    # R33: подписанные провайдером квитанции за принятые ваучеры.
    def record_credit_spend_receipt(
        self,
        value: CreditSpendReceipt | dict | str | None,
        mesh_secret: str,
        *,
        expected_payer: str = "",
        expected_voucher_sig: str = "",
    ) -> CreditSpendReceipt | None:
        receipt = verify_credit_spend_receipt(
            value,
            mesh_secret,
            expected_payer=expected_payer,
            expected_voucher_sig=expected_voucher_sig,
        )
        if receipt is None:
            return None
        with self._lock:
            try:
                self.conn.execute(
                    """
                    INSERT INTO credit_spend_receipts (
                        payer, seq, provider, provider_pubkey, voucher_sha256,
                        sig, data, ts
                    ) VALUES (?,?,?,?,?,?,?,?)
                    """,
                    (
                        receipt.payer,
                        receipt.payer_seq,
                        receipt.provider,
                        receipt.provider_pubkey,
                        receipt.voucher_sha256,
                        receipt.sig,
                        json.dumps(
                            receipt.to_dict(),
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        receipt.ts,
                    ),
                )
                self.conn.commit()
            except sqlite3.IntegrityError:
                return None
        return receipt

    def credit_spend_receipts(
        self, payer: str = "", seq: int | None = None
    ) -> list[CreditSpendReceipt]:
        clauses: list[str] = []
        params: list = []
        if str(payer or "").strip():
            clauses.append("payer=?")
            params.append(str(payer).strip())
        if seq is not None:
            clauses.append("seq=?")
            params.append(int(seq))
        sql = "SELECT data FROM credit_spend_receipts"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY payer, seq, provider_pubkey"
        with self._lock:
            rows = self.conn.execute(sql, tuple(params)).fetchall()
        result: list[CreditSpendReceipt] = []
        for row in rows:
            receipt = parse_credit_spend_receipt(row["data"])
            if receipt:
                result.append(receipt)
        return result

    def credit_receipt_conflict(self, payer: str, seq: int) -> bool:
        with self._lock:
            row = self.conn.execute(
                "SELECT COUNT(DISTINCT sig) AS count FROM credit_spend_receipts "
                "WHERE payer=? AND seq=?",
                (str(payer).strip(), int(seq)),
            ).fetchone()
        return bool(row and int(row["count"] or 0) > 1)

    def last_credit_spend_receipt(
        self, payer: str, provider_pubkey: str = ""
    ) -> CreditSpendReceipt | None:
        clauses = ["payer=?"]
        params: list = [str(payer).strip()]
        if str(provider_pubkey or "").strip():
            clauses.append("provider_pubkey=?")
            params.append(str(provider_pubkey).strip().lower())
        with self._lock:
            row = self.conn.execute(
                "SELECT data FROM credit_spend_receipts WHERE "
                + " AND ".join(clauses)
                + " ORDER BY seq DESC, ts DESC LIMIT 1",
                tuple(params),
            ).fetchone()
        if not row:
            return None
        return parse_credit_spend_receipt(row["data"])

    def _create(self) -> None:
        with self._lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS node_reputation (
                    node_key TEXT PRIMARY KEY,
                    node_id TEXT DEFAULT '',
                    address TEXT DEFAULT '',
                    successes INTEGER DEFAULT 0,
                    failures INTEGER DEFAULT 0,
                    bytes_served INTEGER DEFAULT 0,
                    bytes_fetched INTEGER DEFAULT 0,
                    credits_earned REAL DEFAULT 0,
                    credits_spent REAL DEFAULT 0,
                    latency_ms REAL DEFAULT 0,
                    last_seen REAL DEFAULT 0,
                    last_failure TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS reputation_attestations (
                    observer TEXT NOT NULL,
                    target TEXT NOT NULL,
                    node_id TEXT DEFAULT '',
                    successes INTEGER DEFAULT 0,
                    failures INTEGER DEFAULT 0,
                    bytes_served INTEGER DEFAULT 0,
                    latency_ms REAL DEFAULT 0,
                    ts REAL NOT NULL,
                    nonce TEXT DEFAULT '',
                    sig TEXT NOT NULL,
                    release_id TEXT DEFAULT '',
                    layer_index INTEGER DEFAULT -1,
                    layer_sha256 TEXT DEFAULT '',
                    PRIMARY KEY (observer, target)
                );
                CREATE TABLE IF NOT EXISTS observer_voters (
                    node_id TEXT PRIMARY KEY,
                    pubkey TEXT DEFAULT '',
                    address TEXT DEFAULT '',
                    verified_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS observer_source_bindings (
                    pubkey TEXT PRIMARY KEY,
                    node_id TEXT DEFAULT '',
                    address TEXT DEFAULT '',
                    first_seen REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS node_release_service (
                    node_key TEXT NOT NULL,
                    release_id TEXT NOT NULL,
                    layer_index INTEGER NOT NULL,
                    bytes_served INTEGER DEFAULT 0,
                    bytes_fetched INTEGER DEFAULT 0,
                    successes INTEGER DEFAULT 0,
                    last_seen REAL NOT NULL,
                    PRIMARY KEY (node_key, release_id, layer_index)
                );
                CREATE TABLE IF NOT EXISTS service_receipts (
                    observer TEXT NOT NULL,
                    target TEXT NOT NULL,
                    release_id TEXT NOT NULL,
                    layer_index INTEGER NOT NULL,
                    bytes_served INTEGER DEFAULT 0,
                    ts REAL NOT NULL,
                    nonce TEXT DEFAULT '',
                    data TEXT NOT NULL,
                    PRIMARY KEY (observer, target, release_id, layer_index)
                );
                CREATE TABLE IF NOT EXISTS credit_vouchers (
                    direction TEXT NOT NULL,
                    payer TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    payee TEXT NOT NULL,
                    amount_cap REAL NOT NULL,
                    balance_before REAL NOT NULL,
                    release_id TEXT DEFAULT '',
                    layer_index INTEGER DEFAULT -1,
                    network TEXT DEFAULT '',
                    ts INTEGER NOT NULL,
                    nonce TEXT NOT NULL,
                    pubkey TEXT NOT NULL,
                    sig TEXT NOT NULL,
                    PRIMARY KEY (direction, payer, seq),
                    UNIQUE (direction, sig)
                );
                CREATE TABLE IF NOT EXISTS credit_spend_receipts (
                    payer TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    provider TEXT NOT NULL,
                    provider_pubkey TEXT NOT NULL,
                    voucher_sha256 TEXT NOT NULL,
                    sig TEXT NOT NULL UNIQUE,
                    data TEXT NOT NULL,
                    ts INTEGER NOT NULL,
                    PRIMARY KEY (payer, seq, provider_pubkey)
                );
                """
            )
            columns = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(reputation_attestations)")
            }
            migrations = {
                "pubkey": "ALTER TABLE reputation_attestations ADD COLUMN pubkey TEXT DEFAULT ''",
                "release_id": "ALTER TABLE reputation_attestations ADD COLUMN release_id TEXT DEFAULT ''",
                "layer_index": "ALTER TABLE reputation_attestations ADD COLUMN layer_index INTEGER DEFAULT -1",
                "layer_sha256": "ALTER TABLE reputation_attestations ADD COLUMN layer_sha256 TEXT DEFAULT ''",
                "service_receipt": "ALTER TABLE reputation_attestations ADD COLUMN service_receipt TEXT DEFAULT ''",
                "receipt_bytes": "ALTER TABLE reputation_attestations ADD COLUMN receipt_bytes INTEGER DEFAULT 0",
            }
            for column, statement in migrations.items():
                if column not in columns:
                    self.conn.execute(statement)
            voter_columns = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(observer_voters)")
            }
            if "proof_release_id" not in voter_columns:
                self.conn.execute(
                    "ALTER TABLE observer_voters "
                    "ADD COLUMN proof_release_id TEXT DEFAULT ''"
                )
            if "proof_layer_index" not in voter_columns:
                self.conn.execute(
                    "ALTER TABLE observer_voters "
                    "ADD COLUMN proof_layer_index INTEGER DEFAULT -1"
                )
            self.conn.commit()

    def _load(self, key: str) -> ReputationRecord:
        row = self.conn.execute(
            "SELECT * FROM node_reputation WHERE node_key=?", (key,)
        ).fetchone()
        if not row:
            return ReputationRecord(key=key)
        return ReputationRecord(
            key=row["node_key"],
            node_id=row["node_id"] or "",
            address=row["address"] or "",
            successes=int(row["successes"]),
            failures=int(row["failures"]),
            bytes_served=int(row["bytes_served"]),
            bytes_fetched=int(row["bytes_fetched"]),
            credits_earned=float(row["credits_earned"]),
            credits_spent=float(row["credits_spent"]),
            latency_ms=float(row["latency_ms"]),
            last_seen=float(row["last_seen"]),
            last_failure=row["last_failure"] or "",
        )

    def _save(self, record: ReputationRecord, address: str, node_id: str) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO node_reputation (
                node_key, node_id, address, successes, failures, bytes_served,
                bytes_fetched, credits_earned, credits_spent, latency_ms,
                last_seen, last_failure
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                record.key,
                node_id or record.node_id,
                address or record.address,
                record.successes,
                record.failures,
                record.bytes_served,
                record.bytes_fetched,
                record.credits_earned,
                record.credits_spent,
                record.latency_ms,
                record.last_seen,
                record.last_failure,
            ),
        )
        self.conn.commit()

    def get(self, address: str) -> ReputationRecord:
        with self._lock:
            return self._load(node_key(address))

    def reputation(self, address: str, mesh_secret: str = "") -> int:
        """Локальный счёт плюс ограниченная поправка от подписанных наблюдений."""
        record = self.get(address)
        if not mesh_secret:
            return record.score
        voters = (
            self.verified_voters()
            if self.trust is not None and self.trust.require_voter
            else None
        )
        voter_proofs = (
            self.verified_voter_proofs()
            if self.trust is not None and self.trust.min_release_service_mb > 0
            else None
        )
        return max(
            _MIN_REPUTATION,
            min(
                _MAX_REPUTATION,
                record.score
                + attestation_adjustment(
                    record.key,
                    self.attestations(record.key),
                    self.trust,
                    mesh_secret,
                    voters,
                    self.source_checker,
                    voter_proofs,
                ),
            ),
        )

    def attestations(self, target: str = "") -> list[ReputationAttestation]:
        """Последние подписанные наблюдения; при ``target`` — только по узлу."""
        with self._lock:
            if target:
                rows = self.conn.execute(
                    "SELECT * FROM reputation_attestations WHERE target=? "
                    "ORDER BY ts DESC LIMIT 256",
                    (node_key(target),),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM reputation_attestations ORDER BY ts DESC LIMIT 512"
                ).fetchall()
            return [
                ReputationAttestation(
                    observer=row["observer"],
                    target=row["target"],
                    node_id=row["node_id"] or "",
                    successes=int(row["successes"]),
                    failures=int(row["failures"]),
                    bytes_served=int(row["bytes_served"]),
                    latency_ms=float(row["latency_ms"]),
                    ts=float(row["ts"]),
                    nonce=row["nonce"] or "",
                    sig=row["sig"],
                    pubkey=row["pubkey"] or "",
                    release_id=row["release_id"] or "",
                    layer_index=int(row["layer_index"]),
                    layer_sha256=row["layer_sha256"] or "",
                    service_receipt=row["service_receipt"] or "",
                    receipt_bytes=int(row["receipt_bytes"] or 0),
                )
                for row in rows
            ]

    def mark_voter(
        self,
        node_id: str,
        pubkey: str,
        address: str,
        *,
        ttl_seconds: float = 3600.0,
        min_service_mb: float = 0.0,
        release_id: str = "",
        layer_index: int = -1,
        now: float | None = None,
        skip_service_proof: bool = False,
    ) -> bool:
        """R20/R22/R23/R29: отметить наблюдателя после challenge-response.

        Один pubkey не может быть подтверждён с двух разных адресов, и один
        адрес не может служить двум разным pubkey. Смена ``node_id`` с тем же
        ключом на том же адресе разрешается (перезапуск узла).
        """
        node_id = str(node_id or "").strip()
        pubkey = str(pubkey or "").strip().lower()
        address_key = node_key(address)
        verified_at = time.time() if now is None else now
        if not node_id or not address_key:
            return False
        if min_service_mb > 0 and not skip_service_proof:
            required = int(min_service_mb * 1024 * 1024)
            if self.get(address).bytes_fetched < required:
                return False
        release = str(release_id or "").strip()
        try:
            proof_index = int(layer_index)
        except (TypeError, ValueError, OverflowError):
            proof_index = -1
        trust_threshold = (
            self.trust.min_release_service_mb if self.trust is not None else 0.0
        )
        scoped_threshold = max(float(min_service_mb or 0.0), trust_threshold)
        # Глобальный R20-порог без привязки к релизу сохраняет старое поведение;
        # включённый R23 требует доказательство даже при ручной проверке.
        if not skip_service_proof and (release or trust_threshold > 0):
            # R23: нужен реальный обмен байтами именно этого релиза/слоя.
            # R29: при включённой переносимой квитанции доказательство приходит
            # вместе с голосом, поэтому локальная проверка здесь не нужна.
            if not release:
                return False
            required = (
                int(scoped_threshold * 1024 * 1024) if scoped_threshold > 0 else 0
            )
            served, fetched, _ = self.release_service(address, release, proof_index)
            if max(served, fetched) < required:
                return False
        with self._lock:
            if pubkey:
                binding = self.conn.execute(
                    "SELECT node_id, address, first_seen FROM observer_source_bindings "
                    "WHERE pubkey=?",
                    (pubkey,),
                ).fetchone()
                if binding and binding["address"] != address_key:
                    return False
                other = self.conn.execute(
                    "SELECT pubkey FROM observer_source_bindings WHERE address=? "
                    "AND pubkey<>?",
                    (address_key, pubkey),
                ).fetchone()
                if other:
                    return False
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO observer_source_bindings (
                        pubkey, node_id, address, first_seen
                    ) VALUES (?,?,?,?)
                    """,
                    (
                        pubkey,
                        node_id,
                        address_key,
                        binding["first_seen"] if binding else verified_at,
                    ),
                )
            self.conn.execute(
                """
                INSERT OR REPLACE INTO observer_voters (
                    node_id, pubkey, address, verified_at,
                    proof_release_id, proof_layer_index
                ) VALUES (?,?,?,?,?,?)
                """,
                (node_id, pubkey, address_key, verified_at, release, proof_index),
            )
            self.conn.commit()
            return True

    def verified_voters(self, now: float | None = None) -> dict[str, str]:
        """Карта ``node_id -> pubkey`` с неистёкшим подтверждением ключа."""
        current = time.time() if now is None else now
        ttl = self.trust.voter_ttl_seconds if self.trust is not None else 3600.0
        with self._lock:
            rows = self.conn.execute(
                "SELECT node_id, pubkey FROM observer_voters WHERE verified_at >= ?",
                (current - ttl,),
            ).fetchall()
            return {row["node_id"]: row["pubkey"] for row in rows}

    def verified_voter_proofs(
        self, now: float | None = None
    ) -> dict[str, tuple[str, int]]:
        """R23: карта ``node_id -> (релиз, слой)`` для неистёкших подтверждений."""
        current = time.time() if now is None else now
        ttl = self.trust.voter_ttl_seconds if self.trust is not None else 3600.0
        with self._lock:
            rows = self.conn.execute(
                "SELECT node_id, proof_release_id, proof_layer_index "
                "FROM observer_voters WHERE verified_at >= ?",
                (current - ttl,),
            ).fetchall()
            result: dict[str, tuple[str, int]] = {}
            for row in rows:
                try:
                    index = int(row["proof_layer_index"])
                except (TypeError, ValueError, OverflowError):
                    index = -1
                result[row["node_id"]] = (row["proof_release_id"] or "", index)
            return result

    def import_attestation(
        self,
        value: ReputationAttestation | dict,
        mesh_secret: str,
        *,
        local_node_id: str = "",
        local_addresses: tuple[str, ...] | list[str] = (),
        now: float | None = None,
        ttl: float = _ATTESTATION_TTL_SECONDS,
        trust: AttestationTrust | None = None,
    ) -> bool:
        """Принять подписанное наблюдение, если оно новее предыдущего от того же наблюдателя."""
        item = verify_attestation(
            value,
            mesh_secret,
            local_node_id=local_node_id,
            local_addresses=local_addresses,
            now=now,
            ttl=ttl,
            trust=self.trust if trust is None else trust,
            proof_checker=self.proof_checker,
            source_checker=self.source_checker,
        )
        if item is None:
            return False
        with self._lock:
            row = self.conn.execute(
                "SELECT ts, nonce FROM reputation_attestations "
                "WHERE observer=? AND target=?",
                (item.observer, item.target),
            ).fetchone()
            if row and (float(row["ts"]), str(row["nonce"])) >= (item.ts, item.nonce):
                return False
            self.conn.execute(
                """
                INSERT OR REPLACE INTO reputation_attestations (
                    observer, target, node_id, successes, failures, bytes_served,
                    latency_ms, ts, nonce, sig, pubkey, release_id,
                    layer_index, layer_sha256, service_receipt, receipt_bytes
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    item.observer,
                    item.target,
                    item.node_id,
                    item.successes,
                    item.failures,
                    item.bytes_served,
                    item.latency_ms,
                    item.ts,
                    item.nonce,
                    item.sig,
                    item.pubkey,
                    item.release_id,
                    item.layer_index,
                    item.layer_sha256,
                    item.service_receipt,
                    item.receipt_bytes,
                ),
            )
            self.conn.commit()
            return True

    def attestation_for(
        self,
        address: str,
        mesh_secret: str,
        observer: str,
        observer_key=None,
        release_id: str = "",
        layer_index: int = -1,
        layer_sha256: str = "",
        service_receipt: ServiceReceipt | dict | str = "",
    ) -> ReputationAttestation | None:
        """Собственная подписанная оценка узла ``address`` для публикации.

        ``observer_key`` — независимый локальный ключ; без него используется
        legacy-подпись на базе ``mesh_secret``.
        """
        record = self.get(address)
        if not record.successes and not record.failures and not record.bytes_served:
            return None
        receipt_json = _normalize_receipt(service_receipt)
        bytes_value = record.bytes_served
        if receipt_json:
            # R29: квитанция подтверждает байты, полученные от target, поэтому
            # они тоже должны быть покрыты подписью gossip-голоса.
            bytes_value = max(bytes_value, record.bytes_fetched)
            try:
                receipt_data = json.loads(receipt_json)
                bytes_value = max(
                    bytes_value,
                    _bounded_int(receipt_data.get("bytes_served"), _ATTESTATION_MAX_BYTES),
                )
            except (TypeError, ValueError):
                pass
        return make_attestation(
            mesh_secret,
            observer,
            record.key,
            node_id=record.node_id,
            successes=record.successes,
            failures=record.failures,
            bytes_served=bytes_value,
            latency_ms=record.latency_ms,
            signing_key=observer_key.signing_key if observer_key else None,
            pubkey=observer_key.public_hex if observer_key else "",
            release_id=release_id,
            layer_index=layer_index,
            layer_sha256=layer_sha256,
            service_receipt=service_receipt,
        )

    def all(self) -> list[ReputationRecord]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT node_key FROM node_reputation ORDER BY last_seen DESC"
            ).fetchall()
            return [self._load(row["node_key"]) for row in rows]

    def _record_release_service(
        self,
        key: str,
        release_id: str,
        layer_index: int,
        *,
        bytes_served: int = 0,
        bytes_fetched: int = 0,
        last_seen: float | None = None,
    ) -> None:
        """R23: учесть байты и успех в разрезе релиза/слоя (без блокировки)."""
        release = str(release_id or "").strip()
        if not release:
            return
        try:
            index = int(layer_index)
        except (TypeError, ValueError, OverflowError):
            index = -1
        self.conn.execute(
            """
            INSERT INTO node_release_service (
                node_key, release_id, layer_index, bytes_served,
                bytes_fetched, successes, last_seen
            ) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(node_key, release_id, layer_index) DO UPDATE SET
                bytes_served = bytes_served + excluded.bytes_served,
                bytes_fetched = bytes_fetched + excluded.bytes_fetched,
                successes = successes + 1,
                last_seen = excluded.last_seen
            """,
            (
                key,
                release,
                index,
                max(0, int(bytes_served)),
                max(0, int(bytes_fetched)),
                1,
                time.time() if last_seen is None else last_seen,
            ),
        )

    def release_service(
        self, address: str, release_id: str, layer_index: int = -1
    ) -> tuple[int, int, int]:
        """R23: (отдано, получено, успехов) для узла и пары релиз/слой.

        Запись с ``layer_index=-1`` означает раздачу всего релиза и подходит
        как доказательство для любого слоя.
        """
        release = str(release_id or "").strip()
        if not release:
            return (0, 0, 0)
        try:
            index = int(layer_index)
        except (TypeError, ValueError, OverflowError):
            index = -1
        with self._lock:
            rows = self.conn.execute(
                "SELECT bytes_served, bytes_fetched, successes FROM node_release_service "
                "WHERE node_key=? AND release_id=? "
                "AND (layer_index=? OR layer_index<0 OR ?<0)",
                (node_key(address), release, index, index),
            ).fetchall()
            return (
                sum(int(row["bytes_served"]) for row in rows),
                sum(int(row["bytes_fetched"]) for row in rows),
                sum(int(row["successes"]) for row in rows),
            )

    def record_success(
        self,
        address: str,
        *,
        node_id: str = "",
        bytes_count: int = 0,
        latency_ms: float = 0.0,
        served: bool = False,
        settings: Settings | None = None,
        release_id: str = "",
        layer_index: int = -1,
    ) -> ReputationRecord:
        key = node_key(address)
        with self._lock:
            record = self._load(key)
            record.successes += 1
            record.last_seen = time.time()
            if latency_ms > 0:
                record.latency_ms = round(
                    (record.latency_ms * 0.7 + latency_ms * 0.3)
                    if record.latency_ms
                    else latency_ms,
                    3,
                )
            if served:
                record.bytes_served += max(0, bytes_count)
                if settings is not None and settings.enable_credits:
                    record.credits_earned += (
                        max(0, bytes_count) / (1024 * 1024) * settings.credit_per_mb
                    )
            else:
                record.bytes_fetched += max(0, bytes_count)
                if settings is not None and settings.enable_credits:
                    record.credits_spent += (
                        max(0, bytes_count) / (1024 * 1024) * settings.credit_per_mb
                    )
            self._record_release_service(
                key,
                release_id,
                layer_index,
                bytes_served=max(0, bytes_count) if served else 0,
                bytes_fetched=0 if served else max(0, bytes_count),
                last_seen=record.last_seen,
            )
            self._save(record, address, node_id)
            return record

    def record_forward(
        self,
        address: str,
        *,
        node_id: str = "",
        latency_ms: float = 0.0,
        settings: Settings | None = None,
        release_id: str = "",
        layer_index: int = -1,
    ) -> ReputationRecord:
        key = node_key(address)
        with self._lock:
            record = self._load(key)
            record.successes += 1
            record.last_seen = time.time()
            if latency_ms > 0:
                record.latency_ms = round(
                    (record.latency_ms * 0.7 + latency_ms * 0.3)
                    if record.latency_ms
                    else latency_ms,
                    3,
                )
            if settings is not None and settings.enable_credits:
                record.credits_spent += settings.credit_per_forward
            self._record_release_service(
                key, release_id, layer_index, last_seen=record.last_seen
            )
            self._save(record, address, node_id)
            return record

    def record_failure(
        self, address: str, *, node_id: str = "", reason: str = ""
    ) -> ReputationRecord:
        key = node_key(address)
        with self._lock:
            record = self._load(key)
            record.failures += 1
            record.last_seen = time.time()
            record.last_failure = str(reason)[:200]
            self._save(record, address, node_id)
            return record

    def balance(self, settings: Settings) -> float:
        with self._lock:
            rows = self.conn.execute(
                "SELECT SUM(credits_earned) AS earned, SUM(credits_spent) AS spent "
                "FROM node_reputation"
            ).fetchone()
        earned = float(rows["earned"] or 0.0)
        spent = float(rows["spent"] or 0.0)
        return round(settings.initial_credits + earned - spent, 4)

    def can_spend(self, amount: float, settings: Settings) -> bool:
        if not settings.enable_credits:
            return True
        return self.balance(settings) >= max(0.0, amount)
