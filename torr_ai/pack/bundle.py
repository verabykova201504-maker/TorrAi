"""Пакер бандла «модель + код агента».

Пакер создаёт локальный каталог релиза, копирует в него выбранные компоненты
под безопасными префиксами (``model/`` и ``agent/``), считает SHA-256 файлов,
кусков и компонентов и подписывает манифест. Это тот же формат, который
использует обычный релиз модели: бандл можно проверять, сидировать и
публиковать существующими кнопками TorrAi.

Код агента только распространяется как данные. Пакер не запускает его и не
добавляет в автозагрузку.
"""
from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from ..core.components import component_digest
from ..core.models import ComponentInfo, FileInfo, Manifest
from ..core.paths import is_safe_relative, safe_relative_path
from ..storage.cache import build_synthetic_layer_map
from ..swarm.bep19 import encode_bencode
from ..trust.signing import Signer, hash_file, sign_manifest

_MAX_FILES = 50_000
_READ_BLOCK = 4 * 1024 * 1024

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        ".venv",
        "venv",
        ".idea",
        ".vscode",
    }
)
_SKIP_FILES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})
_SKIP_SUFFIXES = (".pyc", ".pyo", ".tmp", ".swp", ".swo")
_SECRET_SUFFIXES = (".key", ".pem", ".p12", ".pfx")
_SECRET_NAMES = frozenset(
    {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "authorized_keys", "known_hosts"}
)


@dataclass(frozen=True)
class BundleComponent:
    """Описание компонента, который нужно положить в бандл."""

    name: str
    kind: str
    path: str | Path
    prefix: str
    version: str = ""
    # Если компонент скачан по URL, в подписанный манифест попадает
    # провенанс: адрес архива и его SHA-256.
    source_url: str = ""
    archive_sha256: str = ""


@dataclass
class PackResult:
    manifest: Manifest
    root: Path
    torrent_bytes: bytes = b""
    component_files: dict[str, int] = field(default_factory=dict)


def _is_relative_to(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _skip_file(name: str) -> bool:
    lower = name.lower()
    if lower in _SKIP_FILES or lower in _SECRET_NAMES:
        return True
    if lower.startswith(".env") and lower != ".env.example":
        return True
    return lower.endswith(_SKIP_SUFFIXES) or lower.endswith(_SECRET_SUFFIXES)


def _iter_component_files(path: Path, prefix: str) -> list[tuple[str, Path]]:
    """Собрать файлы компонента с безопасными относительными путями."""
    if path.is_symlink():
        raise ValueError(f"символические ссылки не поддерживаются: {path}")
    if path.is_file():
        return [(f"{prefix}/{path.name}", path)]
    if not path.is_dir():
        raise FileNotFoundError(f"нет файла или каталога: {path}")

    result: list[tuple[str, Path]] = []
    for item in sorted(path.rglob("*")):
        if item.is_symlink():
            raise ValueError(f"символические ссылки не поддерживаются: {item}")
        if item.is_dir():
            continue
        parts = item.relative_to(path).parts
        if any(part in _SKIP_DIRS for part in parts[:-1]):
            continue
        if _skip_file(item.name):
            continue
        result.append((f"{prefix}/{'/'.join(parts)}", item))
        if len(result) > _MAX_FILES:
            raise ValueError(f"слишком много файлов в компоненте {prefix}: > {_MAX_FILES}")
    if not result:
        raise ValueError(f"компонент {prefix} не содержит файлов")
    return result


def _hash_pieces(
    root: Path, files: Iterable[FileInfo], piece_size: int
) -> tuple[list[str], list[str]]:
    """SHA-256 и SHA-1 каждого куска через границы файлов.

    SHA-256 попадает в подписанный манифест TorrAi, SHA-1 нужен для стандартного
    ``.torrent`` и проверки libtorrent. Оба хеша считаются за один проход.
    """
    piece_size = max(1, int(piece_size))
    buffer = bytearray()
    sha256_hashes: list[str] = []
    sha1_hashes: list[str] = []
    for info in files:
        target = safe_relative_path(root, info.path)
        with open(target, "rb") as fh:
            while block := fh.read(_READ_BLOCK):
                offset = 0
                while offset < len(block):
                    take = min(piece_size - len(buffer), len(block) - offset)
                    buffer.extend(block[offset : offset + take])
                    offset += take
                    if len(buffer) == piece_size:
                        sha256_hashes.append(hashlib.sha256(buffer).hexdigest())
                        sha1_hashes.append(hashlib.sha1(buffer).hexdigest())
                        buffer.clear()
    if buffer:
        sha256_hashes.append(hashlib.sha256(buffer).hexdigest())
        sha1_hashes.append(hashlib.sha1(buffer).hexdigest())
    return sha256_hashes, sha1_hashes


def _build_torrent(
    *,
    root_name: str,
    piece_size: int,
    files: Iterable[FileInfo],
    sha1_hashes: list[str],
    webseeds: Iterable[str] | None = None,
) -> tuple[str, bytes]:
    """Собрать стандартный .torrent со всеми файлами бандла.

    ``root_name`` — имя каталога релиза (``snapshots``), а не release_id:
    libtorrent сохраняет торрент в ``Path(entry.path).parent``, поэтому корень
    торрента должен совпадать с именем каталога, где лежат ``model/`` и ``agent/``.
    """
    info = {
        b"name": root_name.encode("utf-8"),
        b"piece length": int(piece_size),
        b"pieces": b"".join(bytes.fromhex(value) for value in sha1_hashes),
        b"files": [
            {
                b"length": max(0, int(item.size)),
                b"path": [part.encode("utf-8") for part in item.path.split("/") if part],
            }
            for item in files
        ],
    }
    root: dict[bytes, object] = {b"info": info}
    urls = [str(url) for url in (webseeds or []) if str(url).strip()]
    if urls:
        root[b"url-list"] = urls
    infohash = hashlib.sha1(encode_bencode(info)).hexdigest()
    return infohash, encode_bencode(root)


def _hash_range(root: Path, files: Iterable[FileInfo], offset: int, size: int) -> str:
    """SHA-256 диапазона в общем потоке файлов манифеста."""
    digest = hashlib.sha256()
    remaining = max(0, int(size))
    cursor = 0
    end = int(offset) + remaining
    for info in files:
        file_start = cursor
        file_end = cursor + max(0, int(info.size))
        cursor = file_end
        segment_start = max(int(offset), file_start)
        segment_end = min(end, file_end)
        if segment_start >= segment_end:
            continue
        target = safe_relative_path(root, info.path)
        with open(target, "rb") as fh:
            fh.seek(segment_start - file_start)
            left = segment_end - segment_start
            while left > 0:
                block = fh.read(min(_READ_BLOCK, left))
                if not block:
                    raise RuntimeError(f"файл {info.path} короче манифеста")
                digest.update(block)
                remaining -= len(block)
                left -= len(block)
    if remaining != 0:
        raise RuntimeError("не удалось прочитать весь диапазон для хеша слоя")
    return digest.hexdigest()


class BundlePacker:
    """Собрать и подписать бандл в пустом каталоге релиза."""

    def __init__(
        self,
        root: str | Path,
        *,
        piece_size: int = 16 * 1024 * 1024,
        layers: int = 24,
    ) -> None:
        if int(piece_size) <= 0:
            raise ValueError("размер куска должен быть положительным")
        self.root = Path(root)
        self.piece_size = int(piece_size)
        self.layers = max(1, int(layers))
        if self.root.exists() and any(self.root.iterdir()):
            raise RuntimeError(f"каталог релиза уже не пуст: {self.root}")

    def pack(
        self,
        *,
        release_id: str,
        name: str,
        components: Iterable[BundleComponent],
        signer: Signer,
        family: str = "bundle",
        license: str = "Apache-2.0",
        version: str = "1",
        quantization: str = "Q4_K_M",
        description: str = "",
        webseeds: Iterable[str] | None = None,
        quota_checker: Callable[[int], None] | None = None,
    ) -> PackResult:
        release_id = str(release_id or "").strip()
        name = str(name or "").strip()
        if not release_id:
            raise ValueError("release_id не может быть пустым")
        if not name:
            raise ValueError("название бандла не может быть пустым")
        items = list(components)
        if not items:
            raise ValueError("не указаны компоненты бандла")
        kinds = {str(item.kind).strip().lower() for item in items}
        if "model" not in kinds or "agent" not in kinds:
            raise ValueError("бандл должен содержать компоненты model и agent")

        names: set[str] = set()
        prefixes: set[str] = set()
        collected: list[tuple[BundleComponent, list[tuple[str, Path]]]] = []
        for item in sorted(items, key=lambda value: 0 if value.kind == "model" else 1):
            component_name = str(item.name or "").strip()
            kind = str(item.kind or "").strip().lower()
            prefix = str(item.prefix or "").strip().strip("/")
            if not component_name or component_name in names:
                raise ValueError(f"некорректное или повторное имя компонента: {component_name!r}")
            if not is_safe_relative(prefix):
                raise ValueError(f"небезопасный префикс компонента: {prefix!r}")
            if prefix in prefixes:
                raise ValueError(f"повторный префикс компонента: {prefix!r}")
            names.add(component_name)
            prefixes.add(prefix)

            source = Path(item.path).expanduser()
            source_resolved = source.resolve()
            root_resolved = self.root.resolve()
            if source_resolved == root_resolved or _is_relative_to(root_resolved, source_resolved):
                raise ValueError("источник не должен содержать каталог релиза")
            files = _iter_component_files(source, prefix)
            collected.append(
                (
                    BundleComponent(
                        component_name,
                        kind,
                        source,
                        prefix,
                        item.version,
                        item.source_url,
                        item.archive_sha256,
                    ),
                    files,
                )
            )

        total_size = sum(path.stat().st_size for _, files in collected for _, path in files)
        if total_size <= 0:
            raise ValueError("бандл не может быть пустым")
        if quota_checker is not None:
            quota_checker(total_size)

        self.root.mkdir(parents=True, exist_ok=True)
        file_infos: list[FileInfo] = []
        component_infos: list[ComponentInfo] = []
        component_content: list[list[FileInfo]] = []
        component_files: dict[str, int] = {}
        observed: set[str] = set()
        cursor = 0
        for component, files in collected:
            current: list[FileInfo] = []
            for relative, source in files:
                if relative in observed:
                    raise ValueError(f"повторный путь в бандле: {relative}")
                observed.add(relative)
                target = safe_relative_path(self.root, relative)
                if target.exists():
                    raise RuntimeError(f"конфликт файла в каталоге релиза: {relative}")
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                size = target.stat().st_size
                sha256 = hash_file(target)
                piece_start = cursor // self.piece_size
                piece_end = (
                    piece_start
                    if size <= 0
                    else (cursor + size - 1) // self.piece_size
                )
                info = FileInfo(
                    path=relative,
                    size=size,
                    priority=5,
                    piece_start=piece_start,
                    piece_end=piece_end,
                    sha256=sha256,
                )
                file_infos.append(info)
                current.append(info)
                cursor += size
            component_infos.append(
                ComponentInfo(
                    name=component.name,
                    kind=component.kind,
                    path=component.prefix,
                    size=sum(info.size for info in current),
                    file_count=len(current),
                    sha256=component_digest(current),
                    version=component.version,
                    source_url=component.source_url,
                    archive_sha256=component.archive_sha256,
                )
            )
            component_content.append(current)
            component_files[component.name] = len(current)

        model_size = sum(
            info.size
            for component, infos in zip(component_infos, component_content)
            if component.kind == "model"
            for info in infos
        )
        if model_size <= 0:
            raise ValueError("компонент model не содержит данных")
        layers = build_synthetic_layer_map(model_size, self.piece_size, self.layers)
        for layer in layers:
            layer.sha256 = _hash_range(
                self.root,
                file_infos,
                layer.piece_start * self.piece_size,
                layer.size,
            )

        webseed_list = [str(url) for url in (webseeds or []) if str(url).strip()]
        piece_hashes, sha1_hashes = _hash_pieces(self.root, file_infos, self.piece_size)
        infohash, torrent_bytes = _build_torrent(
            root_name=self.root.name,
            piece_size=self.piece_size,
            files=file_infos,
            sha1_hashes=sha1_hashes,
            webseeds=webseed_list,
        )
        manifest = Manifest(
            release_id=release_id,
            name=name,
            family=family,
            version=version,
            license=license,
            quantization=quantization,
            total_size=total_size,
            piece_size=self.piece_size,
            files=file_infos,
            layers=layers,
            infohash=infohash,
            magnet=f"magnet:?xt=urn:btih:{infohash}&dn=TorrAi-bundle",
            piece_hashes=piece_hashes,
            piece_hash_alg="sha256",
            webseeds=webseed_list,
            kind="bundle",
            components=component_infos,
            publisher="TorrAi bundle packer",
            description=description or "Локальный бандл: модель + код агента.",
        )
        sign_manifest(manifest, signer)
        return PackResult(
            manifest=manifest,
            root=self.root,
            torrent_bytes=torrent_bytes,
            component_files=component_files,
        )
