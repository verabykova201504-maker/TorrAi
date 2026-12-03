"""Хеши компонентов бандла «модель + код агента» (R1/R4)."""
from __future__ import annotations

import hashlib
from collections.abc import Iterable

from .models import ComponentInfo, FileInfo


def component_digest(files: Iterable[FileInfo]) -> str:
    """Стабильный SHA-256 набора файлов компонента.

    В хеш входят путь, размер и SHA-256 каждого файла. Этого достаточно, чтобы
    подписанный манифест связывал компонент (например, ``agent``) с конкретным
    набором проверенных файлов, не дублируя их содержимое.
    """
    digest = hashlib.sha256()
    for info in files:
        digest.update(info.path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(max(0, int(info.size))).encode("ascii"))
        digest.update(b"\0")
        digest.update(str(info.sha256 or "").lower().encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def files_for_component(files: Iterable[FileInfo], component: ComponentInfo) -> list[FileInfo]:
    """Выбрать файлы, принадлежащие компоненту по его префиксу."""
    prefix = str(component.path or "").rstrip("/")
    if not prefix:
        return []
    marker = prefix + "/"
    return [
        info
        for info in files
        if info.path == prefix or str(info.path).startswith(marker)
    ]
