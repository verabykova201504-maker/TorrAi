"""R5: quota, sparse preallocation, HF-compatible cache layout, hardlink seeding."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import struct
from pathlib import Path

from ..core.models import FileInfo, LayerInfo, Manifest, Settings
from ..core.paths import safe_relative_path
from ..core.pieces import piece_count

_GGUF_MAGIC = b"GGUF"
# Имена типов тензоров GGML (ggml.h; те же коды, что в inference/gguf.py).
_GGUF_DTYPE_NAMES = {
    0: "F32",
    1: "F16",
    2: "Q4_0",
    3: "Q4_1",
    6: "Q5_0",
    7: "Q5_1",
    8: "Q8_0",
    9: "Q8_1",
    10: "Q2_K",
    11: "Q3_K",
    12: "Q4_K",
    13: "Q5_K",
    14: "Q6_K",
    30: "BF16",
}
_FSCTL_SET_SPARSE = 0x000900C4


def _extend_sparse_windows(path: Path, size: int) -> None:
    """Расширить NTFS-файл через Win32 SetEndOfFile, сохранив sparse-признак.

    ``file.truncate()`` на Windows выделяет все кластеры под нули, поэтому для
    разреженного резервирования используется нативный Handle API.
    """
    import ctypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateFileW(
        str(path),
        0x40000000,  # GENERIC_WRITE
        0x00000001 | 0x00000002,  # FILE_SHARE_READ | FILE_SHARE_WRITE
        None,
        3,  # OPEN_EXISTING
        0x00000080,  # FILE_ATTRIBUTE_NORMAL
        0,
    )
    if handle == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_last_error(), "не удалось открыть файл для sparse-резерва")
    try:
        returned = ctypes.c_ulong()
        if not kernel32.DeviceIoControl(
            handle, _FSCTL_SET_SPARSE, None, 0, None, 0, ctypes.byref(returned), None
        ):
            raise OSError(ctypes.get_last_error(), "не удалось пометить файл разреженным")
        position = ctypes.c_longlong(size)
        if not kernel32.SetFilePointerEx(handle, position, None, 0):
            raise OSError(ctypes.get_last_error(), "не удалось установить размер файла")
        if not kernel32.SetEndOfFile(handle):
            raise OSError(ctypes.get_last_error(), "не удалось расширить разреженный файл")
    finally:
        kernel32.CloseHandle(handle)


def import_recommendations(total_size: int) -> dict[str, int]:
    """MODEL-09: рекомендуемые размер куска и число слоёв по полному размеру модели.

    Мелкие модели режутся мельче (быстрее докачка отдельных кусков),
    крупные — крупнее (меньше оверхед на кусок при достаточной сети).
    """
    size = max(0, int(total_size or 0))
    mib = 1024 * 1024
    if size < 256 * mib:
        piece_mb, layers = 1, 8
    elif size < 2 * 1024 * mib:
        piece_mb, layers = 4, 16
    elif size < 8 * 1024 * mib:
        piece_mb, layers = 16, 32
    else:
        piece_mb, layers = 32, 64
    return {
        "piece_mb": piece_mb,
        "piece_size": piece_mb * mib,
        "layers": layers,
    }


def build_synthetic_layer_map(total_size: int, piece_size: int, count: int = 32) -> list[LayerInfo]:
    if total_size <= 0 or piece_size <= 0:
        return []
    piece_count = max(1, (total_size + piece_size - 1) // piece_size)
    count = max(1, min(count, piece_count))
    layers: list[LayerInfo] = []
    per = (piece_count + count - 1) // count
    for i in range(count):
        start = i * per
        end = min(start + per - 1, piece_count - 1)
        if start > end:
            break
        name = "tok_embeddings.weight" if i == 0 else ("output.weight" if i == count - 1 else f"blk.{i-1:02d}.attn.norm.weight")
        # Последний слой может покрывать куски частично: размер нельзя
        # завышать относительно реального файла, иначе хеш слоя не сойдётся.
        size = min((end - start + 1) * piece_size, max(0, total_size - start * piece_size))
        layers.append(LayerInfo(i, name, size, start, end, offset=start * piece_size))
    return layers


def _read_value(fh, value_type: int, depth: int = 0):
    """Read one GGUF metadata value; returns a simple python value."""
    if value_type in (0, 1, 2, 3, 7):
        return struct.unpack("<B", fh.read(1))[0]
    if value_type in (4, 5, 6):
        fmt = {4: "<I", 5: "<i", 6: "<f"}[value_type]
        return struct.unpack(fmt, fh.read(4))[0]
    if value_type in (10, 11, 12):
        fmt = {10: "<Q", 11: "<q", 12: "<d"}[value_type]
        return struct.unpack(fmt, fh.read(8))[0]
    if value_type == 8:
        size = struct.unpack("<Q", fh.read(8))[0]
        return fh.read(size).decode("utf-8", "replace")
    if value_type == 9 and depth < 3:
        elem_type, count = struct.unpack("<IQ", fh.read(12))
        # BETA: кап обязан покрывать словари больших моделей (Qwen 151936,
        # Gemma 256k токенов) — при меньшем капе поток рассинхронизируется.
        take = min(count, 1_000_000)
        # PERF-03: числовые массивы (scores, token_type) читаем одним блоком,
        # а не по элементу — на словарях в 50k+ токенов это ~0.5 c на заголовок.
        bulk_fmt = {4: "I", 5: "i", 6: "f"}.get(elem_type)
        if bulk_fmt is not None:
            raw = fh.read(take * struct.calcsize("<" + bulk_fmt))
            if len(raw) < take * struct.calcsize("<" + bulk_fmt):
                raise ValueError("неожиданный конец GGUF при чтении массива")
            return list(struct.unpack(f"<{take}{bulk_fmt}", raw))
        return [_read_value(fh, elem_type, depth + 1) for _ in range(take)]
    raise ValueError(f"неизвестный тип GGUF {value_type}")


def _read_string(fh) -> str:
    size = struct.unpack("<Q", fh.read(8))[0]
    if size > 1024 * 1024:
        raise ValueError("слишком длинное имя тензора")
    return fh.read(size).decode("utf-8", "replace")


def read_gguf_value(fh, value_type: int, depth: int = 0):
    """Public wrapper for GGUF metadata values, reused by the tensor loader."""
    return _read_value(fh, value_type, depth)


def read_gguf_string(fh) -> str:
    """Public wrapper for GGUF length-prefixed strings."""
    return _read_string(fh)


def gguf_data_offset(header_end: int) -> int:
    """GGUF v3 aligns tensor data to 32 bytes after the header."""
    return (header_end + 31) & ~31


def hash_file_region(path: str | Path, offset: int, size: int, chunk_size: int = 4 * 1024 * 1024) -> str:
    """SHA-256 заданного диапазона файла без загрузки всего файла в память."""
    digest = hashlib.sha256()
    remaining = max(0, int(size))
    with open(path, "rb") as fh:
        fh.seek(max(0, int(offset)))
        while remaining > 0:
            block = fh.read(min(chunk_size, remaining))
            if not block:
                break
            digest.update(block)
            remaining -= len(block)
    return digest.hexdigest()


def hash_layer_bytes(path: str | Path, layer: LayerInfo, piece_size: int) -> str:
    """Вычислить SHA-256 слоя из локального кэша для подписанного манифеста."""
    # TEST-01: слой адресуется своим байтовым offset (parse_gguf_layers),
    # легаси-манифесты без offset падают обратно на piece-выровненный старт.
    offset = getattr(layer, "offset", 0) or layer.piece_start * max(1, piece_size)
    return hash_file_region(path, offset, layer.size)


def partial_keep_ranges(
    model_path: str | Path, budget_bytes: int, total_size: int | None = None
) -> list[tuple[int, int]]:
    """TEST-09: диапазоны файла для разрежённого «кусочка» модели.

    Всегда сохраняются заголовок и обязательные тензоры (embedding, output,
    output_norm — без них локальный forward невозможен), затем группы
    блоков ``blk.N`` целиком по возрастанию offset, пока влезают в бюджет.
    Возвращает отсортированные непересекающиеся ``[start, end)`` диапазоны;
    ``ValueError``/ошибки парсинга пробрасываются вызывающему (fallback —
    прежнее поведение префиксом).
    """
    import re as _re

    from ..inference.gguf import BLOCK_BYTES, ITEMSIZE, K_BLOCK_BYTES, GgufFile

    info = GgufFile(model_path)
    # TEST-09: при стриминговом импорте probe-файл — только префикс будущего
    # файла; клиппим по полному размеру, а не по размеру probe.
    file_size = int(total_size) if total_size else Path(model_path).stat().st_size

    def tensor_bytes(tensor) -> int:
        count = 1
        for dim in tensor.dims:
            count *= int(dim)
        if tensor.dtype in ITEMSIZE:
            return count * ITEMSIZE[tensor.dtype]
        if tensor.dtype in BLOCK_BYTES:
            return -(-count // 32) * BLOCK_BYTES[tensor.dtype]
        if tensor.dtype in K_BLOCK_BYTES:
            return -(-count // 256) * K_BLOCK_BYTES[tensor.dtype]
        return 0

    mandatory = {
        "token_embd.weight",
        "tok_embeddings.weight",
        "embeddings.weight",
        "output.weight",
        "lm_head.weight",
        "output_norm.weight",
    }
    ranges: list[tuple[int, int]] = [(0, int(info.data_offset))]
    total = int(info.data_offset)
    groups: dict[int, list[tuple[int, int]]] = {}
    for name, tensor in info.tensors.items():
        start = int(info.data_offset) + int(tensor.offset)
        end = min(start + tensor_bytes(tensor), file_size)
        if end <= start:
            continue
        if name in mandatory:
            ranges.append((start, end))
            total += end - start
            continue
        match = _re.match(r"blk\.(\d+)\.", name)
        if match:
            groups.setdefault(int(match.group(1)), []).append((start, end))
    spans: list[tuple[int, int]] = []
    for group_ranges in groups.values():
        spans.append((min(s for s, _e in group_ranges), max(e for _s, e in group_ranges)))
    for start, end in sorted(spans):
        if total + (end - start) > budget_bytes:
            continue
        ranges.append((start, end))
        total += end - start
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return [(s, e) for s, e in merged if e > s]


def _read_gguf_tensor_index(
    path: str | Path,
) -> tuple[list[tuple[str, int, int]], int, dict[str, object]]:
    """Индекс тензоров GGUF: ``(имя, dtype, абсолютное смещение)``, граница данных, метаданные."""
    path = Path(path)
    with open(path, "rb") as fh:
        if fh.read(4) != _GGUF_MAGIC:
            raise ValueError("не GGUF файл")
        version = struct.unpack("<I", fh.read(4))[0]
        if version != 3:
            raise ValueError(f"неподдерживаемая версия GGUF: {version}")
        tensor_count, kv_count = struct.unpack("<QQ", fh.read(16))
        metadata: dict[str, object] = {}
        for _ in range(kv_count):
            key = _read_string(fh)
            value_type = struct.unpack("<I", fh.read(4))[0]
            metadata[key] = _read_value(fh, value_type)
        raw: list[tuple[str, int, int]] = []
        for _ in range(tensor_count):
            name = _read_string(fh)
            n_dims = struct.unpack("<I", fh.read(4))[0]
            fh.read(8 * n_dims)
            dtype = struct.unpack("<I", fh.read(4))[0]
            offset = struct.unpack("<Q", fh.read(8))[0]
            raw.append((name, dtype, offset))
        data_offset = gguf_data_offset(fh.tell())
    tensors = [(name, dtype, data_offset + offset) for name, dtype, offset in raw]
    return tensors, data_offset, metadata


def gguf_tensor_summary(path: str | Path) -> dict[str, object]:
    """Сводка по тензорам GGUF для проверок импорта (MODEL-03).

    Неизвестные коды dtype не ошибка карты слоёв: вызывающий код логирует
    предупреждение, а смещения по-прежнему используются.
    """
    tensors, data_offset, metadata = _read_gguf_tensor_index(path)
    counts: dict[str, int] = {}
    unknown: set[int] = set()
    for _name, dtype, _offset in tensors:
        label = _GGUF_DTYPE_NAMES.get(dtype)
        if label is None:
            unknown.add(dtype)
            label = f"unknown({dtype})"
        counts[label] = counts.get(label, 0) + 1
    return {
        "tensors": len(tensors),
        "dtypes": counts,
        "unknown_dtypes": sorted(unknown),
        "file_type": metadata.get("general.file_type"),
        "data_offset": data_offset,
        "first_tensor_offset": min((off for _n, _d, off in tensors), default=None),
    }


def parse_gguf_layers(
    path: str | Path, piece_size: int, total_size: int | None = None
) -> list[LayerInfo]:
    """Parse GGUF tensor offsets and group them into layers (R7 layer map).

    ``total_size`` задаёт полный размер модели, когда на диске лежит только
    выделенный префикс (частичная загрузка по ссылке). Без него берётся размер
    файла. Смещения и размеры проверяются (MODEL-03): тензор вне
    ``[data_offset, total)`` или пустой слой — ``ValueError`` (вызывающий код
    уходит в синтетическую карту с предупреждением в логе).
    """
    path = Path(path)
    tensors, data_offset, _metadata = _read_gguf_tensor_index(path)
    if not tensors:
        raise ValueError("в GGUF нет тензоров")
    total = int(total_size) if total_size and total_size > 0 else path.stat().st_size
    for name, _dtype, offset in tensors:
        if offset < data_offset:
            raise ValueError(f"тензор {name} начинается в заголовке GGUF (смещение {offset})")
        if offset >= total:
            raise ValueError(f"тензор {name} выходит за размер файла (смещение {offset} из {total})")

    grouped: dict[int, int] = {}
    names: dict[int, str] = {}
    for name, _dtype, offset in tensors:
        match = re.search(r"blk\.(\d+)\.", name)
        idx = int(match.group(1)) if match else (-1 if "embed" in name.lower() else 10**6)
        grouped[idx] = min(grouped.get(idx, offset), offset)
        names.setdefault(idx, name)
    ordered = sorted(grouped)
    result: list[LayerInfo] = []
    sizes: dict[int, int] = {}
    offsets: dict[int, int] = {}
    # OPS-05: тензоры в настоящих GGUF не обязаны идти в логическом порядке
    # (output_norm может лежать перед блоками) — диапазоны считаем по смещениям.
    # TEST-01: первая по смещению группа начинается с 0 (включая заголовок
    # GGUF) — иначе заголовок не принадлежит ни одному слою, и файл,
    # собранный из слоёв на другом узле, не сходится по хешу куска.
    by_offset = sorted(ordered, key=lambda idx: grouped[idx])
    ends: dict[int, int] = {}
    for position, idx in enumerate(by_offset):
        start_offset = 0 if position == 0 else grouped[idx]
        end_offset = grouped[by_offset[position + 1]] if position + 1 < len(by_offset) else total
        sizes[idx] = end_offset - start_offset
        offsets[idx] = start_offset
        ends[idx] = end_offset
        if sizes[idx] <= 0:
            raise ValueError(f"пустой слой GGUF: {names[idx]} (размер {sizes[idx]})")
    last_piece = max(piece_count(total, piece_size) - 1, 0)
    for i, idx in enumerate(ordered):
        # Диапазон кусков считаем по тензорным данным (grouped..end), а не по
        # полному размеру с заголовком: иначе первый слой «захватывает»
        # чужие куски (регрессия IntegrityFixesTests).
        piece_start = min(grouped[idx] // piece_size, last_piece)
        piece_end = min(max(ends[idx] - 1, grouped[idx]) // piece_size, last_piece)
        piece_end = max(piece_end, piece_start)
        result.append(LayerInfo(i, names[idx], sizes[idx], piece_start, piece_end, offset=offsets[idx]))
    return result


def storage_root(settings: Settings) -> Path:
    """Корень кэша с учётом выбранного HDD/SSD-каталога.

    Путь вычисляется при создании ``StorageManager``; смена папки в настройках
    применяется после перезапуска, чтобы не терять уже открытые файлы.
    """
    tier = str(getattr(settings, "storage_tier", "auto") or "auto").lower()
    if tier == "hdd":
        folder = str(getattr(settings, "data_dir_hdd", "") or "").strip()
        if folder:
            return Path(folder).expanduser()
    elif tier == "ssd":
        folder = str(getattr(settings, "data_dir_ssd", "") or "").strip()
        if folder:
            return Path(folder).expanduser()
    return Path(settings.data_dir)


class StorageManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.root = storage_root(settings)
        self.model_cache = self.root / settings.model_cache
        self.torrent_dir = self.root / settings.torrent_dir
        self.seed_dir = self.root / settings.seed_dir
        self.quarantine = self.root / "quarantine"
        self.state_db = self.root / settings.state_db
        for folder in (self.model_cache, self.torrent_dir, self.seed_dir, self.quarantine, self.state_db.parent):
            folder.mkdir(parents=True, exist_ok=True)

    def release_dir(self, release_id: str, version: str = "snapshots") -> Path:
        """Корень релиза ``.../models--<id>/snapshots`` (MODEL-04).

        Имя торрента — ``torrent_root_name(release_dir)`` (``snapshots``),
        файлы внутри — ``model/<name>``; см. ``torr_ai.core.paths``.
        """
        safe = re.sub(r"[^A-Za-z0-9_.\-]", "_", release_id)
        return self.model_cache / f"models--{safe}" / version

    def missing_bytes(self, manifest: Manifest) -> int:
        """Недостающие байты файлов манифеста на диске (ERR-02).

        Уже лежащие файлы (в т.ч. sparse после перезапуска) не участвуют в
        квотной проверке повторно: для полной копии — 0, для свежего импорта —
        полный ``total_size``.
        """
        total = 0
        base = self.release_dir(manifest.release_id)
        for info in manifest.files:
            try:
                target = safe_relative_path(base, info.path)
            except ValueError:
                total += max(0, int(info.size))
                continue
            try:
                present = target.stat().st_size if target.exists() else 0
            except OSError:
                present = 0
            total += max(0, int(info.size) - present)
        return total

    def reserve(self, manifest: Manifest, *, check_quota: bool = True) -> str:
        # ERR-02: квота проверяется по недостающим байтам без учёта своих
        # файлов релиза — иначе повторный reserve полной копии считал её
        # размер дважды и падал по R5 при загрузке уже скачанных релизов.
        if check_quota:
            ok, reason = self.quota_ok(
                self.missing_bytes(manifest), release_id=manifest.release_id
            )
            if not ok:
                raise RuntimeError(reason)
        target_dir = self.release_dir(manifest.release_id)
        target_dir.mkdir(parents=True, exist_ok=True)
        for info in manifest.files:
            target = safe_relative_path(target_dir, info.path)
            target.parent.mkdir(parents=True, exist_ok=True)
            created = not target.exists()
            if created or target.stat().st_size < info.size:
                if created:
                    with open(target, "wb"):
                        pass
                if os.name == "nt":
                    try:
                        _extend_sparse_windows(target, info.size)
                    except OSError:
                        with open(target, "r+b") as fh:
                            fh.truncate(info.size)
                else:
                    with open(target, "r+b") as fh:
                        fh.truncate(info.size)  # sparse on ext4: R5 without wasting space
        return str(target_dir)

    def used_bytes(self, exclude_release_id: str = "") -> int:
        """Занятое место в кэше моделей (без учёта указанного релиза)."""
        total = 0
        excluded = self.release_dir(exclude_release_id).resolve() if exclude_release_id else None
        for path in self.model_cache.rglob("*"):
            try:
                if not path.is_file():
                    continue
                if excluded is not None and excluded in path.resolve().parents:
                    continue
                total += path.stat().st_size
            except OSError:
                continue
        return total

    def quota_ok(
        self, required: int, release_id: str = ""
    ) -> tuple[bool, str]:
        from ..core.rules import quota_ok

        used = self.used_bytes(release_id)
        return quota_ok(
            self.settings,
            required,
            shutil.disk_usage(self.root).free,
            used_bytes=used,
            replace_bytes=0,
        )

    def hardlink_view(self, manifest: Manifest) -> str:
        """R5/R6 (MODEL-07): вид для сидинга без копирования байтов.

        Hardlink-вариант делит inode с кэшем: chmod по нему сделал бы
        read-only и сам кэш, поэтому read-only выставляется только на
        fallback-копиях (кросс-устройство), где файл отдельный.
        """
        source = self.release_dir(manifest.release_id)
        dest = self.seed_dir / re.sub(r"[^A-Za-z0-9_.\-]", "_", manifest.release_id)
        dest.mkdir(parents=True, exist_ok=True)
        for info in manifest.files:
            src, dst = safe_relative_path(source, info.path), safe_relative_path(dest, info.path)
            if not src.exists():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                if dst.stat().st_size == src.stat().st_size:
                    continue
                try:
                    os.chmod(dst, stat.S_IWRITE)
                except OSError:
                    pass
                dst.unlink()
            try:
                os.link(src, dst)
            except OSError:
                shutil.copy2(src, dst)
                try:
                    os.chmod(dst, stat.S_IREAD)
                except OSError:
                    pass
        return str(dest)

    def delete_release(self, release_id: str) -> dict[str, object]:
        """MODEL-10: полностью удалить кэш релиза, seed-вид и .torrent-файл.

        Read-only fallback-копии hardlink-вида сначала делаются записываемыми,
        иначе удаление на Windows падает с PermissionError.
        """
        def _rmtree_writable(target: Path) -> None:
            if not target.exists():
                return
            for root, _dirs, files in os.walk(target):
                for name in files:
                    try:
                        os.chmod(Path(root) / name, stat.S_IWRITE)
                    except OSError:
                        pass
            shutil.rmtree(target, ignore_errors=True)

        def _dir_bytes(target: Path) -> int:
            if target.is_file():
                return target.stat().st_size
            if not target.is_dir():
                return 0
            return sum(p.stat().st_size for p in target.rglob("*") if p.is_file())

        safe = re.sub(r"[^A-Za-z0-9_.\-]", "_", release_id)
        parent = self.model_cache / f"models--{safe}"
        targets = [parent, self.seed_dir / safe, self.torrent_path(release_id)]
        freed = sum(_dir_bytes(target) for target in targets)
        removed: list[str] = []
        for target in targets:
            if target.is_dir():
                _rmtree_writable(target)
                removed.append(str(target))
            elif target.is_file():
                try:
                    os.chmod(target, stat.S_IWRITE)
                except OSError:
                    pass
                target.unlink(missing_ok=True)
                removed.append(str(target))
        return {"bytes_freed": freed, "removed": removed}

    def torrent_path(self, release_id: str) -> Path:
        return self.torrent_dir / f"{re.sub(r'[^A-Za-z0-9_.\-]', '_', release_id)}.torrent"

    def save_torrent_bytes(self, release_id: str, data: bytes) -> Path:
        path = self.torrent_path(release_id)
        path.write_bytes(data)
        return path

    def free_bytes(self) -> int:
        return shutil.disk_usage(self.root).free
