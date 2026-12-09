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


MODEL_DIR = "model"
AGENT_DIR = "agent"

_UNSAFE_NAME_CHARS = set('\\/:*?"<>|')


def safe_file_name(name: str, fallback: str = "model.gguf") -> str:
    """Безопасное имя одного файла (MODEL-04): без каталогов и спецсимволов."""
    base = str(name or "").replace("\\", "/").rstrip("/").split("/")[-1].strip()
    cleaned = "".join(
        ch if (ch.isalnum() or ch in "._-") else "_" for ch in base
    ).strip("._")
    return cleaned or fallback


def model_relative_path(file_name: str) -> str:
    """Единая раскладка файла модели в релизе: ``model/<name>`` (MODEL-04)."""
    return f"{MODEL_DIR}/{safe_file_name(file_name)}"


def torrent_path_parts(relative: str) -> list[str]:
    """Компоненты пути файла для секции ``path`` в .torrent (BEP19 multi-file)."""
    parts = [part for part in str(relative).replace("\\", "/").split("/") if part]
    return parts or [safe_file_name(str(relative))]


def torrent_root_name(release_dir: str | Path) -> str:
    """Имя корня торрента = имя каталога релиза (например ``snapshots``).

    libtorrent записывает файлы в ``save_path/<name>/<path...>``, поэтому
    ``name`` обязан совпадать с именем каталога, где манифест ожидает
    относительные пути (``model/<file>``).
    """
    name = Path(release_dir).name
    if not name:
        raise UnsafePathError(f"не задан каталог релиза: {release_dir!r}")
    return name


def torrent_save_path(entry_path: str | Path | None, fallback_dir: str | Path) -> str:
    """``save_path`` для libtorrent: родитель каталога релиза (MODEL-04).

    Тогда libtorrent положит байты в ``save_path/<torrent_root_name>/model/<file>``
    — ровно туда, где их ищут ``verify()`` и ``reserve()`` по путям манифеста.
    """
    if entry_path:
        return str(Path(entry_path).parent)
    return str(fallback_dir)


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
