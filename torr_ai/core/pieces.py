"""Единые правила работы с диапазонами кусков.

В манифесте ``piece_end`` исторически **включительный**. Раньше каждый модуль
считал ``range(start, end + 1)`` сам, из-за чего расхождение формул в
``build_synthetic_layer_map`` и ``parse_gguf_layers`` давало off-by-one на
границе слоя. Все потребители должны пользоваться этими функциями.
"""
from __future__ import annotations


def piece_count(total_size: int, piece_size: int) -> int:
    """Количество кусков, необходимых для покрытия ``total_size``."""
    if total_size <= 0 or piece_size <= 0:
        return 0
    return (total_size + piece_size - 1) // piece_size


def piece_indices(start: int, end: int, count: int) -> range:
    """Индексы кусков слоя ``[start, end]`` с учётом включительного ``end``."""
    if count <= 0:
        return range(0)
    first = max(0, int(start))
    last = min(int(end) + 1, count)
    if last <= first:
        return range(0)
    return range(first, last)
