"""Normative rules R1-R19 of TorrAi (see docs/RULES.md)."""
from __future__ import annotations

from collections import Counter

from .models import LayerInfo, Manifest, PeerInfo, PieceStatus, Settings, TorrentEntry
from .pieces import piece_indices

RULES: dict[str, str] = {
    "R1": "Файл попадает в рабочий кэш только после SHA-256 каждого куска и проверки подписи манифеста.",
    "R2": "Непроверенное → карантин; кнопка Run неактивна.",
    "R3": "Ключ каталога зашит в конфиг; публикация пользователя требует явного согласия.",
    "R4": "Токенизатор, конфиг и версия квантования проверяются так же, как веса.",
    "R5": "Квота на диске; запись только в sandbox; сидинг через hardlink/read-only view.",
    "R6": "Раздача только после полной проверки; лимит upload ~85% канала.",
    "R7": "Приоритет: критический путь (эмбеддинг/голова), затем редкие слои.",
    "R8": "Run только если все критичные слои локальны или доступны у надёжных пиров.",
    "R9": "Удалённые слои только по шифрованному каналу с HMAC; RPC-порт не наружу.",
    "R10": "Ограничение remote-переходов и budgets задержки на токен.",
    "R11": "KV-cache живёт на узле-владельце диапазона; план слоёв фиксирован на запрос.",
    "R12": "Игнорировать пиров с чужим хешем; бан за фальшивые объявления; уважать лицензии.",
    "R13": "Чат только с моделью в статусе ГОТОВА и с проверенной подписью.",
    "R14": "Streaming obligatory: первый токен как можно раньше.",
    "R15": "Stop реально прерывает генерацию в рантайме.",
    "R16": "Потеря удалённого слоя → пауза и пометка неполного ответа.",
    "R17": "Контекст сессии привязан к версии модели; смена модели — новая сессия.",
    "R18": "Промпты не уходят в каталог/телеметрию; удалённым узлам передаются только активации.",
    "R19": "Авто-выгрузка модели по простоя с предупреждением.",
}


def is_blocked_release(manifest: Manifest, settings: Settings) -> bool:
    """TRUST-03: релиз в takedown-списке (по release_id или infohash)."""
    blocked = {str(item).strip().lower() for item in (getattr(settings, "blocked_releases", []) or [])}
    if not blocked:
        return False
    return (
        str(manifest.release_id or "").strip().lower() in blocked
        or str(manifest.infohash or "").strip().lower() in blocked
    )


def can_seed(entry: TorrentEntry, settings: Settings | None = None) -> tuple[bool, str]:
    if entry.verification is not None and not entry.verification.ok:
        return False, "R6: раздача запрещена для непроверенного релиза"
    if entry.progress < 0.999:
        return False, "R6: раздача начинается после полной проверки"
    # R12 (MODEL-07): NC/gated/proprietary лицензии не раздаются публично,
    # даже если локально модель полностью проверена.
    allowed, reason = check_license(entry.manifest)
    if not allowed:
        return False, reason
    # TRUST-03: takedown-список блокирует раздачу независимо от лицензии.
    if settings is not None and is_blocked_release(entry.manifest, settings):
        return False, "R12: релиз заблокирован (takedown)"
    return True, ""


def can_run(entry: TorrentEntry, settings: Settings, peers: list[PeerInfo] | None = None) -> tuple[bool, str]:
    if entry.verification is None or not entry.verification.ok:
        return False, "R13: модель без проверенной подписи не запускается"
    if not entry.manifest.layers:
        return entry.progress >= 0.999, "" if entry.progress >= 0.999 else "R8: модель не докачана"
    missing: list[str] = []
    for layer in entry.manifest.layers:
        if not layer.critical:
            continue
        indices = list(piece_indices(layer.piece_start, layer.piece_end, len(entry.pieces)))
        local = bool(indices) and all(entry.pieces[i] == PieceStatus.VERIFIED for i in indices)
        remote_ok = False
        if not local:
            holders = set(layer.holders)
            if peers:
                holders |= {p.address for p in peers if layer.index in p.layers and p.latency_ms < settings.remote_layer_timeout_ms}
            remote_ok = bool(holders) and len(holders) <= settings.max_remote_hops
        if not local and not remote_ok:
            missing.append(layer.name)
    if missing:
        return False, "R8: нет критических слоёв: " + ", ".join(missing[:4])
    return True, ""


def download_order(layers: list[LayerInfo], peers: list[PeerInfo]) -> list[int]:
    """R7: critical path first, then rarest-first."""
    if not layers:
        return []
    holders = Counter()
    for peer in peers:
        for idx in peer.layers:
            holders[idx] += 1
    critical = [l.index for l in layers if l.critical]
    rest = [l.index for l in layers if not l.critical]
    rest.sort(key=lambda i: (holders.get(i, 0), i))
    return critical + rest


def check_license(manifest: Manifest) -> tuple[bool, str]:
    lic = manifest.license.upper()
    if any(tag in lic for tag in ("NC", "NON-COMMERCIAL", "GATED", "PROPRIETARY")):
        return False, "R12: лицензия ограничивает публичное распространение"
    return True, ""


def quota_ok(
    settings: Settings,
    required_bytes: int,
    available_bytes: int,
    *,
    used_bytes: int = 0,
    replace_bytes: int = 0,
) -> tuple[bool, str]:
    required = max(0, int(required_bytes))
    per_model = float(getattr(settings, "per_model_quota_gb", 0.0) or 0.0)
    if per_model > 0 and required > per_model * 1024**3:
        return False, "R5: релиз больше лимита на одну модель"
    tier = str(getattr(settings, "storage_tier", "auto") or "auto").lower()
    quota_gb = float(settings.quota_gb)
    if tier == "hdd" and float(getattr(settings, "quota_hdd_gb", 0.0) or 0.0) > 0:
        quota_gb = float(settings.quota_hdd_gb)
    elif tier == "ssd" and float(getattr(settings, "quota_ssd_gb", 0.0) or 0.0) > 0:
        quota_gb = float(settings.quota_ssd_gb)
    quota = int(quota_gb * 1024**3)
    if required > quota:
        return False, "R5: модель больше выделенной квоты"
    occupied = max(0, int(used_bytes) - int(replace_bytes))
    if required + occupied > quota:
        return False, "R5: квота диска исчерпана с учётом уже скачанных моделей"
    if required > available_bytes:
        return False, "R5: недостаточно свободного места на диске"
    return True, ""
