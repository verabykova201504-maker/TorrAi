"""TRUST-02: подписанный экспорт/импорт кредитов и репутации.

Снапшот — JSON, подписанный локальным Ed25519-ключом наблюдателя
экспортирующего узла. Импорт:

- проверяет подпись против заявленного pubkey и самосертифицированность
  node_id (R26);
- никогда не перезаписывает локальные записи с лучшим/равным честным
  балансом: каждый узел импортируется только если его локальный баланс
  ниже экспортированного (записи — монотонные максимумы);
- не трогает локальный ключ и ваучеры: переносится только бухгалтерия
  репутации/кредитов, а не право подписи.
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
from dataclasses import dataclass

from .observer_key import ObserverKey, is_public_hex, node_id_for_pubkey

KIND = "torr-ai-trust-export-v1"
MAX_EXPORT_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class TrustExport:
    node_id: str
    pubkey: str
    exported_at: float
    balance_earned: float
    balance_spent: float
    records: tuple[dict, ...]
    signature: str = ""

    def payload(self) -> dict:
        return {
            "kind": KIND,
            "node_id": self.node_id,
            "pubkey": self.pubkey,
            "exported_at": self.exported_at,
            "balance_earned": self.balance_earned,
            "balance_spent": self.balance_spent,
            "records": list(self.records),
        }

    def to_dict(self) -> dict:
        data = self.payload()
        data["signature"] = self.signature
        return data


def _canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign_trust_export(export: TrustExport, signing_key) -> TrustExport:
    """Подписать экспорт ключом наблюдателя (возвращает копию с подписью)."""
    derived = bytes(signing_key.verify_key).hex()
    if derived != export.pubkey:
        raise ValueError("pubkey экспорта не совпадает с ключом подписи")
    if node_id_for_pubkey(export.pubkey) != export.node_id:
        raise ValueError("node_id экспорта не самосертифицирован (R26)")
    signature = base64.b64encode(
        signing_key.sign(_canonical(export.payload())).signature
    ).decode("ascii")
    return TrustExport(
        node_id=export.node_id,
        pubkey=export.pubkey,
        exported_at=export.exported_at,
        balance_earned=export.balance_earned,
        balance_spent=export.balance_spent,
        records=export.records,
        signature=signature,
    )


def verify_trust_export(data: object) -> TrustExport:
    """Проверить структуру и подпись экспорта; вернуть типизированный снапшот."""
    if isinstance(data, (bytes, bytearray)):
        if len(data) > MAX_EXPORT_BYTES:
            raise ValueError("файл экспорта слишком большой")
        text = bytes(data).decode("utf-8")
        data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("экспорт должен быть JSON-объектом")
    if data.get("kind") != KIND:
        raise ValueError("неподдерживаемый вид экспорта доверия")
    pubkey = str(data.get("pubkey") or "").strip().lower()
    node_id = str(data.get("node_id") or "").strip()
    signature = str(data.get("signature") or "").strip()
    if not is_public_hex(pubkey):
        raise ValueError("некорректный pubkey в экспорте")
    if node_id_for_pubkey(pubkey) != node_id:
        raise ValueError("node_id не самосертифицирован (R26)")
    if not signature:
        raise ValueError("экспорт без подписи")
    records_raw = data.get("records")
    if not isinstance(records_raw, list) or len(records_raw) > 100_000:
        raise ValueError("некорректный список записей репутации")
    records: list[dict] = []
    for item in records_raw:
        if not isinstance(item, dict):
            raise ValueError("запись репутации должна быть JSON-объектом")
        records.append(dict(item))
    export = TrustExport(
        node_id=node_id,
        pubkey=pubkey,
        exported_at=float(data.get("exported_at") or 0.0),
        balance_earned=float(data.get("balance_earned") or 0.0),
        balance_spent=float(data.get("balance_spent") or 0.0),
        records=tuple(records),
        signature=signature,
    )
    if not ObserverKey.verify(pubkey, _canonical(export.payload()), signature):
        raise ValueError("подпись экспорта не проходит проверку")
    return export


def apply_trust_export(ledger, export: TrustExport) -> dict[str, int]:
    """Импортировать снапшот в ledger: только улучшения балансов узлов.

    Локальная запись перезаписывается только если экспортированный баланс
    (earned - spent) строго выше локального. Свой собственный узел при
    импорте чужого снапшота не трогается.
    """
    applied = 0
    skipped = 0
    for raw in export.records:
        address = str(raw.get("address") or "").strip()
        if not address:
            skipped += 1
            continue
        earned = float(raw.get("credits_earned") or 0.0)
        spent = float(raw.get("credits_spent") or 0.0)
        incoming_balance = earned - spent
        with ledger._lock:  # noqa: SLF001 - тот же пакет trust
            local = ledger._load(node_key_for(address))
            local_balance = float(local.credits_earned or 0.0) - float(local.credits_spent or 0.0)
        if incoming_balance <= local_balance:
            skipped += 1
            continue
        record = ledger._load(node_key_for(address))
        record.credits_earned = earned
        record.credits_spent = spent
        if raw.get("successes") is not None:
            record.successes = int(raw.get("successes") or 0)
        if raw.get("failures") is not None:
            record.failures = int(raw.get("failures") or 0)
        if raw.get("last_seen") is not None:
            record.last_seen = float(raw.get("last_seen") or record.last_seen)
        if raw.get("last_failure"):
            record.last_failure = str(raw.get("last_failure"))[:200]
        ledger._save(record, address, str(raw.get("node_id") or ""))
        applied += 1
    return {"applied": applied, "skipped": skipped}


def node_key_for(address: str) -> str:
    from .reputation import node_key

    return node_key(address)


def build_trust_export(ledger, observer_key: ObserverKey, exported_at: float | None = None) -> TrustExport:
    """Собрать подписанный снапшот текущего ledger ключом наблюдателя."""
    with ledger._lock:  # noqa: SLF001
        totals = ledger.conn.execute(
            "SELECT SUM(credits_earned) AS earned, SUM(credits_spent) AS spent FROM node_reputation"
        ).fetchone()
        rows = ledger.conn.execute(
            "SELECT address, node_id, successes, failures, credits_earned, "
            "credits_spent, last_seen, last_failure FROM node_reputation"
        ).fetchall()
    records = tuple(
        {
            "address": str(row["address"] or ""),
            "node_id": str(row["node_id"] or ""),
            "successes": int(row["successes"] or 0),
            "failures": int(row["failures"] or 0),
            "credits_earned": float(row["credits_earned"] or 0.0),
            "credits_spent": float(row["credits_spent"] or 0.0),
            "last_seen": float(row["last_seen"] or 0.0),
            "last_failure": str(row["last_failure"] or ""),
        }
        for row in rows
    )
    unsigned = TrustExport(
        node_id=node_id_for_pubkey(observer_key.public_hex),
        pubkey=observer_key.public_hex,
        exported_at=time.time() if exported_at is None else float(exported_at),
        balance_earned=float(totals["earned"] or 0.0),
        balance_spent=float(totals["spent"] or 0.0),
        records=records,
    )
    return sign_trust_export(unsigned, observer_key.signing_key)


__all__ = [
    "KIND",
    "MAX_EXPORT_BYTES",
    "TrustExport",
    "sign_trust_export",
    "verify_trust_export",
    "apply_trust_export",
    "build_trust_export",
]
