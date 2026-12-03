"""Проверка относительных путей из манифеста (R5/R12).

Пути приходят из `.torrent`, каталога и пользовательского манифеста. Без
проверки запись вида ``../settings.json`` или ``C:\\Windows\\...`` может выйти
за рабочий каталог релиза. Это особенно важно, когда вместе с весами
распределяется код агента.
"""
from __future__ import annotations

import ntpath
import os
from pathlib import Path, PurePosixPath, PureWindowsPath


class UnsafePathError(ValueError):
    """Путь манифеста пытается выйти за каталог релиза."""


def safe_relative_path(root: str | Path, relative: str) -> Path:
    """Вернуть безопасный путь внутри ``root`` для относительного ``relative``."""
    if not isinstance(relative, str) or not relative.strip():
        raise UnsafePathError("путь файла пуст")
    value = relative.strip().replace("\x00", "")
    drive, _ = ntpath.splitdrive(value)
    if drive:
        raise UnsafePathError(f"абсолютный путь с диском: {relative!r}")
    if value.startswith(("/", "\\")) or os.path.isabs(value):
        raise UnsafePathError(f"абсолютный путь: {relative!r}")
    parts = list(PurePosixPath(value.replace("\\", "/")).parts)
    if not parts or any(part in ("..", "") for part in parts):
        raise UnsafePathError(f"небезопасный путь: {relative!r}")
    # Защита от уже существующих символических ссылок в каталоге релиза.
    base = Path(root).resolve()
    target = base.joinpath(*parts).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise UnsafePathError(f"путь выходит за каталог релиза: {relative!r}") from exc
    return target


def is_safe_relative(relative: str) -> bool:
    """Удобная проверка без обращения к файловой системе."""
    try:
        if not isinstance(relative, str) or not relative.strip():
            return False
        value = relative.replace("\x00", "")
        if ntpath.splitdrive(value)[0] or value.startswith(("/", "\\")):
            return False
        parts = PureWindowsPath(value.replace("/", "\\")).parts
        return bool(parts) and all(part not in ("..", "\\", "/") for part in parts)
    except (TypeError, ValueError):
        return False
