"""Загрузка кода агента по URL с обязательной проверкой SHA-256.

Ссылка разрешена только на ``http``/``https``. Архив скачивается во временный
файл, сверяется с SHA-256 из подписанного манифеста и только потом безопасно
распаковывается: без абсолютных путей, ``..``, символических ссылок и
zip-бомб. Код агента остаётся данными: модуль ничего не запускает.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tarfile
import tempfile
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

_MAX_DOWNLOAD_BYTES = 2 * 1024**3
_MAX_UNPACKED_BYTES = 4 * 1024**3
_MAX_ARCHIVE_ENTRIES = 20_000
_READ_BLOCK = 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class FetchResult:
    path: Path
    sha256: str
    url: str
    size: int


def _validate_url(url: str) -> str:
    value = str(url or "").strip()
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("ссылка на агента должна начинаться с http:// или https://")
    if not parsed.netloc:
        raise ValueError("в ссылке на агента нет хоста")
    return value


_HF_HOSTS = {"huggingface.co", "www.huggingface.co", "hf.co"}


def is_huggingface_url(url: str) -> bool:
    return urllib.parse.urlparse(str(url or "")).hostname in _HF_HOSTS


def normalise_huggingface_url(url: str) -> str:
    """Нормализовать ссылку Hugging Face к прямой ``/resolve/`` (MODEL-02).

    ``/blob/<rev>/<file>`` и ``/raw/<rev>/<file>`` ведут на HTML-страницу;
    скачивание работает только через ``/resolve/<rev>/<file>``. Короткий
    хост ``hf.co`` разворачивается в ``huggingface.co``. Остальные URL —
    без изменений.
    """
    value = str(url or "").strip()
    parsed = urllib.parse.urlparse(value)
    if parsed.hostname not in _HF_HOSTS:
        return value
    segments = [seg for seg in parsed.path.split("/") if seg]
    for marker in ("blob", "raw"):
        if marker in segments:
            idx = segments.index(marker)
            segments[idx] = "resolve"
            break
    path = "/" + "/".join(segments) if segments else "/"
    return urllib.parse.urlunparse(
        parsed._replace(netloc="huggingface.co", path=path)
    )


def huggingface_file_name(url: str) -> str:
    """Имя .gguf файла из HF-ссылки (для названия/размера в UI), пусто если не файл."""
    parsed = urllib.parse.urlparse(normalise_huggingface_url(url))
    if parsed.hostname not in _HF_HOSTS:
        return ""
    segments = [seg for seg in parsed.path.split("/") if seg]
    if "resolve" not in segments or not segments[-1].lower().endswith(".gguf"):
        return ""
    return urllib.parse.unquote(segments[-1])


def _validate_sha256(value: str) -> str:
    digest = str(value or "").strip().lower()
    if not _SHA256_RE.match(digest):
        raise ValueError("для агента по ссылке обязателен SHA-256 (64 hex-символа)")
    return digest


def download_file(
    url: str,
    dest: Path,
    *,
    expected_sha256: str = "",
    timeout: float = 60.0,
    max_bytes: int = _MAX_DOWNLOAD_BYTES,
) -> tuple[int, str]:
    """Скачать URL в ``dest`` и вернуть (размер, SHA-256)."""
    url = normalise_huggingface_url(_validate_url(url))
    expected = _validate_sha256(expected_sha256) if expected_sha256 else ""
    dest.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    request = urllib.request.Request(url, headers={"User-Agent": "TorrAi/agent-fetch"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        length = response.headers.get("Content-Length")
        if length:
            try:
                declared = int(length)
            except ValueError:
                declared = 0
            if declared > max_bytes:
                raise ValueError("архив агента больше допустимого размера")
        with open(dest, "wb") as fh:
            while block := response.read(_READ_BLOCK):
                size += len(block)
                if size > max_bytes:
                    raise ValueError("архив агента больше допустимого размера")
                digest.update(block)
                fh.write(block)
    actual = digest.hexdigest()
    if expected and actual != expected:
        try:
            dest.unlink()
        except OSError:
            pass
        raise ValueError("SHA-256 архива агента не совпал с ожидаемым")
    return size, actual


def _safe_member_path(name: str) -> PurePosixPath:
    normalized = str(name or "").replace("\\", "/").strip()
    if not normalized or normalized.endswith("/"):
        normalized = normalized.rstrip("/")
    parts = PurePosixPath(normalized)
    if not normalized or parts.is_absolute():
        raise ValueError(f"небезопасный путь в архиве: {name!r}")
    if any(part in ("", ".", "..") for part in parts.parts):
        raise ValueError(f"небезопасный путь в архиве: {name!r}")
    if parts.parts and ":" in parts.parts[0]:
        raise ValueError(f"небезопасный путь в архиве: {name!r}")
    return parts


def _target_under(root: Path, relative: PurePosixPath) -> Path:
    target = root.joinpath(*relative.parts)
    try:
        target.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError(f"путь выходит за каталог распаковки: {relative}") from exc
    return target


def _extract_zip(archive: Path, dest: Path) -> None:
    with zipfile.ZipFile(archive) as bundle:
        members = bundle.infolist()
        if len(members) > _MAX_ARCHIVE_ENTRIES:
            raise ValueError("в архиве агента слишком много файлов")
        total = 0
        for info in members:
            if info.flag_bits & 0x1:
                raise ValueError("зашифрованные архивы агента не поддерживаются")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise ValueError("символические ссылки в архиве агента запрещены")
            relative = _safe_member_path(info.filename)
            target = _target_under(dest, relative)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total += max(0, int(info.file_size))
            if total > _MAX_UNPACKED_BYTES:
                raise ValueError("распакованный архив агента слишком большой")
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(info) as source, open(target, "wb") as output:
                shutil.copyfileobj(source, output, _READ_BLOCK)


def _extract_tar(archive: Path, dest: Path) -> None:
    with tarfile.open(archive) as bundle:
        members = bundle.getmembers()
        if len(members) > _MAX_ARCHIVE_ENTRIES:
            raise ValueError("в архиве агента слишком много файлов")
        total = 0
        for info in members:
            if info.issym() or info.islnk() or info.ischr() or info.isblk() or info.isfifo():
                raise ValueError("ссылки и устройства в архиве агента запрещены")
            relative = _safe_member_path(info.name)
            target = _target_under(dest, relative)
            if info.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not info.isfile():
                continue
            total += max(0, int(info.size))
            if total > _MAX_UNPACKED_BYTES:
                raise ValueError("распакованный архив агента слишком большой")
            source = bundle.extractfile(info)
            if source is None:
                raise ValueError(f"не удалось прочитать файл архива: {info.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with source, open(target, "wb") as output:
                shutil.copyfileobj(source, output, _READ_BLOCK)


def extract_archive(archive: str | Path, dest: str | Path) -> Path:
    """Безопасно распаковать zip/tar(.gz) в пустой каталог."""
    source = Path(archive)
    target = Path(dest)
    if target.exists() and any(target.iterdir()):
        raise RuntimeError(f"каталог распаковки уже не пуст: {target}")
    target.mkdir(parents=True, exist_ok=True)
    try:
        if zipfile.is_zipfile(source):
            _extract_zip(source, target)
        elif tarfile.is_tarfile(source):
            _extract_tar(source, target)
        else:
            raise ValueError("поддерживаются только zip и tar/tar.gz архивы агента")
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise
    entries = list(target.iterdir())
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return target


def fetch_agent_archive(
    url: str,
    sha256: str,
    dest: str | Path,
    *,
    timeout: float = 60.0,
) -> FetchResult:
    """Скачать, проверить и распаковать архив агента в ``dest``."""
    url = _validate_url(url)
    expected = _validate_sha256(sha256)
    target = Path(dest)
    if target.exists() and any(target.iterdir()):
        raise RuntimeError(f"каталог агента уже не пуст: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="torrai-agent-", suffix=".archive", dir=str(target.parent))
    os.close(fd)
    temp = Path(temp_name)
    try:
        size, actual = download_file(
            url, temp, expected_sha256=expected, timeout=timeout
        )
        root = extract_archive(temp, target)
        return FetchResult(path=root, sha256=actual, url=url, size=size)
    finally:
        try:
            temp.unlink()
        except OSError:
            pass
