"""BEP19 web-seeds (``url-list``) для торрент-файлов TorrAi.

BEP19 хранит HTTP(S)-источники в ``url-list`` торрента. libtorrent использует
их сам, но слойный загрузчик и UI тоже должны видеть эти адреса. Все URL
рассматриваются как недоверенные: байты принимаются только после проверки
SHA-256 против подписанного манифеста (R1).
"""
from __future__ import annotations

import hashlib
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from ..core.models import FileInfo, Settings
from ..core.paths import torrent_path_parts

MAX_TORRENT_BYTES = 64 * 1024 * 1024
_MAX_DEPTH = 64
_MAX_ITEMS = 100_000


class BencodeError(ValueError):
    """Некорректный или слишком большой bencode."""


def decode_bencode(data: bytes) -> Any:
    """Минимальный безопасный декодер bencode для метаданных торрента."""
    if len(data) > MAX_TORRENT_BYTES:
        raise BencodeError("торрент слишком большой")
    pos = 0

    def parse(depth: int) -> Any:
        nonlocal pos
        if depth > _MAX_DEPTH:
            raise BencodeError("слишком глубокий bencode")
        if pos >= len(data):
            raise BencodeError("оборванный bencode")
        marker = data[pos : pos + 1]
        if marker == b"i":
            end = data.find(b"e", pos + 1)
            if end < 0:
                raise BencodeError("нет завершения целого числа")
            token = data[pos + 1 : end]
            if not token or token.startswith(b"-0") or (token.startswith(b"0") and len(token) > 1):
                raise BencodeError("некорректное целое число")
            try:
                value = int(token)
            except ValueError as exc:
                raise BencodeError("некорректное целое число") from exc
            pos = end + 1
            return value
        if marker == b"l":
            pos += 1
            result: list[Any] = []
            while pos < len(data) and data[pos : pos + 1] != b"e":
                result.append(parse(depth + 1))
                if len(result) > _MAX_ITEMS:
                    raise BencodeError("слишком много элементов")
            if pos >= len(data):
                raise BencodeError("незакрытый список")
            pos += 1
            return result
        if marker == b"d":
            pos += 1
            result_dict: dict[bytes, Any] = {}
            while pos < len(data) and data[pos : pos + 1] != b"e":
                key = parse(depth + 1)
                if not isinstance(key, bytes):
                    raise BencodeError("ключ словаря должен быть строкой")
                result_dict[key] = parse(depth + 1)
                if len(result_dict) > _MAX_ITEMS:
                    raise BencodeError("слишком много ключей")
            if pos >= len(data):
                raise BencodeError("незакрытый словарь")
            pos += 1
            return result_dict
        if marker.isdigit():
            colon = data.find(b":", pos)
            if colon < 0:
                raise BencodeError("нет разделителя строки")
            try:
                length = int(data[pos:colon])
            except ValueError as exc:
                raise BencodeError("некорректная длина строки") from exc
            if length < 0 or colon + 1 + length > len(data):
                raise BencodeError("строка выходит за границы")
            value = data[colon + 1 : colon + 1 + length]
            pos = colon + 1 + length
            return value
        raise BencodeError("неизвестный токен bencode")

    value = parse(0)
    if pos != len(data):
        raise BencodeError("лишние байты после bencode")
    return value


def encode_bencode(value: Any) -> bytes:
    """Каноническая кодировка bencode (нужна для infohash в тестах/импорте)."""
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, int):
        return b"i" + str(value).encode("ascii") + b"e"
    if isinstance(value, str):
        value = value.encode("utf-8")
    if isinstance(value, bytes):
        return str(len(value)).encode("ascii") + b":" + value
    if isinstance(value, (list, tuple)):
        return b"l" + b"".join(encode_bencode(item) for item in value) + b"e"
    if isinstance(value, dict):
        items: list[tuple[bytes, Any]] = []
        for key, item in value.items():
            if isinstance(key, str):
                key = key.encode("utf-8")
            if not isinstance(key, bytes):
                raise BencodeError("ключ словаря должен быть строкой")
            items.append((key, item))
        items.sort(key=lambda pair: pair[0])
        return b"d" + b"".join(encode_bencode(k) + encode_bencode(v) for k, v in items) + b"e"
    raise BencodeError(f"неподдерживаемый тип bencode: {type(value).__name__}")


def build_torrent_info(
    *,
    root_name: str,
    piece_size: int,
    files: Iterable[FileInfo],
    sha1_piece_hashes: Iterable[str],
) -> dict[bytes, Any]:
    """Единый multi-file ``info`` для наших .torrent (MODEL-04).

    Пути файлов берутся из манифеста как есть (``model/<name>``,
    ``agent/<name>``), ``root_name`` — имя каталога релиза. Один источник
    истины для URL-импорта, бандлов и fallback libtorrent-создания.
    """
    return {
        b"name": str(root_name).encode("utf-8"),
        b"piece length": int(piece_size),
        b"pieces": b"".join(bytes.fromhex(str(h)) for h in sha1_piece_hashes),
        b"files": [
            {
                b"length": max(0, int(item.size)),
                b"path": [part.encode("utf-8") for part in torrent_path_parts(item.path)],
            }
            for item in files
        ],
    }


def build_torrent_bytes(
    *,
    root_name: str,
    piece_size: int,
    files: Iterable[FileInfo],
    sha1_piece_hashes: Iterable[str],
    webseeds: Iterable[str] | None = None,
) -> tuple[str, bytes]:
    """Собрать .torrent; вернуть ``(infohash, bytes)``. См. :func:`build_torrent_info`."""
    info = build_torrent_info(
        root_name=root_name,
        piece_size=piece_size,
        files=files,
        sha1_piece_hashes=sha1_piece_hashes,
    )
    root: dict[bytes, Any] = {b"info": info}
    urls = [str(url) for url in (webseeds or []) if str(url).strip()]
    if urls:
        root[b"url-list"] = urls
    return hashlib.sha1(encode_bencode(info)).hexdigest(), encode_bencode(root)


def parse_magnet_infohash(value: str) -> str:
    """Infohash (40 hex) из magnet-ссылки ``xt=urn:btih:`` (hex или base32)."""
    import base64

    text = str(value or "").strip()
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() != "magnet":
        raise ValueError("нужна magnet-ссылка вида magnet:?xt=urn:btih:<infohash>")
    xt = ""
    for pair in parsed.query.split("&"):
        key, _, val = pair.partition("=")
        if key.strip().lower() == "xt":
            xt = urllib.parse.unquote(val).strip()
            break
    if not xt.lower().startswith("urn:btih:"):
        raise ValueError("magnet без xt=urn:btih:<infohash> не поддерживается")
    digest = xt[len("urn:btih:"):].strip()
    if len(digest) == 40:
        try:
            int(digest, 16)
        except ValueError as exc:
            raise ValueError("infohash в magnet должен быть 40 hex-символов") from exc
        return digest.lower()
    if len(digest) == 32:
        try:
            raw = base64.b32decode(digest.upper())
        except Exception as exc:
            raise ValueError("infohash в magnet должен быть 40 hex или 32 base32") from exc
        if len(raw) == 20:
            return raw.hex()
    raise ValueError("infohash в magnet должен быть 40 hex или 32 base32 символа")


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value
    return ""


def normalise_webseeds(values: Iterable[Any]) -> list[str]:
    """Оставить только http(s)-URL, убрать пустые и повторы."""
    result: list[str] = []
    for value in values:
        url = _text(value).strip()
        if not url:
            continue
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            continue
        if url not in result:
            result.append(url)
    return result


def webseeds_from_torrent_bytes(data: bytes) -> list[str]:
    try:
        root = decode_bencode(data)
    except BencodeError:
        return []
    if not isinstance(root, dict):
        return []
    raw = root.get(b"url-list")
    if raw is None:
        raw = root.get("url-list")
    if isinstance(raw, bytes):
        candidates: list[Any] = [raw]
    elif isinstance(raw, list):
        candidates = raw
    else:
        return []
    return normalise_webseeds(candidates)


def webseeds_from_torrent(path: str | Path) -> list[str]:
    try:
        torrent = Path(path)
        if torrent.stat().st_size > MAX_TORRENT_BYTES:
            return []
        data = torrent.read_bytes()
    except (OSError, ValueError):
        return []
    return webseeds_from_torrent_bytes(data)


@dataclass(frozen=True)
class TorrentSummary:
    infohash: str
    name: str
    total_size: int
    piece_size: int
    files: list[FileInfo]
    webseeds: list[str]
    piece_hashes: list[str] = field(default_factory=list)  # SHA-1 из .torrent


def torrent_summary(data: bytes) -> TorrentSummary:
    """Извлечь метаданные торрента, включая BEP19 ``url-list``."""
    if len(data) > MAX_TORRENT_BYTES:
        raise BencodeError("торрент слишком большой")
    root = decode_bencode(data)
    if not isinstance(root, dict) or not isinstance(root.get(b"info"), dict):
        raise BencodeError("в торренте нет секции info")
    info = root[b"info"]
    piece_size = int(info.get(b"piece length", 0) or 0)
    pieces = info.get(b"pieces", b"")
    if piece_size <= 0 or not isinstance(pieces, bytes) or len(pieces) % 20 != 0:
        raise BencodeError("некорректные куски торрента")
    name = _text(info.get(b"name", b"torrent")).strip() or "torrent"

    if b"length" in info:
        length = max(0, int(info[b"length"]))
        files = [
            FileInfo(
                name,
                length,
                5,
                0,
                max(0, (length + piece_size - 1) // piece_size - 1),
            )
        ]
        total = length
    else:
        raw_files = info.get(b"files", [])
        if not isinstance(raw_files, list) or not raw_files:
            raise BencodeError("в торренте нет файлов")
        files = []
        cursor = 0
        for item in raw_files:
            if not isinstance(item, dict):
                raise BencodeError("некорректный список файлов")
            length = max(0, int(item.get(b"length", 0) or 0))
            parts = item.get(b"path", [])
            if not isinstance(parts, list):
                parts = []
            path = "/".join(_text(part) for part in parts).strip("/") or name
            start = cursor // piece_size
            end = (cursor + length - 1) // piece_size if length else start
            files.append(FileInfo(path, length, 5, start, end))
            cursor += length
        total = cursor
    if total <= 0:
        raise BencodeError("пустой торрент")

    return TorrentSummary(
        infohash=hashlib.sha1(encode_bencode(info)).hexdigest(),
        name=name,
        total_size=total,
        piece_size=piece_size,
        files=files,
        webseeds=webseeds_from_torrent_bytes(data),
        piece_hashes=[pieces[i : i + 20].hex() for i in range(0, len(pieces), 20)],
    )


def collect_webseeds(
    settings: Settings,
    manifest: Any,
    torrent_path: str | Path | None = None,
) -> list[str]:
    """Settings + подписанный манифест + BEP19 ``url-list`` торрента."""
    raw = list(getattr(settings, "webseed_urls", []) or [])
    raw.extend(getattr(manifest, "webseeds", []) or [])
    if torrent_path:
        raw.extend(webseeds_from_torrent(torrent_path))
    return normalise_webseeds(raw)
