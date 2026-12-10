"""Сэмплер токенов (DIST-03): temperature, top-k, top-p, repetition penalty, seed, stop.

Чистые функции над списком логитов — используются будущим реальным
forward (DIST-04) и тестами-детерминистами. Никаких глобальных RNG:
вызывающий код передаёт ``random.Random`` с явным seed.
"""
from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass

try:
    import numpy as np
except ImportError:  # pragma: no cover - numpy есть в requirements
    np = None  # type: ignore[assignment]


@dataclass(frozen=True)
class SamplingParams:
    temperature: float = 0.7
    top_p: float = 0.9
    top_k: int = 0  # 0 = выключен
    repetition_penalty: float = 1.0  # 1.0 = выключен
    seed: int = -1  # -1 = случайный (как в ChatParams)
    stop: tuple[str, ...] = ()

    @classmethod
    def from_chat_params(cls, params) -> "SamplingParams":
        return cls(
            temperature=float(getattr(params, "temperature", 0.7)),
            top_p=float(getattr(params, "top_p", 0.9)),
            top_k=int(getattr(params, "top_k", 0) or 0),
            repetition_penalty=float(getattr(params, "repetition_penalty", 1.0) or 1.0),
            seed=int(getattr(params, "seed", -1)),
            stop=tuple(str(s) for s in (getattr(params, "stop", ()) or ()) if str(s)),
        )

    def make_rng(self) -> random.Random:
        """RNG из seed параметров; seed < 0 — системная случайность."""
        return random.Random(self.seed if self.seed is not None and self.seed >= 0 else None)


def _softmax(logits: Sequence[float], temperature: float) -> list[float]:
    scaled = [float(value) / max(temperature, 1e-8) for value in logits]
    peak = max(scaled)
    exps = [math.exp(value - peak) for value in scaled]
    total = sum(exps)
    if total <= 0:
        return [1.0 / len(logits)] * len(logits)
    return [value / total for value in exps]


def apply_repetition_penalty(
    logits: Sequence[float], seen_ids: Sequence[int], penalty: float
) -> list[float]:
    """CTRL-стиль: положительные логиты повторяющихся токенов делим, отрицательные — умножаем."""
    result = [float(value) for value in logits]
    if penalty is None or float(penalty) == 1.0:
        return result
    factor = float(penalty)
    for token_id in set(int(i) for i in seen_ids):
        if 0 <= token_id < len(result):
            result[token_id] = result[token_id] / factor if result[token_id] > 0 else result[token_id] * factor
    return result


def filter_top_k(logits: Sequence[float], k: int) -> set[int]:
    """Индексы k крупнейших логитов (k<=0 или k>=len — все)."""
    if k is None or int(k) <= 0 or int(k) >= len(logits):
        return set(range(len(logits)))
    ranked = sorted(range(len(logits)), key=lambda i: float(logits[i]), reverse=True)
    return set(ranked[: int(k)])


def filter_top_p(probs: Sequence[float], p: float) -> set[int]:
    """Nucleus: минимальное множество по убыванию prob с кумулятивной массой >= p."""
    if p is None or float(p) >= 1.0:
        return set(range(len(probs)))
    ranked = sorted(range(len(probs)), key=lambda i: float(probs[i]), reverse=True)
    kept: set[int] = set()
    cumulative = 0.0
    for idx in ranked:
        kept.add(idx)
        cumulative += float(probs[idx])
        if cumulative >= float(p):
            break
    return kept


def sample_token(
    logits: Sequence[float],
    params: SamplingParams,
    rng: random.Random,
    seen_ids: Sequence[int] = (),
) -> int:
    """Один токен: repetition penalty → temperature → top-k → top-p → выбор по RNG."""
    if not logits:
        raise ValueError("пустой список логитов")
    penalised = apply_repetition_penalty(logits, seen_ids, params.repetition_penalty)
    if params.temperature is None or float(params.temperature) <= 0:
        # PERF-05: argmax по всему словарю одним numpy-вызовом вместо max() с lambda.
        if np is not None:
            return int(np.argmax(np.asarray(penalised, dtype=np.float64)))
        return max(range(len(penalised)), key=lambda i: penalised[i])
    probs = _softmax(penalised, float(params.temperature))
    allowed = filter_top_k(penalised, params.top_k) & filter_top_p(probs, params.top_p)
    if not allowed:
        allowed = {max(range(len(penalised)), key=lambda i: penalised[i])}
    candidates = sorted(allowed)
    weights = [probs[i] for i in candidates]
    total = sum(weights)
    if total <= 0:
        return rng.choice(candidates)
    return rng.choices(candidates, weights=weights, k=1)[0]


def truncate_at_stop(text: str, stops: Sequence[str]) -> str:
    """Обрезать текст на первой встречной stop-строке (полностью совпавшей)."""
    cut = len(text)
    for stop in stops:
        if stop:
            idx = text.find(stop)
            if 0 <= idx < cut:
                cut = idx
    return text[:cut]


def partial_stop_suffix_len(text: str, stops: Sequence[str]) -> int:
    """Длина наибольшего суффикса текста — префикса какой-либо stop-строки.

    Стример удерживает этот хвост, чтобы stop-строка не утекла в вывод
    по частям до полного совпадения.
    """
    best = 0
    for stop in stops:
        if not stop:
            continue
        for length in range(min(len(stop) - 1, len(text)), 0, -1):
            if text.endswith(stop[:length]):
                best = max(best, length)
                break
    return best


__all__ = [
    "SamplingParams",
    "apply_repetition_penalty",
    "filter_top_k",
    "filter_top_p",
    "sample_token",
    "truncate_at_stop",
    "partial_stop_suffix_len",
]
