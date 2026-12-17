"""Автоматический подбор параметров под железо пользователя.

Простой режим не требует знания R-правил, портов и лимитов: приложение само
оценивает объём ОЗУ и свободное место, а затем выставляет безопасные значения.
"""
from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import time
from pathlib import Path

from .models import Settings

_GPU_CACHE: tuple[float, list[dict[str, float | int | str]]] | None = None
_GPU_CACHE_SECONDS = 30.0

_SPEED_PROFILES = {
    "auto": (0, 0),  # 0 = без искусственного ограничения
    "moderate": (2048, 1024),
    "slow": (512, 256),
}


def system_ram_gb() -> float:
    """Общий объём ОЗУ в ГБ (best effort; при ошибке — 8 ГБ)."""
    try:
        if os.name == "nt":
            class MemoryStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MemoryStatus()
            status.dwLength = ctypes.sizeof(MemoryStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return max(1.0, status.ullTotalPhys / 1024**3)
        elif hasattr(os, "sysconf"):
            pages = os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            if pages > 0 and page_size > 0:
                return max(1.0, pages * page_size / 1024**3)
    except Exception:
        pass
    return 8.0


def free_disk_gb(path: str | Path) -> float:
    try:
        return max(0.0, shutil.disk_usage(str(path)).free / 1024**3)
    except OSError:
        return 64.0


def detect_gpus() -> list[dict[str, float | int | str]]:
    """Список видеокарт через nvidia-smi (best effort, без обязательной CUDA)."""
    global _GPU_CACHE
    now = time.monotonic()
    if _GPU_CACHE is not None and now - _GPU_CACHE[0] < _GPU_CACHE_SECONDS:
        return [dict(item) for item in _GPU_CACHE[1]]
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    gpus: list[dict[str, float | int | str]] = []
    for line in result.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            index = int(parts[0])
            memory_mb = float(parts[2])
        except ValueError:
            continue
        if memory_mb <= 0:
            continue
        gpus.append(
            {
                "index": index,
                "name": parts[1] or f"GPU {index}",
                "vram_gb": round(memory_mb / 1024, 1),
            }
        )
    _GPU_CACHE = (now, [dict(item) for item in gpus])
    return gpus


def gpu_info(settings: Settings | None = None) -> dict[str, float | int | str] | None:
    """Выбранная GPU (gpu_device) или самая ёмкая из найденных."""
    gpus = detect_gpus()
    if not gpus:
        return None
    if settings is not None:
        wanted = int(getattr(settings, "gpu_device", -1))
        if wanted >= 0:
            for gpu in gpus:
                if int(gpu["index"]) == wanted:
                    return gpu
    return max(gpus, key=lambda item: float(item["vram_gb"]))


def vram_gb(settings: Settings | None = None) -> float:
    """Доступный бюджет VRAM: явный лимит пользователя или объём выбранной GPU."""
    if settings is not None:
        budget = float(getattr(settings, "vram_budget_gb", 0.0) or 0.0)
        if budget > 0:
            return budget
    info = gpu_info(settings)
    return float(info["vram_gb"]) if info else 0.0


def _ngl_for_vram(vram: float) -> int:
    """Сколько слоёв отдать GPU при авто-профиле (консервативная оценка)."""
    if vram <= 0:
        return 0
    if vram < 4:
        return 8
    if vram < 6:
        return 16
    if vram < 8:
        return 24
    if vram < 12:
        return 33
    if vram < 16:
        return 45
    return 99


def recommended(settings: Settings) -> dict[str, float | int]:
    ram = system_ram_gb()
    disk = free_disk_gb(settings.data_dir)
    usable = max(1, int(disk - 2))
    quota = max(5, min(500, int(disk * 0.6), usable))
    context = 4096 if ram < 8 else 8192 if ram < 32 else 16384
    gpu = gpu_info(settings)
    vram = vram_gb(settings)
    ngl = _ngl_for_vram(vram) if gpu or vram > 0 else 0
    return {
        "ram_gb": round(ram, 1),
        "disk_gb": round(disk, 1),
        "vram_gb": round(vram, 1) if vram > 0 else 0.0,
        "gpu_name": str(gpu["name"]) if gpu else "",
        "quota_gb": int(quota),
        "context": int(context),
        "ngl": int(ngl),
        "idle_minutes": 15,
    }


def speed_limits(profile: str) -> tuple[int, int]:
    """Лимиты ↓/↑ в КБ/с для выбранного простого профиля скорости."""
    return _SPEED_PROFILES.get(profile, _SPEED_PROFILES["auto"])


def context_for(profile: str, settings: Settings | None = None) -> tuple[int, int, int]:
    """Контекст, number of GPU layers и таймаут выгрузки для выбранного профиля."""
    if profile == "low":
        return 2048, 0, 5
    if profile == "high":
        return 16384, 99, 30
    rec = recommended(settings) if settings else {
        "context": 8192,
        "ngl": 0,
        "idle_minutes": 15,
    }
    return int(rec["context"]), int(rec["ngl"]), int(rec["idle_minutes"])


_MANAGED_ARG_FLAGS = frozenset(
    {"-c", "--ctx-size", "-ngl", "--n-gpu-layers", "--gpu-layers", "--main-gpu", "--tensor-split"}
)


def _flag_value(tokens: list[str], flags: set[str]) -> int | None:
    for position, token in enumerate(tokens):
        if token in flags and position + 1 < len(tokens):
            try:
                return int(tokens[position + 1])
            except ValueError:
                return None
        for flag in flags:
            if token.startswith(flag + "="):
                try:
                    return int(token.split("=", 1)[1])
                except ValueError:
                    return None
    return None


def _strip_managed_args(tokens: list[str]) -> list[str]:
    result: list[str] = []
    skip = False
    for token in tokens:
        if skip:
            skip = False
            continue
        if token in _MANAGED_ARG_FLAGS:
            skip = True
            continue
        if any(token.startswith(flag + "=") for flag in _MANAGED_ARG_FLAGS):
            continue
        result.append(token)
    return result


def llama_server_args(
    settings: Settings,
    *,
    context: int | None = None,
    ngl: int | None = None,
    base: str | None = None,
) -> str:
    """Собрать аргументы llama-server с учётом GPU-override из настроек.

    ``base=None`` — сгенерировать строку с нуля. Если передать текущую строку,
    управляемые флаги (контекст/слои/GPU) заменяются, а остальные сохраняются.
    """
    base_tokens = (base or "").split() if base is not None else []
    if context is None and base_tokens:
        context = _flag_value(base_tokens, {"-c", "--ctx-size"})
    if ngl is None and base_tokens:
        ngl = _flag_value(base_tokens, {"-ngl", "--n-gpu-layers", "--gpu-layers"})
    if context is None or ngl is None:
        auto_context, auto_ngl, _ = context_for(
            getattr(settings, "resource_profile", "auto") or "auto", settings
        )
        context = auto_context if context is None else context
        ngl = auto_ngl if ngl is None else ngl
    try:
        gpu_layers = int(getattr(settings, "gpu_layers", -1))
    except (TypeError, ValueError):
        gpu_layers = -1
    if gpu_layers >= 0:
        ngl = gpu_layers
    tokens = _strip_managed_args((base or "").split()) if base is not None else []
    args = tokens + ["-c", str(max(1, int(context))), "-ngl", str(max(0, int(ngl)))]
    try:
        device = int(getattr(settings, "gpu_device", -1))
    except (TypeError, ValueError):
        device = -1
    if device >= 0:
        args += ["--main-gpu", str(device)]
    split = str(getattr(settings, "tensor_split", "") or "").strip()
    if split:
        args += ["--tensor-split", split]
    return " ".join(args)


def apply_auto_settings(
    settings: Settings,
    *,
    quota_gb: int | None = None,
    speed: str = "auto",
    resources: str = "auto",
    mode: str = "distributed",
    remote: bool = True,
    api: bool = True,
) -> str:
    """Применить простой профиль. Возвращает короткую сводку для интерфейса."""
    rec = recommended(settings)
    quota = int(quota_gb) if quota_gb else int(rec["quota_gb"])
    settings.quota_gb = max(1, quota)
    down, up = _SPEED_PROFILES.get(speed, _SPEED_PROFILES["auto"])
    settings.download_limit_kbps = down
    settings.upload_limit_kbps = up
    context, ngl, idle = context_for(resources, settings)
    settings.llama_server_args = llama_server_args(
        settings, context=context, ngl=ngl, base=""
    )
    settings.unload_idle_minutes = idle
    settings.inference_mode = (
        mode if mode in ("openai", "llama-server", "distributed") else "distributed"
    )
    settings.capability_mode = "auto"
    settings.max_attachment_mb = 32
    settings.remote_nodes_allowed = bool(remote)
    settings.api_enabled = bool(api)
    settings.enable_dht = True
    settings.enable_upnp = True
    settings.webseeds_enabled = True
    settings.discovery_enabled = True
    settings.layer_node_enabled = True
    settings.layer_node_tls = True
    settings.simple_mode = True
    settings.speed_profile = speed
    settings.resource_profile = resources
    return auto_summary(settings)


def auto_summary(settings: Settings) -> str:
    rec = recommended(settings)
    context, ngl, _ = context_for(getattr(settings, "resource_profile", "auto") or "auto", settings)
    if int(getattr(settings, "gpu_layers", -1)) >= 0:
        ngl = int(settings.gpu_layers)
    down, up = getattr(settings, "download_limit_kbps", 0), getattr(settings, "upload_limit_kbps", 0)
    speed = "без ограничений" if not down and not up else f"↓{down} ↑{up} КБ/с"
    gpu = (
        f" · GPU {rec.get('gpu_name') or '—'} {float(rec.get('vram_gb', 0) or 0):.1f} ГБ"
        if float(rec.get("vram_gb", 0) or 0) > 0
        else " · GPU не найдена"
    )
    return (
        f"ОЗУ ~{rec['ram_gb']:.1f} ГБ · диск {int(settings.quota_gb)} ГБ "
        f"(свободно {rec['disk_gb']:.1f} ГБ){gpu} · контекст {context} токенов "
        f"· GPU-слои {ngl} · скорость {speed}"
    )
