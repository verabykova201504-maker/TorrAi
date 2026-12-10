"""Local OpenAI-compatible HTTP/SSE endpoint (R9: bind to localhost only)."""
from __future__ import annotations

import base64
import json
import queue
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from .. import __version__
from ..core.models import ChatMessage, ChatParams, ChatSession, Settings
from ..core.multimodal import ChatAttachment, parse_content_parts


def openapi_schema() -> dict:
    """OPS-06: OpenAPI 3.0 схема локального API (эндпоинт GET /openapi.json)."""
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "TorrAi local API",
            "version": __version__,
            "description": "OpenAI-compatible local API: models, status, chat completions (SSE), images, audio.",
        },
        "paths": {
            "/v1/models": {
                "get": {
                    "summary": "List releases",
                    "responses": {"200": {"description": "Model list"}},
                }
            },
            "/v1/status": {
                "get": {
                    "summary": "Runtime status",
                    "responses": {"200": {"description": "Status snapshot"}},
                }
            },
            "/v1/orchestrator/state": {
                "get": {
                    "summary": "Orchestrator snapshot",
                    "parameters": [
                        {
                            "name": "release_id",
                            "in": "query",
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {"200": {"description": "Orchestrator state"}},
                }
            },
            "/v1/chat/completions": {
                "post": {
                    "summary": "Chat completions (SSE when stream=true)",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "model": {"type": "string"},
                                        "messages": {"type": "array", "items": {"type": "object"}},
                                        "stream": {"type": "boolean", "default": False},
                                        "temperature": {"type": "number"},
                                        "top_p": {"type": "number"},
                                        "max_tokens": {"type": "integer"},
                                        "seed": {"type": "integer"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Completion or SSE stream"},
                        "404": {"description": "Unknown model"},
                    },
                }
            },
            "/v1/images/generations": {
                "post": {
                    "summary": "Generate image",
                    "responses": {"200": {"description": "Image data"}},
                }
            },
            "/v1/audio/speech": {
                "post": {
                    "summary": "Text to speech",
                    "responses": {"200": {"description": "Audio bytes"}},
                }
            },
            "/openapi.json": {
                "get": {
                    "summary": "This OpenAPI schema",
                    "responses": {"200": {"description": "OpenAPI document"}},
                }
            },
        },
    }


def make_handler(gateway, entries_provider: Callable[[], list]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            pass

        # ---------- responses ----------
        def _json(self, payload: object, code: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def _binary(self, payload: bytes, mime: str, code: int = 200) -> None:
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(payload)

        def _sse(
            self,
            text: str = "",
            media: list[ChatAttachment] | None = None,
            error: bool = False,
            error_code: str = "",
        ) -> None:
            delta: dict[str, object] = {}
            if text:
                delta["content"] = text
            if media:
                delta["media"] = [item.to_dict() for item in media]
            if error:
                delta["error"] = {"code": error_code, "message": text}
            data = json.dumps(
                {
                    "id": "chatcmpl-torrai",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                },
                ensure_ascii=False,
            )
            self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
            self.wfile.flush()

        # ---------- helpers ----------
        def _runtime_timeout(self) -> float:
            value = int(getattr(gateway.settings, "runtime_request_timeout_ms", 0) or 0)
            return max(60.0, value / 1000.0)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return {}
            return payload if isinstance(payload, dict) else {}

        def _media_dir(self) -> Path:
            folder = str(
                getattr(gateway.settings, "chat_media_dir", "chat_media") or "chat_media"
            )
            path = Path(folder)
            return path if path.is_absolute() else Path(gateway.settings.data_dir) / path

        def _entry(self, release_id: str):
            entries = entries_provider()
            return next(
                (item for item in entries if item.id == release_id),
                entries[0] if entries else None,
            )

        def _peers(self, entry) -> list:
            if entry is None or getattr(gateway.settings, "inference_mode", "") != "distributed":
                return []
            return list(entry.peer_list)

        def _session(self, release_id: str) -> ChatSession:
            return ChatSession(id="api-" + str(id(self)), title="API", release_id=release_id)

        def _params(self, payload: dict) -> ChatParams:
            try:
                priority = max(0, min(9, int(payload.get("priority", 5))))
            except (TypeError, ValueError):
                priority = 5
            return ChatParams(
                temperature=float(payload.get("temperature", 0.7)),
                top_p=float(payload.get("top_p", 0.9)),
                max_tokens=int(payload.get("max_tokens", 512)),
                system_prompt=str(payload.get("system_prompt") or "Ты полезный локальный ИИ-помощник TorrAi."),
                priority=priority,
            )

        def _parse_messages(self, messages: list) -> tuple[str, list[ChatAttachment], list[ChatMessage]]:
            history: list[ChatMessage] = []
            prompt = ""
            attachments: list[ChatAttachment] = []
            for index, item in enumerate(messages):
                if not isinstance(item, dict):
                    continue
                text, parts = parse_content_parts(item.get("content", ""), self._media_dir())
                role = str(item.get("role") or "user")
                if index == len(messages) - 1:
                    prompt, attachments = text, parts
                else:
                    history.append(ChatMessage(role, text, attachments=parts))
            return prompt, attachments, history

        def _collect(
            self,
            session: ChatSession,
            prompt: str,
            entry,
            attachments: list[ChatAttachment] | None,
            task: str,
            history: list[ChatMessage] | None,
            timeout: float | None = None,
        ) -> tuple[str, list[ChatAttachment]]:
            timeout = self._runtime_timeout() if timeout is None else timeout
            parts: list[str] = []
            media: list[ChatAttachment] = []
            done = threading.Event()

            def on_chunk(chunk) -> None:
                if chunk.text:
                    parts.append(chunk.text)
                if chunk.media:
                    media.extend(chunk.media)
                if chunk.done or chunk.stats:
                    done.set()

            gateway.stream(
                session,
                prompt,
                entry,
                self._peers(entry),
                on_chunk,
                attachments,
                task,
                history,
            )
            done.wait(timeout=timeout)
            return "".join(parts), media

        def _orchestrator(self):
            return getattr(gateway, "orchestrator", None)

        def _orchestrator_state(self) -> dict:
            orchestrator = self._orchestrator()
            if orchestrator is None:
                return {"enabled": False, "reason": "оркестратор не подключён"}
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            release_id = (params.get("release_id") or [""])[0]
            entry = self._entry(release_id) if release_id else None
            provider = getattr(gateway, "orchestrator_state_provider", None)
            try:
                if provider is not None:
                    snapshot = provider(release_id)
                else:
                    snapshot = orchestrator.snapshot(entry)
                snapshot["enabled"] = True
                return snapshot
            except Exception as exc:
                return {"enabled": False, "reason": str(exc)}

        # ---------- GET ----------
        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/openapi.json"):
                self._json(openapi_schema())
                return
            if self.path.startswith("/v1/models"):
                models = []
                for entry in entries_provider():
                    caps = gateway.capabilities(entry)
                    models.append(
                        {
                            "id": entry.id,
                            "object": "model",
                            "owned_by": "torr-ai",
                            "ready": entry.progress >= 0.999,
                            "capabilities": caps.to_dict(),
                            "input_modalities": caps.input_modalities(),
                            "output_modalities": caps.output_modalities(),
                        }
                    )
                self._json({"object": "list", "data": models})
            elif self.path.startswith("/v1/orchestrator/state") or self.path.startswith(
                "/v1/orchestrator"
            ):
                self._json(self._orchestrator_state())
            elif self.path.startswith("/v1/status"):
                current = gateway.capabilities(self._entry(str(gateway.settings.inference_model or "")))
                self._json(
                    {
                        "mode": gateway.mode_label,
                        "sessions": len(gateway.sessions()),
                        "models": len(entries_provider()),
                        "generation_queue": (
                            gateway.scheduler.snapshot()
                            if getattr(gateway, "scheduler", None)
                            else {}
                        ),
                        "orchestrator": {
                            "enabled": self._orchestrator() is not None,
                            **(
                                {
                                    key: value
                                    for key, value in self._orchestrator_state().items()
                                    if key
                                    in (
                                        "release_id",
                                        "model",
                                        "stats",
                                        "thresholds",
                                        "node",
                                        "storage",
                                        "download_queue",
                                        "generated_at",
                                    )
                                }
                                if self._orchestrator() is not None
                                else {}
                            ),
                        },
                        "capability_mode": getattr(gateway.settings, "capability_mode", "auto"),
                        "capabilities": current.to_dict(),
                        "attestation_trust": getattr(
                            gateway.settings, "attestation_trust_mode", "secret"
                        ),
                        "observer_key_source": getattr(
                            gateway.settings, "observer_key_source", "independent"
                        ),
                        "observer_pubkey": getattr(
                            gateway.settings, "local_observer_pubkey", ""
                        ),
                        "verified_voters": (
                            len(gateway.ledger.verified_voters())
                            if getattr(gateway, "ledger", None)
                            else 0
                        ),
                        "attestation_require_release": bool(
                            getattr(gateway.settings, "attestation_require_release", False)
                        ),
                        "attestation_require_dht_source": bool(
                            getattr(gateway.settings, "attestation_require_dht_source", False)
                        ),
                        "sybil_pow_bits": max(
                            0,
                            min(16, int(getattr(gateway.settings, "sybil_pow_bits", 0) or 0)),
                        ),
                        "require_signed_node_ads": bool(
                            getattr(gateway.settings, "require_signed_node_ads", False)
                        ),
                        "require_self_certified_node_ids": bool(
                            getattr(
                                gateway.settings, "require_self_certified_node_ids", False
                            )
                        ),
                        "directory_slots_enabled": bool(
                            getattr(gateway.settings, "directory_slots_enabled", False)
                        ),
                        "credit_vouchers_enabled": bool(
                            getattr(gateway.settings, "credit_vouchers_enabled", False)
                        ),
                        "credit_checkpoints_enabled": bool(
                            getattr(gateway.settings, "credit_checkpoints_enabled", False)
                        ),
                        "credit_spend_receipts_enabled": bool(
                            getattr(
                                gateway.settings, "credit_spend_receipts_enabled", False
                            )
                        ),
                        "attestation_min_release_service_mb": float(
                            getattr(
                                gateway.settings, "attestation_min_release_service_mb", 0.0
                            )
                            or 0.0
                        ),
                        "attestation_require_service_receipt": bool(
                            getattr(
                                gateway.settings, "attestation_require_service_receipt", False
                            )
                        ),
                        "attestation_release_binding_required": bool(
                            getattr(gateway.settings, "attestation_require_release", False)
                        )
                        or bool(
                            getattr(
                                gateway.settings, "attestation_require_service_receipt", False
                            )
                        )
                        or float(
                            getattr(
                                gateway.settings, "attestation_min_release_service_mb", 0.0
                            )
                            or 0.0
                        )
                        > 0,
                        "attestation_allowed_releases": list(
                            getattr(gateway.settings, "attestation_allowed_releases", []) or []
                        ),
                        "credits": (
                            round(gateway.ledger.balance(gateway.settings), 2)
                            if getattr(gateway, "ledger", None)
                            else None
                        ),
                    }
                )
            else:
                self._json({"error": "not found"}, 404)

        # ---------- POST ----------
        def do_POST(self) -> None:  # noqa: N802
            if self.path.startswith("/v1/chat/completions"):
                self._chat_completions()
            elif self.path.startswith("/v1/images/generations"):
                self._image_generations()
            elif self.path.startswith("/v1/audio/speech"):
                self._audio_speech()
            else:
                self._json({"error": "not found"}, 404)

        def _chat_completions(self) -> None:
            payload = self._read_json()
            release_id = str(payload.get("model", ""))
            entry = self._entry(release_id)
            session = self._session(release_id)
            params = self._params(payload)
            session.params = params
            messages = payload.get("messages", [])
            if not isinstance(messages, list):
                messages = []
            prompt, attachments, history = self._parse_messages(messages)
            stream = bool(payload.get("stream", False))
            if not stream:
                answer, media = self._collect(session, prompt, entry, attachments, "chat", history)
                last_stats = session.messages[-1].stats if session.messages else None
                completion = {
                    "id": "chatcmpl-torrai",
                    "object": "chat.completion",
                    "model": release_id,
                    # INFER-04: честный маркер демо-генерации для API-клиентов.
                    "demo": bool(last_stats and getattr(last_stats, "demo", False)),
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": answer,
                                "media": [item.to_dict() for item in media],
                            },
                            "finish_reason": "stop",
                        }
                    ],
                }
                self._json(completion)
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            sse_queue: queue.Queue[tuple[str, list[ChatAttachment], bool, str]] = queue.Queue()
            done = threading.Event()

            def stream_chunk(chunk) -> None:
                if chunk.text or chunk.media or chunk.error:
                    sse_queue.put(
                        (chunk.text, list(chunk.media or []), bool(chunk.error), chunk.error_code or "")
                    )
                if chunk.done or chunk.stats:
                    done.set()

            try:
                gateway.stream(
                    session,
                    prompt,
                    entry,
                    self._peers(entry),
                    stream_chunk,
                    attachments,
                    "chat",
                    history,
                )
                deadline = time.monotonic() + self._runtime_timeout()
                while time.monotonic() < deadline:
                    try:
                        text, media, has_error, error_code = sse_queue.get(timeout=0.1)
                        self._sse(text, media, has_error, error_code)
                    except queue.Empty:
                        if done.is_set() and sse_queue.empty():
                            break
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _image_generations(self) -> None:
            payload = self._read_json()
            release_id = str(payload.get("model", ""))
            entry = self._entry(release_id)
            session = self._session(release_id)
            session.params = self._params(payload)
            prompt = str(payload.get("prompt") or "")
            _, media = self._collect(session, prompt, entry, [], "image", None, timeout=120)
            self._json(
                {
                    "created": int(time.time()),
                    "data": [
                        {
                            "b64_json": base64.b64encode(item.read_bytes()).decode("ascii"),
                            "name": item.name,
                        }
                        for item in media
                    ],
                }
            )

        def _audio_speech(self) -> None:
            payload = self._read_json()
            release_id = str(payload.get("model", ""))
            entry = self._entry(release_id)
            session = self._session(release_id)
            session.params = self._params(payload)
            prompt = str(payload.get("input") or "")
            _, media = self._collect(session, prompt, entry, [], "audio", None, timeout=120)
            if not media:
                self._json({"error": "модель не вернула аудио"}, 502)
                return
            self._binary(media[0].read_bytes(), media[0].mime or "audio/mpeg")

    return Handler


class ApiServer:
    def __init__(self, settings: Settings, gateway, entries_provider: Callable[[], list]) -> None:
        self.settings = settings
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.handler = make_handler(gateway, entries_provider)

    def start(self) -> None:
        if not self.settings.api_enabled or self.server:
            return
        self.server = ThreadingHTTPServer((self.settings.api_host, self.settings.api_port), self.handler)
        self.thread = threading.Thread(target=self.server.serve_forever, name="torr-ai-api", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
