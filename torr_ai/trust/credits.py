"""R31: подписанные разрешения на списание кредитов (credit vouchers).

Кредиты остаются локальной бухгалтерией, но удалённый узел теперь может
потребовать подписанное плательщиком разрешение с ограниченной суммой,
монотонным номером и привязкой к сети. Это не глобальный консенсус: один
плательщик всё ещё может подписать несколько ваучеров на разных узлах.
Зато повторное предъявление того же вачера одному узлу и подмена суммы
отвергаются без доверия к сетевому HMAC.

Идентификатор плательщика обязан быть самосертифицированным (R26):
``node_id = n- + SHA256(pubkey)[:16]``. Ручные HEX-пинки здесь не нужны.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import time
import uuid
from dataclasses import asdict, dataclass

from .observer_key import ObserverKey, is_public_hex, node_id_for_pubkey

MAX_VOUCHER_CAP = 1024.0
MAX_VOUCHER_AGE_SECONDS = 30.0
_VOUCHER_KIND = "torr-ai-credit-voucher-v1"


@dataclass(frozen=True)
class CreditVoucher:
    """Подписанное разрешение списать до ``amount_cap`` кредитов."""

    payer: str
    payee: str
    amount_cap: float
    balance_before: float
    seq: int
    release_id: str
    layer_index: int
    network: str
    ts: int
    nonce: str
    pubkey: str
    sig: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class CreditSpendReceipt:
    """R33: подписанная провайдером квитанция за принятый ваучер."""

    payer: str
    provider: str
    provider_pubkey: str
    payer_seq: int
    voucher_sha256: str
    amount_cap: float
    network: str
    ts: int
    nonce: str
    sig: str

    def to_dict(self) -> dict:
        return asdict(self)


def _canonical(payload: dict) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def credit_network_tag(mesh_secret: str) -> str:
    """Метка сети для ваучеров и публичных чекпоинтов (без раскрытия секрета)."""
    return hashlib.sha256(f"{_VOUCHER_KIND}:{mesh_secret}".encode("utf-8")).hexdigest()[:16]


_network_tag = credit_network_tag


def _payee_key(value: object) -> str:
    text = str(value or "").strip().lower()
    if "://" in text:
        text = text.split("://", 1)[1]
    return text.rstrip("/")


def payee_matches(voucher: CreditVoucher, *identities: object) -> bool:
    """Проверить, что ваучер выписан именно этому узлу."""
    expected = {_payee_key(item) for item in identities if str(item or "").strip()}
    return bool(expected) and _payee_key(voucher.payee) in expected


def make_credit_voucher(
    mesh_secret: str,
    payer: str,
    payee: str,
    amount_cap: float,
    balance_before: float,
    seq: int,
    *,
    release_id: str = "",
    layer_index: int = -1,
    signing_key,
    pubkey: str = "",
    ts: int | None = None,
    nonce: str = "",
) -> CreditVoucher:
    """Подписать разрешение на списание ключом наблюдателя."""
    derived = bytes(signing_key.verify_key).hex()
    public_hex = str(pubkey or derived).strip().lower()
    if not is_public_hex(public_hex) or public_hex != derived:
        raise ValueError("pubkey не совпадает с ключом плательщика")
    if node_id_for_pubkey(public_hex) != str(payer).strip():
        raise ValueError("R31 требует самосертифицированный node_id плательщика")
    cap = float(amount_cap)
    balance = float(balance_before)
    if not math.isfinite(cap) or cap <= 0 or cap > MAX_VOUCHER_CAP:
        raise ValueError("некорректный лимит ваучера")
    if not math.isfinite(balance) or balance < cap:
        raise ValueError("лимит ваучера превышает баланс")
    number = int(seq)
    if number <= 0:
        raise ValueError("номер ваучера должен быть положительным")
    payload = {
        "payer": str(payer).strip(),
        "payee": _payee_key(payee),
        "amount_cap": round(cap, 6),
        "balance_before": round(balance, 6),
        "seq": number,
        "release_id": str(release_id or ""),
        "layer_index": int(layer_index),
        "network": _network_tag(mesh_secret),
        "ts": int(time.time() if ts is None else ts),
        "nonce": str(nonce or uuid.uuid4().hex),
        "pubkey": public_hex,
    }
    signature = base64.b64encode(signing_key.sign(_canonical(payload)).signature).decode("ascii")
    return CreditVoucher(**payload, sig=signature)


def verify_credit_voucher(
    value: CreditVoucher | dict | str | None,
    mesh_secret: str,
    *,
    payee_identities: tuple[object, ...] | list[object] = (),
    now: float | None = None,
) -> CreditVoucher | None:
    """Проверить подпись, свежесть, лимит и самосертификацию плательщика."""
    if value is None:
        return None
    try:
        if isinstance(value, CreditVoucher):
            data = value.to_dict()
        elif isinstance(value, str):
            data = json.loads(value)
        elif isinstance(value, dict):
            data = dict(value)
        else:
            return None
        voucher = CreditVoucher(
            payer=str(data["payer"]).strip(),
            payee=_payee_key(data["payee"]),
            amount_cap=float(data["amount_cap"]),
            balance_before=float(data["balance_before"]),
            seq=int(data["seq"]),
            release_id=str(data.get("release_id", "") or ""),
            layer_index=int(data.get("layer_index", -1)),
            network=str(data.get("network", "")),
            ts=int(data["ts"]),
            nonce=str(data.get("nonce", "") or ""),
            pubkey=str(data.get("pubkey", "") or "").strip().lower(),
            sig=str(data.get("sig", "") or ""),
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None

    if not voucher.nonce or len(voucher.nonce) > 200:
        return None
    if abs((time.time() if now is None else float(now)) - voucher.ts) > MAX_VOUCHER_AGE_SECONDS:
        return None
    if not math.isfinite(voucher.amount_cap) or voucher.amount_cap <= 0:
        return None
    if voucher.amount_cap > MAX_VOUCHER_CAP:
        return None
    if (
        not math.isfinite(voucher.balance_before)
        or voucher.balance_before < voucher.amount_cap
    ):
        return None
    if voucher.seq <= 0 or voucher.layer_index < -1:
        return None
    if not hmac_network_ok(voucher.network, mesh_secret):
        return None
    if not is_public_hex(voucher.pubkey):
        return None
    if node_id_for_pubkey(voucher.pubkey) != voucher.payer:
        return None
    if payee_identities and not payee_matches(voucher, *payee_identities):
        return None

    payload = {
        "payer": voucher.payer,
        "payee": voucher.payee,
        "amount_cap": voucher.amount_cap,
        "balance_before": voucher.balance_before,
        "seq": voucher.seq,
        "release_id": voucher.release_id,
        "layer_index": voucher.layer_index,
        "network": voucher.network,
        "ts": voucher.ts,
        "nonce": voucher.nonce,
        "pubkey": voucher.pubkey,
    }
    if not ObserverKey.verify(voucher.pubkey, _canonical(payload), voucher.sig):
        return None
    return voucher


def _voucher_fields(value: CreditVoucher | dict | str) -> dict:
    if isinstance(value, CreditVoucher):
        return value.to_dict()
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        return json.loads(value)
    raise TypeError("нужен ваучер")


def make_credit_spend_receipt(
    mesh_secret: str,
    voucher: CreditVoucher | dict | str,
    signing_key,
) -> CreditSpendReceipt:
    """Подписать квитанцию об принятом ваучере от имени провайдера."""
    data = _voucher_fields(voucher)
    provider_pubkey = bytes(signing_key.verify_key).hex()
    payload = {
        "payer": str(data["payer"]).strip(),
        "provider": node_id_for_pubkey(provider_pubkey),
        "provider_pubkey": provider_pubkey,
        "payer_seq": int(data["seq"]),
        "voucher_sha256": hashlib.sha256(str(data["sig"]).encode("utf-8")).hexdigest(),
        "amount_cap": round(float(data["amount_cap"]), 6),
        "network": credit_network_tag(mesh_secret),
        "ts": int(time.time()),
        "nonce": uuid.uuid4().hex,
    }
    signature = base64.b64encode(signing_key.sign(_canonical(payload)).signature).decode(
        "ascii"
    )
    return CreditSpendReceipt(**payload, sig=signature)


def verify_credit_spend_receipt(
    value: CreditSpendReceipt | dict | str | None,
    mesh_secret: str,
    *,
    expected_payer: str = "",
    expected_voucher_sig: str = "",
) -> CreditSpendReceipt | None:
    """Проверить подпись провайдера, сеть и привязку к ваучеру."""
    if value is None:
        return None
    try:
        if isinstance(value, CreditSpendReceipt):
            data = value.to_dict()
        elif isinstance(value, str):
            data = json.loads(value)
        elif isinstance(value, dict):
            data = dict(value)
        else:
            return None
        receipt = CreditSpendReceipt(
            payer=str(data["payer"]).strip(),
            provider=str(data["provider"]).strip(),
            provider_pubkey=str(data["provider_pubkey"]).strip().lower(),
            payer_seq=int(data["payer_seq"]),
            voucher_sha256=str(data["voucher_sha256"]),
            amount_cap=float(data["amount_cap"]),
            network=str(data["network"]),
            ts=int(data["ts"]),
            nonce=str(data.get("nonce", "") or ""),
            sig=str(data.get("sig", "") or ""),
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None

    if abs(time.time() - receipt.ts) > MAX_VOUCHER_AGE_SECONDS:
        return None
    if receipt.payer_seq <= 0 or not receipt.nonce:
        return None
    if not math.isfinite(receipt.amount_cap) or receipt.amount_cap <= 0:
        return None
    if not hmac_network_ok(receipt.network, mesh_secret):
        return None
    if not is_public_hex(receipt.provider_pubkey):
        return None
    if node_id_for_pubkey(receipt.provider_pubkey) != receipt.provider:
        return None
    # В квитанции нет pubkey плательщика, поэтому проверяем форму R26-ID.
    if (
        len(receipt.payer) != 18
        or not receipt.payer.startswith("n-")
        or any(c not in "0123456789abcdef" for c in receipt.payer[2:])
    ):
        return None
    if expected_payer and receipt.payer != expected_payer:
        return None
    if expected_voucher_sig:
        expected_head = hashlib.sha256(
            expected_voucher_sig.encode("utf-8")
        ).hexdigest()
        if not hmac.compare_digest(receipt.voucher_sha256, expected_head):
            return None
    payload = {
        "payer": receipt.payer,
        "provider": receipt.provider,
        "provider_pubkey": receipt.provider_pubkey,
        "payer_seq": receipt.payer_seq,
        "voucher_sha256": receipt.voucher_sha256,
        "amount_cap": receipt.amount_cap,
        "network": receipt.network,
        "ts": receipt.ts,
        "nonce": receipt.nonce,
    }
    if not ObserverKey.verify(
        receipt.provider_pubkey, _canonical(payload), receipt.sig
    ):
        return None
    return receipt


def parse_credit_spend_receipt(
    value: CreditSpendReceipt | dict | str | None,
) -> CreditSpendReceipt | None:
    """Разобрать уже проверенную квитанцию без повторной проверки подписи."""
    if isinstance(value, CreditSpendReceipt):
        return value
    try:
        if isinstance(value, dict):
            data = value
        elif isinstance(value, str):
            data = json.loads(value)
        else:
            return None
        return CreditSpendReceipt(
            payer=str(data["payer"]).strip(),
            provider=str(data["provider"]).strip(),
            provider_pubkey=str(data["provider_pubkey"]).strip().lower(),
            payer_seq=int(data["payer_seq"]),
            voucher_sha256=str(data["voucher_sha256"]),
            amount_cap=float(data["amount_cap"]),
            network=str(data["network"]),
            ts=int(data["ts"]),
            nonce=str(data.get("nonce", "") or ""),
            sig=str(data.get("sig", "") or ""),
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


def hmac_network_ok(network: str, mesh_secret: str) -> bool:
    expected = _network_tag(mesh_secret)
    return len(network) == len(expected) and hashlib.sha256(network.encode()).digest() == hashlib.sha256(expected.encode()).digest()
