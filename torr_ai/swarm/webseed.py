"""Web-seeds для холодного старта: HTTP(S) Range и шаблоны URL слоёв (R1/R4/R6).

Web-seed не является доверенным: байты принимаются только если SHA-256 слоя
совпадает с подписанным манифестом. Поддерживаются две формы:

* базовый URL каталога — запрашивается файл манифеста с HTTP Range по диапазону
  кусков слоя;
* URL файла из BEP19 ``url-list`` торрента — используется как есть (Range по
  этому файлу), а не как база каталога;
* шаблон URL — ``{release}``/``{release_id}``, ``{index}``, ``{name}``, ``{file}``,
  ``{sha}``/``{sha256}``; ответ уже считается байтами одного слоя.
"""
from __future__ import annotations

import hashlib
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..core.models import Settings, TorrentEntry
from .bep19 import webseeds_from_torrent

MAX_WEBSEED_BYTES = 512 * 1024 * 1024
_TEMPLATE_FIELDS = ("release", "release_id", "index", "name", "file", "sha", "sha256")


@dataclass(frozen=True)
class WebSeedCandidate:
    url: str
    byte_range: tuple[int, int] | None = None


class WebSeedClient:
    """Простой HTTP(S)-источник слоёв на случай, когда пиров и узлов ещё нет."""

    def __init__(
        self,
        settings: Settings,
        log=None,
        torrent_path: Callable[[str], Path | str | None] | None = None,
    ) -> None:
        self.settings = settings
        self.log = log
        self.torrent_path = torrent_path

    def _say(self, message: str) -> None:
        if self.log:
            try:
                self.log(message)
            except Exception:
                pass

    def urls(self, manifest, entry: TorrentEntry | None = None) -> list[str]:
        """URL из настроек, манифеста и BEP19 ``url-list`` торрента."""
        raw = list(getattr(self.settings, "webseed_urls", []) or [])
        raw.extend(getattr(manifest, "webseeds", []) or [])
        torrent_path = None
        if self.torrent_path and entry is not None:
            try:
                torrent_path = self.torrent_path(entry.id)
            except Exception:
                torrent_path = None
        if torrent_path:
            raw.extend(webseeds_from_torrent(torrent_path))
        result: list[str] = []
        for item in raw:
            url = str(item).strip().rstrip("/")
            if not url:
                continue
            if urllib.parse.urlparse(url).scheme not in ("http", "https"):
                continue
            if url not in result:
                result.append(url)
        return result

    def candidates(self, entry: TorrentEntry, index: int) -> list[WebSeedCandidate]:
        manifest = entry.manifest
        if index < 0 or index >= len(manifest.layers):
            return []
        layer = manifest.layers[index]
        piece_size = max(1, manifest.piece_size)
        # TEST-03: диапазон — байтовая область слоя (offset+size), та же, что
        # хэширует hash_layer_bytes. Раньше брался весь диапазон кусков от
        # piece_start*piece_size, и слои одного куска получали чужие байты.
        start = getattr(layer, "offset", 0) or layer.piece_start * piece_size
        end = start + max(0, int(layer.size)) - 1 if layer.size else (layer.piece_end + 1) * piece_size - 1
        file = next(
            (
                item
                for item in manifest.files
                if item.piece_start <= layer.piece_start <= item.piece_end
            ),
            manifest.files[0] if manifest.files else None,
        )
        replacements = {
            "release": urllib.parse.quote(manifest.release_id, safe=""),
            "release_id": urllib.parse.quote(manifest.release_id, safe=""),
            "index": str(index),
            "name": urllib.parse.quote(layer.name, safe=""),
            "file": urllib.parse.quote((file.path if file else f"layer-{index}.bin").replace("\\", "/"), safe="/"),
            "sha": layer.sha256,
            "sha256": layer.sha256,
        }
        result: list[WebSeedCandidate] = []
        for base in self.urls(manifest, entry):
            if any("{" + field + "}" in base for field in _TEMPLATE_FIELDS):
                try:
                    result.append(WebSeedCandidate(base.format(**replacements)))
                except (KeyError, ValueError):
                    continue
                continue
            file_name = urllib.parse.unquote(urllib.parse.urlparse(base).path).rstrip("/").rsplit("/", 1)[-1]
            if file and file_name == file.path.replace("\\", "/").rsplit("/", 1)[-1]:
                # BEP19 single-file: url-list уже указывает на сам файл.
                result.append(WebSeedCandidate(base, (start, end)))
            elif file:
                result.append(
                    WebSeedCandidate(
                        base + "/" + urllib.parse.quote(file.path.replace("\\", "/"), safe="/"),
                        (start, end),
                    )
                )
            else:
                result.append(WebSeedCandidate(base + f"/layer-{index}.bin"))
        return result

    def _download(self, candidate: WebSeedCandidate, expected_size: int) -> bytes:
        timeout = max(1, int(getattr(self.settings, "webseed_timeout_ms", 5000))) / 1000.0
        headers = {"User-Agent": "TorrAi/0.1"}
        if candidate.byte_range:
            start, end = candidate.byte_range
            headers["Range"] = f"bytes={start}-{end}"
        request = urllib.request.Request(candidate.url, headers=headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200) or 200)
            if candidate.byte_range and status == 206:
                limit = min(max(expected_size, 1), MAX_WEBSEED_BYTES)
                body = response.read(limit + 1)
                if len(body) > limit:
                    raise ValueError("web-seed отдал слишком много байтов")
                return body[:expected_size]
            if candidate.byte_range and status == 200:
                start, end = candidate.byte_range
                limit = min(end + 1, MAX_WEBSEED_BYTES)
                body = response.read(limit)
                if len(body) <= end:
                    raise ValueError("web-seed не поддержал Range и отдал короткий файл")
                return body[start : end + 1]
            limit = min(max(expected_size, 1), MAX_WEBSEED_BYTES)
            body = response.read(limit + 1)
            if len(body) > limit:
                raise ValueError("web-seed отдал слишком много байтов")
            return body[:expected_size]

    def fetch_layer(
        self, entry: TorrentEntry, index: int, expected_sha: str = ""
    ) -> bytes | None:
        """Вернуть байты слоя или ``None``, если ни один web-seed не подошёл."""
        if not getattr(self.settings, "webseeds_enabled", True):
            return None
        layer = entry.manifest.layers[index]
        for candidate in self.candidates(entry, index):
            try:
                data = self._download(candidate, layer.size)
                digest = hashlib.sha256(data).hexdigest()
                if expected_sha and digest != expected_sha:
                    self._say(
                        f"web-seed: отклонён слой {index} с хешем {digest[:12]}…, ждали {expected_sha[:12]}…"
                    )
                    continue
                self._say(f"web-seed: слой {index} получен из {candidate.url}")
                return data
            except Exception as exc:
                self._say(f"web-seed: {candidate.url} не отдал слой {index}: {exc}")
        return None
