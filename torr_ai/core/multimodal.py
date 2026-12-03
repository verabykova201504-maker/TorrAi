"""Мультимодальные возможности моделей и вложения чата.

Модуль не зависит от Qt и сетевых адаптеров: он определяет, что умеет модель,
преобразует файлы в формат OpenAI content parts и сохраняет медиа на диске.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import mimetypes
import re
import struct
import time
import urllib.request
import wave
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_ATTACHMENT_BYTES = 32 * 1024 * 1024


class MediaKind(str):
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"
    FILE = "file"


MEDIA_KINDS = (MediaKind.IMAGE, MediaKind.AUDIO, MediaKind.VIDEO, MediaKind.FILE)


@dataclass
class ChatAttachment:
    """Файл, прикреплённый к сообщению, или сгенерированное медиа."""

    kind: str
    name: str
    mime: str = ""
    path: str = ""
    size: int = 0
    created_at: float = field(default_factory=time.time)
    data: bytes = field(default=b"", repr=False, compare=False)

    def to_dict(self, *, include_data: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {
            "kind": self.kind,
            "name": self.name,
            "mime": self.mime,
            "path": self.path,
            "size": self.size or len(self.data),
            "created_at": self.created_at,
        }
        if include_data:
            result["data"] = base64.b64encode(self.data).decode("ascii")
        return result

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ChatAttachment":
        data_raw = raw.get("data", "")
        data = b""
        if isinstance(data_raw, str) and data_raw:
            try:
                data = base64.b64decode(data_raw)
            except (ValueError, TypeError):
                data = b""
        return cls(
            kind=str(raw.get("kind") or MediaKind.FILE),
            name=str(raw.get("name") or "вложение"),
            mime=str(raw.get("mime") or ""),
            path=str(raw.get("path") or ""),
            size=int(raw.get("size") or len(data)),
            created_at=float(raw.get("created_at") or time.time()),
            data=data,
        )

    @property
    def suffix(self) -> str:
        return Path(self.name).suffix.lower()

    def read_bytes(self) -> bytes:
        if self.data:
            return self.data
        if self.path and Path(self.path).exists():
            return Path(self.path).read_bytes()
        return b""

    def ensure_saved(self, base_dir: str | Path) -> "ChatAttachment":
        """Скопировать байты в каталог приложения, чтобы история не зависела от исходного файла."""
        if self.path and Path(self.path).exists():
            return self
        payload = self.read_bytes()
        if not payload:
            return self
        folder = Path(base_dir)
        folder.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", self.name or "attachment")[-80:]
        digest = hashlib.sha256(payload).hexdigest()[:12]
        target = folder / f"{digest}_{safe or 'attachment'}"
        if not target.exists():
            target.write_bytes(payload)
        self.path = str(target)
        self.size = len(payload)
        self.data = b""
        return self

    def data_url(self) -> str:
        mime = self.mime or mimetypes.guess_type(self.name)[0] or "application/octet-stream"
        return f"data:{mime};base64,{base64.b64encode(self.read_bytes()).decode('ascii')}"

    def base64_data(self) -> str:
        return base64.b64encode(self.read_bytes()).decode("ascii")


@dataclass
class ModelCapabilities:
    """Автоматически определённый набор модальностей модели."""

    text: bool = True
    vision: bool = False
    audio_input: bool = False
    image_output: bool = False
    audio_output: bool = False
    video_output: bool = False
    source: str = "default"

    @property
    def image_gen(self) -> bool:
        return self.image_output

    @property
    def audio_gen(self) -> bool:
        return self.audio_output

    def supports_input(self, kind: str) -> bool:
        if kind == MediaKind.IMAGE:
            return self.vision or self.image_output
        if kind == MediaKind.AUDIO:
            return self.audio_input or self.audio_output
        return True

    def labels(self) -> list[str]:
        result = ["текст"] if self.text else []
        if self.vision:
            result.append("картинки")
        if self.audio_input:
            result.append("звук")
        if self.image_output:
            result.append("генерация картинок")
        if self.audio_output:
            result.append("озвучка")
        if self.video_output:
            result.append("видео")
        return result or ["нет данных"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "vision": self.vision,
            "audio_input": self.audio_input,
            "image_output": self.image_output,
            "audio_output": self.audio_output,
            "video_output": self.video_output,
            "input_modalities": self.input_modalities(),
            "output_modalities": self.output_modalities(),
            "source": self.source,
        }

    def input_modalities(self) -> list[str]:
        result = ["text"] if self.text else []
        if self.vision:
            result.append("image")
        if self.audio_input:
            result.append("audio")
        return result

    def output_modalities(self) -> list[str]:
        result = ["text"] if self.text else []
        if self.image_output:
            result.append("image")
        if self.audio_output:
            result.append("audio")
        if self.video_output:
            result.append("video")
        return result

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "ModelCapabilities":
        raw = raw or {}
        return cls(
            text=bool(raw.get("text", True)),
            vision=bool(raw.get("vision", False)),
            audio_input=bool(raw.get("audio_input", False)),
            image_output=bool(raw.get("image_output", False)),
            audio_output=bool(raw.get("audio_output", False)),
            video_output=bool(raw.get("video_output", False)),
            source=str(raw.get("source") or "metadata"),
        )


_CAPABILITY_PRESETS: dict[str, dict[str, bool]] = {
    "auto": {},
    "text": {},
    "vision": {"vision": True},
    "audio": {"audio_input": True},
    "multimodal": {"vision": True, "audio_input": True},
    "imagegen": {"image_output": True},
    "audiogen": {"audio_output": True},
    "all": {
        "vision": True,
        "audio_input": True,
        "image_output": True,
        "audio_output": True,
        "video_output": True,
    },
}

CAPABILITY_MODES = tuple(_CAPABILITY_PRESETS)


def _normalize(values: Any) -> set[str]:
    if isinstance(values, dict):
        return {str(key).lower() for key, value in values.items() if value}
    if isinstance(values, (list, tuple, set)):
        return {str(value).lower() for value in values}
    if isinstance(values, str):
        return {part.strip().lower() for part in re.split(r"[,\s]+", values) if part.strip()}
    return set()


def detect_capabilities(
    name: str = "",
    metadata: dict[str, Any] | None = None,
    override: str = "auto",
    description: str = "",
) -> ModelCapabilities:
    """Определить возможности по явным полям, оверрайду или имени модели."""
    preset = _CAPABILITY_PRESETS.get(str(override or "auto").strip().lower())
    if preset is None:
        preset = {}
    caps = ModelCapabilities(source="override" if override and override != "auto" else "default")
    if "all" in str(override or "").lower() or preset:
        caps.source = "override"
    for key, value in preset.items():
        setattr(caps, key, value)

    metadata = metadata or {}
    explicit_in = _normalize(
        metadata.get("input_modalities")
        or metadata.get("input_modalities_supported")
        or metadata.get("inputs")
    )
    explicit_out = _normalize(
        metadata.get("output_modalities")
        or metadata.get("output_modalities_supported")
        or metadata.get("outputs")
    )
    declared = _normalize(metadata.get("capabilities") or metadata.get("modalities"))
    tokens = explicit_in | explicit_out | declared
    if "text" in tokens:
        caps.text = True
    if tokens & {"image", "images", "vision", "image_input", "picture", "photo"}:
        caps.vision = True
    if tokens & {"audio", "audio_input", "speech", "voice"}:
        caps.audio_input = True
    if tokens & {"image_output", "image_generation", "text_to_image", "dall_e"}:
        caps.image_output = True
    if tokens & {"audio_output", "text_to_speech", "tts", "speech_output"}:
        caps.audio_output = True
    if tokens & {"video", "video_output", "text_to_video"}:
        caps.video_output = True
    if explicit_out & {"image", "images"}:
        caps.image_output = True
    if explicit_out & {"audio", "speech"}:
        caps.audio_output = True
    if explicit_in & {"image", "images"}:
        caps.vision = True
    if explicit_in & {"audio", "speech"}:
        caps.audio_input = True
    if explicit_in or explicit_out or declared:
        caps.source = "metadata"

    if override and override != "auto":
        return caps

    def mark_name() -> None:
        if caps.source == "default":
            caps.source = "name"

    text = f"{name} {description} {metadata.get('description', '')}".lower()
    generation_text = text
    if re.search(r"(dall-?e|imagen|stable[\s_-]?diffusion|sdxl|flux|midjourney|image[\s_-]?gen|text[\s_-]?to[\s_-]?image|генерац\w*\s+(картин|изображ))", text):
        caps.image_output = True
        mark_name()
        generation_text = re.sub(r"(dall-?e|imagen|stable[\s_-]?diffusion|sdxl|flux|midjourney|image[\s_-]?gen|text[\s_-]?to[\s_-]?image)", " ", generation_text)
    if re.search(r"(tts|text[\s_-]?to[\s_-]?speech|speech[\s_-]?gen|озвуч\w*|синтез\w*\s+реч)", text):
        caps.audio_output = True
        mark_name()
        generation_text = re.sub(r"(tts|text[\s_-]?to[\s_-]?speech|speech[\s_-]?gen|озвуч\w*|синтез\w*\s+реч)", " ", generation_text)
    if re.search(r"(sora|video[\s_-]?gen|text[\s_-]?to[\s_-]?video|генерац\w*\s+видео)", text):
        caps.video_output = True
        mark_name()
    if re.search(
        r"(vision|vlm|vl\b|llava|qwen[\s_-]?vl|internvl|pixtral|gpt-?4o|gpt-?4\.1|gemini|claude[\s_-]?3|o4|vision[\s_-]?language|мультимод|картинк)",
        generation_text,
    ):
        caps.vision = True
        mark_name()
    if re.search(r"(whisper|transcri|аудио|звук|речь| Dictation)", generation_text):
        caps.audio_input = True
        mark_name()
    return caps


def fetch_openai_capabilities(
    base_url: str, model: str, *, timeout: float = 1.5
) -> ModelCapabilities | None:
    """Запросить /.models у OpenAI-совместимого сервера и разобрать модальности."""
    root = str(base_url or "").rstrip("/")
    if not root:
        return None
    url = root + "/models" if root.endswith("/v1") else root + "/v1/models"
    try:
        with urllib.request.urlopen(url, timeout=max(0.2, timeout)) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except Exception:
        return None
    items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(items, list) or not items:
        return None
    wanted = str(model or "").strip()
    chosen = next(
        (item for item in items if isinstance(item, dict) and item.get("id") == wanted),
        items[0] if isinstance(items[0], dict) else None,
    )
    if not chosen:
        return None
    return detect_capabilities(
        str(chosen.get("id") or wanted),
        chosen,
        "auto",
        str(chosen.get("description") or ""),
    )


def attachment_to_content_part(attachment: ChatAttachment) -> dict[str, Any]:
    """OpenAI content part для текстового чата с вложениями."""
    payload = attachment.read_bytes()
    if not payload:
        return {"type": "text", "text": f"[вложение недоступно: {attachment.name}]"}
    if attachment.kind == MediaKind.IMAGE:
        return {
            "type": "image_url",
            "image_url": {"url": attachment.data_url(), "detail": "auto"},
        }
    if attachment.kind == MediaKind.AUDIO:
        fmt = attachment.suffix.lstrip(".") or "wav"
        return {
            "type": "input_audio",
            "input_audio": {"data": base64.b64encode(payload).decode("ascii"), "format": fmt},
        }
    return {
        "type": "file",
        "file": {
            "filename": attachment.name,
            "file_data": attachment.data_url(),
        },
    }


def parse_content_parts(
    content: Any, base_dir: str | Path | None = None
) -> tuple[str, list[ChatAttachment]]:
    """Разобрать OpenAI `content` (строка или массив part) в текст и вложения."""
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        return str(content or ""), []
    texts: list[str] = []
    attachments: list[ChatAttachment] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = str(part.get("type") or "").lower()
        if kind == "text":
            texts.append(str(part.get("text") or ""))
            continue
        attachment: ChatAttachment | None = None
        if kind == "image_url":
            url = str((part.get("image_url") or {}).get("url") or "")
            raw = _decode_inline(url, default_mime="image/png")
            if raw:
                attachment = ChatAttachment(MediaKind.IMAGE, "image.png", "image/png", data=raw)
            else:
                texts.append("[изображение по ссылке]")
        elif kind == "input_audio":
            audio = part.get("input_audio") or {}
            fmt = str(audio.get("format") or "wav").lstrip(".") or "wav"
            raw = _decode_inline(audio.get("data") or "", default_mime=f"audio/{fmt}")
            if raw:
                attachment = ChatAttachment(
                    MediaKind.AUDIO, f"audio.{fmt}", f"audio/{fmt}", data=raw
                )
            else:
                texts.append("[аудио]")
        elif kind == "file":
            file_part = part.get("file") or {}
            url = str(file_part.get("file_data") or "")
            raw = _decode_inline(url)
            mime = mimetypes.guess_type(str(file_part.get("filename") or ""))[0]
            if raw:
                kind_name = _kind_for_mime(mime, str(file_part.get("filename") or ""))
                attachment = ChatAttachment(
                    kind_name, str(file_part.get("filename") or "file"), mime or "", data=raw
                )
        if attachment is not None:
            if base_dir:
                attachment.ensure_saved(base_dir)
            attachments.append(attachment)
    return "\n".join(part for part in texts if part), attachments


def _decode_inline(value: Any, default_mime: str = "") -> bytes:
    text = str(value or "").strip()
    if not text:
        return b""
    if text.startswith("data:"):
        try:
            header, encoded = text.split(",", 1)
            return base64.b64decode(encoded) if ";base64" in header else encoded.encode("utf-8")
        except (ValueError, TypeError):
            return b""
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, TypeError):
        return b""


def _kind_for_mime(mime: str, name: str) -> str:
    mime = (mime or "").lower()
    if mime.startswith("image/") or Path(name).suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}:
        return MediaKind.IMAGE
    if mime.startswith("audio/") or Path(name).suffix.lower() in {".wav", ".mp3", ".ogg", ".m4a", ".flac"}:
        return MediaKind.AUDIO
    if mime.startswith("video/") or Path(name).suffix.lower() in {".mp4", ".webm", ".mov", ".avi"}:
        return MediaKind.VIDEO
    return MediaKind.FILE


def load_attachment(
    path: str | Path, kind: str | None = None, max_bytes: int | None = None
) -> ChatAttachment:
    source = Path(path)
    if not source.exists() or not source.is_file():
        raise ValueError(f"файл не найден: {source}")
    size = source.stat().st_size
    limit = int(max_bytes or MAX_ATTACHMENT_BYTES)
    if size > limit:
        raise ValueError(f"файл слишком большой: {size} байт (лимит {limit})")
    mime = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
    resolved = kind or _kind_for_mime(mime, source.name)
    return ChatAttachment(resolved, source.name, mime, data=source.read_bytes(), size=size)


def save_media_bytes(
    base_dir: str | Path,
    data: bytes,
    kind: str = MediaKind.FILE,
    name: str = "media",
    mime: str = "",
) -> ChatAttachment:
    if not data:
        raise ValueError("пустые медиаданные")
    attachment = ChatAttachment(kind, name, mime or mimetypes.guess_type(name)[0] or "", data=data)
    return attachment.ensure_saved(base_dir)


def prompt_with_attachments(prompt: str, attachments: list[ChatAttachment] | None) -> str:
    text = str(prompt or "").strip()
    if not attachments:
        return text
    labels = ", ".join(f"{item.kind}: {item.name}" for item in attachments)
    return f"{text}\n[Вложения: {labels}]" if text else f"[Вложения: {labels}]"


def make_demo_image(text: str = "", width: int = 320, height: int = 160) -> bytes:
    """Детерминированная PNG-картинка для демо-режима генерации."""
    seed = int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:4], "big")
    rows: list[bytes] = []
    for y in range(height):
        row = bytearray()
        for x in range(width):
            wave = (x + y + seed % 64) % 96
            row.extend(
                (
                    40 + (x * 90 // max(1, width)),
                    60 + (wave * 2),
                    110 + (y * 90 // max(1, height)),
                )
            )
        rows.append(bytes(row))
    raw = b"".join(b"\x00" + row for row in rows)

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


def make_demo_audio(seconds: float = 1.2) -> bytes:
    """Небольшой WAV-сигнал для демо-режима озвучки."""
    rate = 8000
    frames = int(rate * max(0.2, min(seconds, 5.0)))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        samples = bytearray()
        for index in range(frames):
            envelope = min(1.0, index / 400.0, (frames - index) / 800.0)
            value = int(9000 * envelope * math.sin(2 * math.pi * 440 * index / rate))
            samples.extend(struct.pack("<h", value))
        wav.writeframes(bytes(samples))
    return buffer.getvalue()
