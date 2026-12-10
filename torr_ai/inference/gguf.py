"""Real GGUF tensor loader and transformer-layer kernel.

Supported tensor types: F32, F16, BF16, legacy quants Q4_0/Q4_1/Q5_0/Q5_1/Q8_0
and the K-quants Q4_K, Q5_K and Q6_K (including Q4_K_M/Q5_K_M/Q6_K files,
which mix them with F16; Q5_0 appears in e.g. SmolLM2 Q4_K_M conversions).
Attention supports RoPE, grouped-query attention and separate K/V caches
(with a tied fallback when the model has no ``attn_v.weight``).
"""
from __future__ import annotations

import math
import mmap
import re
import struct
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

try:
    import numpy as np
except ImportError:  # pragma: no cover - зависимость есть в requirements.txt
    np = None

from ..storage.cache import gguf_data_offset, read_gguf_string, read_gguf_value

# Идентификаторы типов из ggml.h (GGML_TYPE_*); Q8_0 = 8, BF16 = 30.
DT_F32 = 0
DT_F16 = 1
DT_Q4_0 = 2
DT_Q4_1 = 3
DT_Q5_0 = 6
DT_Q5_1 = 7
DT_Q8_0 = 8
DT_Q2_K = 10
DT_Q3_K = 11
DT_Q4_K = 12
DT_Q5_K = 13
DT_Q6_K = 14
DT_BF16 = 30
ITEMSIZE = {DT_F32: 4, DT_F16: 2, DT_BF16: 2}
# Размеры блоков легаси-квантов (ggml-common.h): 32 веса на блок.
BLOCK_BYTES = {DT_Q4_0: 18, DT_Q4_1: 20, DT_Q5_0: 22, DT_Q5_1: 24, DT_Q8_0: 34}
BLOCK_WEIGHTS = 32
# Суперблоки K-квантов содержат 256 весов; размеры структур из ggml-common.h.
K_BLOCK_BYTES = {DT_Q4_K: 144, DT_Q5_K: 176, DT_Q6_K: 210}
K_BLOCK_WEIGHTS = 256
SUPPORTED_DTYPES = frozenset(ITEMSIZE) | frozenset(BLOCK_BYTES) | frozenset(K_BLOCK_BYTES)


def is_supported_dtype(dtype: int) -> bool:
    """INFER-07: типы тензоров, которые ядро умеет деквантизировать."""
    return int(dtype) in SUPPORTED_DTYPES


class UnsupportedTensorType(Exception):
    pass


@dataclass(frozen=True)
class GgufTensor:
    name: str
    dims: tuple[int, ...]
    dtype: int
    offset: int  # relative to tensor data area

    @property
    def count(self) -> int:
        result = 1
        for dim in self.dims:
            result *= dim
        return result


# PERF-03: распарсенный заголовок (метаданные + индекс тензоров) кэшируется
# по (путь, mtime_ns, size): токенизатор, ядро и бенчмарк больше не парсят
# ~100k элементов словаря по 2–3 раза на один файл. Словари общие между
# экземплярами — вызывающие не должны их мутировать (только чтение).
_METADATA_CACHE: dict[str, tuple[int, int, dict[str, object], dict[str, GgufTensor], int]] = {}
_METADATA_CACHE_LIMIT = 8

EMBEDDING_TENSOR_NAMES = ("token_embd.weight", "tok_embeddings.weight", "embeddings.weight")
OUTPUT_TENSOR_NAMES = ("output.weight", "lm_head.weight")


class GgufFile:
    """Reads GGUF v3 header and individual tensors without loading the whole file."""

    def __init__(self, path: str | Path) -> None:
        # PERF-01: LRU-кэш деквантованных тензоров. Без него каждый токен
        # заново деквантизовал все веса слоя; с кэшем повторные токены платят
        # только matvec. Лимит — в элементах float32: 256M ≈ 1 ГБ худшего
        # случая; модели меньше лимита кэшируются целиком (циклический доступ
        # по слоям при меньшем рабочем множестве даёт нулевой hit-rate LRU).
        self._tensor_cache: OrderedDict[str, object] = OrderedDict()
        self._tensor_cache_elems = 0
        self._cache_max_elems = 256_000_000
        self._cache_lock = threading.Lock()
        self.path = Path(path)
        self.metadata: dict[str, object] = {}
        self.tensors: dict[str, GgufTensor] = {}
        self._mm = None
        self._mm_handle = None
        _stat = self.path.stat()
        _cache_key = str(self.path.resolve())
        _cached = _METADATA_CACHE.get(_cache_key)
        if (
            _cached is not None
            and _cached[0] == _stat.st_mtime_ns
            and _cached[1] == _stat.st_size
        ):
            self.metadata, self.tensors, self.data_offset = _cached[2], _cached[3], _cached[4]
            return
        with open(self.path, "rb") as fh:
            if fh.read(4) != b"GGUF":
                raise ValueError("не GGUF файл")
            version = struct.unpack("<I", fh.read(4))[0]
            if version != 3:
                raise ValueError(f"неподдерживаемая версия GGUF: {version}")
            tensor_count, kv_count = struct.unpack("<QQ", fh.read(16))
            for _ in range(kv_count):
                key = read_gguf_string(fh)
                value_type = struct.unpack("<I", fh.read(4))[0]
                self.metadata[key] = read_gguf_value(fh, value_type)
            raw_tensors: list[tuple[str, tuple[int, ...], int, int]] = []
            for _ in range(tensor_count):
                name = read_gguf_string(fh)
                n_dims = struct.unpack("<I", fh.read(4))[0]
                dims = tuple(struct.unpack("<Q", fh.read(8))[0] for _ in range(n_dims))
                dtype = struct.unpack("<I", fh.read(4))[0]
                offset = struct.unpack("<Q", fh.read(8))[0]
                raw_tensors.append((name, dims, dtype, offset))
            self.data_offset = gguf_data_offset(fh.tell())
            for name, dims, dtype, offset in raw_tensors:
                self.tensors[name] = GgufTensor(name, dims, dtype, offset)
        if len(_METADATA_CACHE) >= _METADATA_CACHE_LIMIT:
            _METADATA_CACHE.pop(next(iter(_METADATA_CACHE)))
        _METADATA_CACHE[_cache_key] = (
            _stat.st_mtime_ns,
            _stat.st_size,
            self.metadata,
            self.tensors,
            self.data_offset,
        )

    def _find_tensor(self, names: tuple[str, ...]) -> str | None:
        return next((name for name in names if name in self.tensors), None)

    def embedding_info(self, expected_vocab: int | None = None) -> dict[str, object]:
        """DIST-02: эмбеддинги и LM-head с проверкой размерностей и dtype.

        Формат GGUF хранит dims как ``(hidden, vocab)`` (ne0, ne1) — в этой
        кодовой базе ``tensor()`` возвращает массив той же формы. Отсутствующий
        output-тензор означает tied embeddings. Присутствующие, но некорректные
        тензоры (не 2D, неподдерживаемый dtype, рассогласованные hidden/vocab) —
        ``ValueError``.
        """
        def describe(name: str | None, *, tied: bool = False) -> dict[str, object] | None:
            if name is None:
                return None
            info = self.tensors[name]
            if len(info.dims) != 2:
                raise ValueError(f"тензор {name} должен быть двумерным, dims={info.dims}")
            if not is_supported_dtype(info.dtype):
                raise ValueError(
                    f"dtype тензора {name} ({info.dtype}) не поддерживается ядром"
                )
            return {
                "name": name,
                "shape": list(info.dims),
                "dtype": info.dtype,
                "tied": tied,
            }

        emb_name = self._find_tensor(EMBEDDING_TENSOR_NAMES)
        out_name = self._find_tensor(OUTPUT_TENSOR_NAMES)
        tied = out_name is None and emb_name is not None
        embedding = describe(emb_name)
        output = describe(out_name or emb_name, tied=tied)
        hidden = vocab = None
        if embedding is not None:
            hidden, vocab = embedding["shape"]  # type: ignore[misc]
            if expected_vocab is not None and vocab != int(expected_vocab):
                raise ValueError(
                    f"размер словаря embedding ({vocab}) не совпадает с токенизатором ({expected_vocab})"
                )
        if embedding is not None and output is not None and not tied:
            out_hidden, out_vocab = output["shape"]  # type: ignore[misc]
            if out_hidden != hidden:
                raise ValueError(
                    f"hidden размер не совпадает: embedding {hidden}, output {out_hidden}"
                )
            if out_vocab != vocab:
                raise ValueError(
                    f"размер словаря не совпадает: embedding {vocab}, output {out_vocab}"
                )
        return {
            "embedding": embedding,
            "output": output,
            "hidden": hidden,
            "vocab": vocab,
            "tied_embeddings": tied,
        }

    def _read_bytes(self, offset: int, size: int) -> bytes:
        """INFER-07: байты тензора через mmap (вся модель в память не грузится).

        Массив открывается на каждый вызов и сразу закрывается: постоянного
        mapping нет, поэтому Windows не блокирует удаление/перезапись файла
        кэша, пока жив объект. Если mmap недоступен (пустой файл) — обычный
        seek/read; возвращается копия среза.
        """
        with open(self.path, "rb") as fh:
            try:
                mapping = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            except (OSError, ValueError):
                fh.seek(offset)
                return fh.read(size)
            try:
                return bytes(mapping[offset : offset + size])
            finally:
                mapping.close()

    def close(self) -> None:
        # Постоянных хэндлов нет (mmap открывается per-call) — метод для
        # совместимости с владельцами ядра (register/ensure закрывают старое).
        with self._cache_lock:
            self._tensor_cache.clear()
            self._tensor_cache_elems = 0
        self._mm = None
        self._mm_handle = None

    def tensor(self, name: str):
        """Return one tensor as float32 ndarray; never materializes the whole model.

        PERF-01: деквантованный результат кэшируется (LRU, лимит
        ``_cache_max_elems``) и возвращается как есть — вызывающие не должны
        менять массив на месте (ядро только читает веса).
        """
        if np is None:
            raise RuntimeError("для GGUF-вычислений нужен numpy")
        info = self.tensors.get(name)
        if info is None:
            raise KeyError(name)
        with self._cache_lock:
            cached = self._tensor_cache.get(name)
            if cached is not None:
                self._tensor_cache.move_to_end(name)
                return cached
        if info.dtype in BLOCK_BYTES:
            blocks = (info.count + BLOCK_WEIGHTS - 1) // BLOCK_WEIGHTS
            size = blocks * BLOCK_BYTES[info.dtype]
        elif info.dtype in K_BLOCK_BYTES:
            blocks = (info.count + K_BLOCK_WEIGHTS - 1) // K_BLOCK_WEIGHTS
            size = blocks * K_BLOCK_BYTES[info.dtype]
        elif info.dtype in ITEMSIZE:
            size = info.count * ITEMSIZE[info.dtype]
        else:
            raise UnsupportedTensorType(
                f"тип {info.dtype} тензора {name} пока не поддерживается "
                "(доступны F32/F16/BF16/Q4_0/Q4_1/Q5_0/Q5_1/Q8_0/Q4_K/Q5_K/Q6_K)"
            )
        raw = self._read_bytes(self.data_offset + info.offset, size)
        if len(raw) != size:
            raise ValueError(f"тензор {name} обрезан")
        if info.dtype in BLOCK_BYTES or info.dtype in K_BLOCK_BYTES:
            values = self._dequant_blocks(raw, info.dtype, info.count)[: info.count]
        elif info.dtype == DT_F32:
            values = np.frombuffer(raw, dtype="<f4")
        elif info.dtype == DT_F16:
            values = np.frombuffer(raw, dtype="<f2").astype(np.float32)
        else:
            words = np.frombuffer(raw, dtype="<u2").astype(np.uint32) << 16
            values = words.view(np.float32)
        # GGUF хранит dims как ggml ne (ne0 — самый быстрый индекс), а данные
        # идут в порядке ne0-контигуации: reshape обязан быть FORTRAN-order,
        # иначе неквадратные тензоры (embedding/output, FFN) читаются неверно
        # (DIST-07: сверено с llama.cpp b12977 на настоящем GGUF-layout).
        result = np.array(values, dtype=np.float32, copy=True).reshape(info.dims, order="F")
        with self._cache_lock:
            if result.size <= self._cache_max_elems:
                while (
                    self._tensor_cache_elems + result.size > self._cache_max_elems
                    and self._tensor_cache
                ):
                    _old_name, old = self._tensor_cache.popitem(last=False)
                    self._tensor_cache_elems -= old.size  # type: ignore[attr-defined]
                self._tensor_cache[name] = result
                self._tensor_cache_elems += result.size
        return result

    @staticmethod
    def _dequant_blocks(raw: bytes, dtype: int, count: int):
        if dtype in K_BLOCK_BYTES:
            return GgufFile._dequant_k_blocks(raw, dtype, count)
        blocks = (count + BLOCK_WEIGHTS - 1) // BLOCK_WEIGHTS
        packed = np.frombuffer(raw, dtype=np.uint8).reshape(blocks, BLOCK_BYTES[dtype])

        def half16(first: int, last: int):
            return np.frombuffer(
                packed[:, first:last].copy().tobytes(), dtype="<f2"
            ).astype(np.float32).reshape(blocks, -1)

        values = np.empty((blocks, BLOCK_WEIGHTS), dtype=np.float32)
        half = BLOCK_WEIGHTS // 2
        if dtype == DT_Q8_0:
            quant = np.frombuffer(packed[:, 2:].copy().tobytes(), dtype="<i1").reshape(
                blocks, BLOCK_WEIGHTS
            )
            values[:] = quant.astype(np.float32)
            return (values * half16(0, 2)[:, :1]).reshape(-1)
        # Легаси-кванты ggml: младшие нибблы qs идут в первую половину блока,
        # старшие — во вторую (dequantize_row_* в ggml-quants.c). Раньше Q4_0
        # чередовал пары, что не соответствовало файлам llama.cpp (OPS-05).
        mins = np.zeros((blocks, 1), dtype=np.float32)
        offset = 2
        if dtype in (DT_Q4_1, DT_Q5_1):
            mins = half16(2, 4)
            offset = 4
        scale = half16(0, 2)
        # В ggml-common.h block_q5_*: порядок полей d[, m], qh[4], qs[16] —
        # qh идёт ПЕРЕД qs (в mm/q4_1 qs сразу после d/m).
        quant_offset = offset
        qh_offset = None
        if dtype == DT_Q5_0:
            qh_offset, quant_offset = 2, 6
        elif dtype == DT_Q5_1:
            qh_offset, quant_offset = 4, 8
        quant = packed[:, quant_offset : quant_offset + 16].astype(np.int16)
        low = quant & 0x0F
        high = quant >> 4
        if dtype in (DT_Q5_0, DT_Q5_1):
            # qh — 32 бита старших битов: биты 0..15 для первой половины,
            # 16..31 для второй (см. dequantize_row_q5_* в ggml-quants.c).
            qh = (
                np.frombuffer(
                    packed[:, qh_offset : qh_offset + 4].copy().tobytes(), dtype="<u4"
                )
                .astype(np.uint32)[:, None]
            )
            index = np.arange(half, dtype=np.uint32)[None, :]
            low = low | (((qh >> index) & 1) << 4).astype(np.int16)
            high = high | (((qh >> (index + 16)) & 1) << 4).astype(np.int16)
            if dtype == DT_Q5_0:
                low = low - 16
                high = high - 16
        if dtype == DT_Q4_0:
            low = low - 8
            high = high - 8
        values[:, :half] = low.astype(np.float32) * scale + mins
        values[:, half:] = high.astype(np.float32) * scale + mins
        return values.reshape(-1)

    @staticmethod
    def _scale_min_k4(j: int, scales):
        """Векторный аналог get_scale_min_k4() из ggml."""
        if j < 4:
            d = scales[:, j] & 63
            m = scales[:, j + 4] & 63
        else:
            d = (scales[:, j + 4] & 0x0F) | ((scales[:, j - 4] >> 6) << 4)
            m = (scales[:, j + 4] >> 4) | ((scales[:, j] >> 6) << 4)
        return d.astype(np.float32), m.astype(np.float32)

    @staticmethod
    def _dequant_k_blocks(raw: bytes, dtype: int, count: int):
        """Деквантовка суперблоков Q4_K/Q5_K/Q6_K по эталону ggml-quants.c."""
        blocks = (count + K_BLOCK_WEIGHTS - 1) // K_BLOCK_WEIGHTS
        values = np.zeros((blocks, K_BLOCK_WEIGHTS), dtype=np.float32)
        packed = np.frombuffer(raw, dtype=np.uint8).reshape(blocks, K_BLOCK_BYTES[dtype])

        if dtype in (DT_Q4_K, DT_Q5_K):
            d = np.frombuffer(packed[:, :2].copy().tobytes(), dtype="<f2").astype(np.float32)
            dmin = np.frombuffer(packed[:, 2:4].copy().tobytes(), dtype="<f2").astype(np.float32)
            scales = packed[:, 4:16]
            quant = packed[:, 16:] if dtype == DT_Q4_K else packed[:, 48:]
            qh = packed[:, 16:48] if dtype == DT_Q5_K else None
            for group in range(4):
                base = group * 64
                index = group * 2
                sc1, mn1 = GgufFile._scale_min_k4(index, scales)
                sc2, mn2 = GgufFile._scale_min_k4(index + 1, scales)
                d1 = (d * sc1)[:, None]
                m1 = (dmin * mn1)[:, None]
                d2 = (d * sc2)[:, None]
                m2 = (dmin * mn2)[:, None]
                block = quant[:, group * 32 : (group + 1) * 32]
                low = (block & 0x0F).astype(np.float32)
                high = (block >> 4).astype(np.float32)
                if qh is not None:
                    bits = qh.astype(np.uint16)
                    low += ((bits & (1 << (2 * group))) != 0).astype(np.float32) * 16.0
                    high += ((bits & (2 << (2 * group))) != 0).astype(np.float32) * 16.0
                values[:, base : base + 32] = d1 * low - m1
                values[:, base + 32 : base + 64] = d2 * high - m2
            return values.reshape(-1)

        ql = packed[:, :128]
        qh = packed[:, 128:192]
        scales = np.frombuffer(packed[:, 192:208].copy().tobytes(), dtype="<i1").reshape(blocks, 16)
        d = np.frombuffer(packed[:, 208:210].copy().tobytes(), dtype="<f2").astype(np.float32)
        indexes = np.arange(32) // 16
        for half in range(2):
            base = half * 128
            qlo = half * 64
            qho = half * 32
            sco = half * 8
            low_q = ql[:, qlo : qlo + 32].astype(np.int16)
            high_q = ql[:, qlo + 32 : qlo + 64].astype(np.int16)
            high_bits = qh[:, qho : qho + 32].astype(np.int16)
            q1 = ((low_q & 0x0F) | ((high_bits & 0x03) << 4)) - 32
            q2 = ((high_q & 0x0F) | (((high_bits >> 2) & 0x03) << 4)) - 32
            q3 = ((low_q >> 4) | (((high_bits >> 4) & 0x03) << 4)) - 32
            q4 = ((high_q >> 4) | (((high_bits >> 6) & 0x03) << 4)) - 32
            scale = d[:, None] * scales[:, sco : sco + 8].astype(np.float32)
            values[:, base : base + 32] = scale[:, indexes] * q1
            values[:, base + 32 : base + 64] = scale[:, indexes + 2] * q2
            values[:, base + 64 : base + 96] = scale[:, indexes + 4] * q3
            values[:, base + 96 : base + 128] = scale[:, indexes + 6] * q4
        return values.reshape(-1)


class GGUFLayerKernel:
    """Runs a small real transformer block over a flat activation vector.

    Supported tensor names follow llama.cpp conventions:
    ``blk.N.attn_norm/attn_q/attn_k/attn_v/attn_output/ffn_norm/ffn_up/ffn_gate/ffn_down``.
    Missing tensors degrade to identity operations, so even partial models work.
    """

    # OPS-05: локальное ядро не режет скрытое состояние до 256 — иначе реальные
    # модели (hidden 576+) шли бы с обрезанной активацией. RPC-путь по-прежнему
    # ограничен node.MAX_ACTIVATION_DIM=256 на уровне валидации полезной нагрузки.
    MAX_DIM = 16384

    def __init__(self, path: str | Path, layers=None) -> None:
        self.file = GgufFile(path)
        self.layers = list(layers or [])
        self._prefixes: dict[int, str] = {}
        for index, layer in enumerate(self.layers):
            match = re.search(r"blk\.(\d+)", layer.name)
            if match:
                self._prefixes[index] = f"blk.{match.group(1)}."

    def supports(self, index: int) -> bool:
        if np is None:
            return False
        if index in self._prefixes:
            prefix = self._prefixes[index]
            tensors = [
                tensor
                for name, tensor in self.file.tensors.items()
                if name.startswith(prefix)
            ]
            # INFER-07: слой поддерживается только если все его тензоры
            # деквантизируются; иначе вызывающий код уйдёт в stub-fallback.
            return bool(tensors) and all(
                is_supported_dtype(tensor.dtype) for tensor in tensors
            )
        name = self.layers[index].name.lower() if index < len(self.layers) else ""
        if "embed" in name:
            candidates = ("token_embd.weight", "tok_embeddings.weight", "embeddings.weight")
        elif "output" in name or "lm_head" in name:
            candidates = ("output.weight", "lm_head.weight")
        else:
            return False
        key = next((c for c in candidates if c in self.file.tensors), None)
        if key is None:
            key = next(
                (
                    tensor_name
                    for tensor_name in self.file.tensors
                    if ("embed" in tensor_name.lower() if "embed" in name else "output" in tensor_name.lower() or "lm_head" in tensor_name.lower())
                ),
                None,
            )
        return key is not None and is_supported_dtype(self.file.tensors[key].dtype)

    def close(self) -> None:
        self.file.close()

    def embedding_vector(self, token_id: int, dim: int | None = None) -> list[float]:
        """DIST-02: вектор эмбеддинга токена (столбец матрицы ``(hidden, vocab)``)."""
        name = self._pick(EMBEDDING_TENSOR_NAMES)
        if name is None:
            raise ValueError("в GGUF нет embedding-тензора")
        weight = self.file.tensor(name)
        if weight.ndim != 2:
            raise ValueError(f"embedding-тензор {name} должен быть двумерным")
        vocab = int(weight.shape[1])
        if not (0 <= int(token_id) < vocab):
            raise ValueError(f"token_id {token_id} вне словаря ({vocab})")
        row = weight[:, int(token_id)]
        fitted = self._fit(row, int(dim) if dim else int(row.size))
        return np.round(fitted.astype(np.float64), 6).tolist()

    def logits(self, hidden: list[float]) -> list[float]:
        """DIST-02: логиты следующего токена через LM-head (или tied embedding)."""
        name = self._pick(OUTPUT_TENSOR_NAMES) or self._pick(EMBEDDING_TENSOR_NAMES)
        if name is None:
            raise ValueError("в GGUF нет ни output/LM-head, ни embedding-тензора")
        weight = self.file.tensor(name)
        vector = np.asarray(hidden, dtype=np.float32)
        # DIST-07: llama.cpp перед LM-head применяет финальный RMSNorm
        # (output_norm.weight), если он есть в файле.
        norm_name = self._pick(("output_norm.weight",))
        if norm_name is not None:
            vector = self._rmsnorm(vector, self.file.tensor(norm_name))
        result = self._matvec(weight, vector)
        return np.round(result.astype(np.float64), 6).tolist()

    @staticmethod
    def _as_kv(kv, window: int) -> dict[str, list[list[float]]]:
        """Accept both legacy list KV and the new split k/v dictionary."""
        if isinstance(kv, dict):
            keys = [list(row) for row in kv.get("k", [])][-window:]
            values = [list(row) for row in kv.get("v", [])][-window:]
        else:
            keys = [list(row) for row in (kv or [])][-window:]
            values = [list(row) for row in keys]
        return {"k": keys, "v": values}

    def forward(self, index: int, activation: list[float], kv=None, window: int = 32) -> tuple[list[float], dict[str, list[list[float]]]]:
        window = max(1, min(window, self.MAX_DIM))
        state = self._as_kv(kv, window)
        x = np.asarray(activation[: self.MAX_DIM], dtype=np.float32)
        dim = x.size
        if index in self._prefixes:
            x, state = self._block(self._prefixes[index], x, state, window)
        else:
            name = self.layers[index].name.lower() if index < len(self.layers) else ""
            key = self._pick(("token_embd.weight", "tok_embeddings.weight", "embeddings.weight") if "embed" in name else ("output.weight", "lm_head.weight"))
            if key is not None:
                x = self._fit(self._matvec(self.file.tensor(key), x), dim)
        x = self._fit(x, dim)
        result = np.round(x.astype(np.float64), 6).tolist()
        # DIST-07: прежнее смешивание 0.75/0.25 с последней K-строкой убрано —
        # оно не соответствует llama.cpp и ломало сверку с реальным бинарём.
        return result, state

    def _pick(self, names: tuple[str, ...], prefix: str = ""):
        for name in names:
            key = prefix + name
            if key in self.file.tensors:
                return key
        return None

    def _tensor(self, prefix: str, names: tuple[str, ...]):
        key = self._pick(names, prefix)
        return self.file.tensor(key) if key else None

    @staticmethod
    def _fit(values, dim: int):
        if values.size > dim:
            return values[:dim]
        if values.size < dim:
            return np.pad(values, (0, dim - values.size))
        return values

    @staticmethod
    def _matvec(weight, vector):
        """Линейное применение ggml-весов с dims (in, out): y = W^T @ x.

        tensor() теперь возвращает массив в ggml-порядке (ne0 = вход), поэтому
        транспонирование нужно всегда; ветка без транспонирования остаётся
        только для плоских активаций с размером out при in != out.
        """
        if weight.ndim != 2:
            raise ValueError("ожидалась двумерная матрица весов")
        if weight.shape[0] == vector.size:
            return weight.T @ vector
        if weight.shape[1] == vector.size:
            return weight @ vector
        raise ValueError(f"форма весов {weight.shape} не подходит к активации {vector.size}")

    def _arch_meta(self, suffix: str, default=None):
        """Метаданные архитектуры: сначала `<arch>.<suffix>`, затем `llama.*`."""
        arch = str(self.file.metadata.get("general.architecture") or "llama")
        for prefix in (arch, "llama"):
            key = f"{prefix}.{suffix}"
            if key in self.file.metadata:
                return self.file.metadata[key]
        return default

    def _rmsnorm(self, vector, weight=None):
        eps = float(self._arch_meta("attention.layer_norm_rms_epsilon", 1e-5) or 1e-5)
        scale = 1.0 / math.sqrt(float(np.mean(vector * vector)) + eps)
        if weight is not None and weight.ndim == 1 and weight.size == vector.size:
            return vector * scale * weight
        return vector * scale

    @staticmethod
    def _project(weight, vector, dim: int | None = None, bias=None):
        """Линейная проекция в естественной ширине выхода веса.

        Промежуточные значения (FFN gate/up) нельзя обрезать до ширины
        активации: при ff != hidden это ломало бы SwiGLU. Обрезку/паддинг
        до dim вызывающий код делает только при сложении остатков.
        BETA: bias (qwen2 attn q/k/v) добавляется после matvec.
        """
        if weight is None:
            return GGUFLayerKernel._fit(vector, dim) if dim else vector
        source = GGUFLayerKernel._fit(vector, weight.shape[0])
        result = GGUFLayerKernel._matvec(weight, source)
        if bias is not None:
            result = result + GGUFLayerKernel._fit(np.asarray(bias, dtype=np.float32), result.size)
        return GGUFLayerKernel._fit(result, dim) if dim else result

    @staticmethod
    def _rows_to_heads(rows: list[list[float]], n_kv: int, head_dim: int, kv_len: int):
        matrix = np.zeros((len(rows), kv_len), dtype=np.float32)
        for position, row in enumerate(rows):
            values = np.asarray(row[:kv_len], dtype=np.float32)
            matrix[position, : values.size] = values
        return matrix.reshape(len(rows), n_kv, head_dim)

    def _rope(self, vector, heads: int, head_dim: int, position: int):
        """Rotary positional embedding, applied to Q and K only (never to V)."""
        if head_dim < 2 or position <= 0:
            return vector
        base = float(self._arch_meta("rope.freq_base", 10000.0))
        result = np.array(vector, dtype=np.float32, copy=True)
        half = head_dim // 2
        # PERF-04: interleaved-пары (2i, 2i+1) считаются батчем по всем
        # головам (DIST-07: так считает llama.cpp на GGUF-данных; сверено
        # с b12977). Математика та же, что у прежнего цикла по головам;
        # нечётный хвост head_dim не трогается.
        view = result[: heads * head_dim].reshape(heads, head_dim)
        angles = position * base ** (-2.0 * np.arange(half, dtype=np.float64) / head_dim)
        cosine = np.cos(angles)[None, :]
        sine = np.sin(angles)[None, :]
        # BETA: стиль зависит от архитектуры GGUF. llama-конвертер переставляет
        # Q/K под interleaved-пары (2i, 2i+1) — DIST-07; qwen2 конвертер не
        # переставляет, и llama.cpp считает для неё NeoX-пары (i, i+half) —
        # сверено с llama.cpp b12977 на Qwen2.5-0.5B (top-1 «Paris»).
        arch = str(self.file.metadata.get("general.architecture") or "llama")
        if arch == "qwen2":
            pairs = view[:, : 2 * half].reshape(heads, 2, half).astype(np.float64)
            first = pairs[:, 0, :]
            second = pairs[:, 1, :]
            rotated = np.stack(
                [first * cosine - second * sine, first * sine + second * cosine], axis=1
            )
        else:
            pairs = view[:, : 2 * half].reshape(heads, half, 2).astype(np.float64)
            first = pairs[..., 0]
            second = pairs[..., 1]
            rotated = np.stack(
                [first * cosine - second * sine, first * sine + second * cosine], axis=-1
            )
        view[:, : 2 * half] = rotated.astype(np.float32).reshape(heads, 2 * half)
        return result

    def _attention(
        self,
        query,
        key,
        value,
        state: dict[str, list[list[float]]],
        window: int,
    ) -> tuple[object, dict[str, list[list[float]]]]:
        """Multi-head attention with separate cached K/V, RoPE and GQA."""
        dim = query.size
        n_head = max(1, min(int(self._arch_meta("attention.head_count", 1)), dim))
        n_kv = max(1, min(int(self._arch_meta("attention.head_count_kv", n_head)), n_head))
        head_dim = max(1, dim // n_head)
        q_len = n_head * head_dim
        kv_len = n_kv * head_dim
        position = len(state.get("k", []))
        q = self._rope(self._fit(query, q_len), n_head, head_dim, position)
        k = self._rope(self._fit(key, kv_len), n_kv, head_dim, position)
        v = self._fit(value, kv_len)
        past_k = self._rows_to_heads(state.get("k", []), n_kv, head_dim, kv_len)
        past_v = self._rows_to_heads(state.get("v", []), n_kv, head_dim, kv_len)
        keys = np.vstack([past_k, k.reshape(1, n_kv, head_dim)])[-window:]
        values = np.vstack([past_v, v.reshape(1, n_kv, head_dim)])[-window:]
        q_heads = q.reshape(n_head, head_dim)
        output = np.zeros(dim, dtype=np.float32)
        scale = math.sqrt(head_dim)
        # PERF-04: внимание по всем головам одним einsum; GQA-индекс головы
        # тот же (head * n_kv) // n_head, что и у прежнего цикла.
        kv_index = [(head * n_kv) // n_head for head in range(n_head)]
        keys_h = keys[:, kv_index, :]
        values_h = values[:, kv_index, :]
        scores = np.einsum("hd,shd->hs", q_heads, keys_h) / scale
        scores = scores - np.max(scores, axis=1, keepdims=True)
        weights = np.exp(scores)
        weights /= np.sum(weights, axis=1, keepdims=True)
        filled = np.einsum("hs,shd->hd", weights, values_h).reshape(-1)
        output[: filled.size] = filled
        updated = {
            "k": [row.reshape(-1).tolist() for row in keys],
            "v": [row.reshape(-1).tolist() for row in values],
        }
        return output, updated

    def _block(self, prefix: str, x, state: dict[str, list[list[float]]], window: int):
        dim = x.size
        norm1 = self._tensor(prefix, ("attn_norm.weight", "attention_norm.weight"))
        qw = self._tensor(prefix, ("attn_q.weight", "attn.query.weight"))
        kw = self._tensor(prefix, ("attn_k.weight", "attn.key.weight"))
        vw = self._tensor(prefix, ("attn_v.weight", "attn.value.weight"))
        ow = self._tensor(prefix, ("attn_output.weight", "attn.o.weight"))
        h = self._rmsnorm(x, norm1)
        # BETA: qwen2 несёт bias у q/k/v; у llama-архитектуры тензоров нет.
        qb = self._tensor(prefix, ("attn_q.bias",))
        kb = self._tensor(prefix, ("attn_k.bias",))
        vb = self._tensor(prefix, ("attn_v.bias",))
        query = self._project(qw, h, bias=qb)
        key = self._project(kw, h, bias=kb)
        # Без явного V-тензора сохраняем прежнюю связанную K/V-поведение.
        value = self._project(vw, h, bias=vb) if vw is not None else key.copy()
        attention, state = self._attention(query, key, value, state, window)
        x = x + self._fit(self._project(ow, attention), dim)

        norm2 = self._tensor(prefix, ("ffn_norm.weight", "ffn.norm.weight"))
        up = self._tensor(prefix, ("ffn_up.weight", "feed_forward.up.weight"))
        gate = self._tensor(prefix, ("ffn_gate.weight", "feed_forward.gate.weight"))
        down = self._tensor(prefix, ("ffn_down.weight", "feed_forward.down.weight"))
        h2 = self._rmsnorm(x, norm2)
        feed = self._project(up, h2)
        if gate is not None:
            # llama-архитектура: SwiGLU — silu(gate) * up, silu(z) = z * sigmoid(z).
            gate_value = self._project(gate, h2)
            # Устойчивый сигмоид: exp только от отрицательных абсолютных значений.
            decay = np.exp(-np.abs(gate_value))
            sigmoid = np.where(gate_value >= 0, 1.0 / (1.0 + decay), decay / (1.0 + decay))
            feed = gate_value * sigmoid * feed
        return x + self._fit(self._project(down, feed), dim), state
