"""Runtime adapters: demo stream, OpenAI-compatible HTTP, distributed RPC, runtime lifecycle."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from ..core.autoconfig import llama_server_args
from ..core.models import ChatMessage, ChatParams, GenerationStats, RouteHop, Settings
from ..core.multimodal import (
    ChatAttachment,
    MediaKind,
    attachment_to_content_part,
    make_demo_audio,
    make_demo_image,
    prompt_with_attachments,
)
from .node import KVState, MAX_KV_TOKENS, RemoteLayerClient, ensure_layer_kernel, layer_transform_with_kv
from .sampler import SamplingParams, partial_stop_suffix_len, sample_token, truncate_at_stop
from .tokenizer import tokenizer_for_model


@dataclass
class GenerationChunk:
    text: str
    done: bool = False
    stats: GenerationStats | None = None
    media: list[ChatAttachment] | None = None
    error: bool = False  # INFER-06: единый формат ошибок (код + подсказка в тексте)
    error_code: str = ""


def runtime_error_code(exc: BaseException) -> str:
    """INFER-06: стабильный код ошибки рантайма для UI/API."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"runtime_http_{exc.code}"
    text = str(exc).lower()
    if "timed out" in text or "timeout" in text:
        return "runtime_timeout"
    if "refused" in text or "connection reset" in text or "10061" in text or "10054" in text:
        return "runtime_unavailable"
    return "runtime_error"


class BaseAdapter:
    def stream(
        self,
        prompt: str,
        params: ChatParams,
        settings: Settings,
        cancel: threading.Event,
        route: list[RouteHop],
        plan=None,
        attachments: list[ChatAttachment] | None = None,
        task: str = "chat",
        history: list[ChatMessage] | None = None,
    ) -> Iterator[GenerationChunk]:
        raise NotImplementedError

    def close(self) -> None:
        pass


class DemoAdapter(BaseAdapter):
    """Deterministic offline generator so the full chat flow works without weights."""

    def stream(
        self,
        prompt,
        params,
        settings,
        cancel,
        route,
        plan=None,
        attachments=None,
        task="chat",
        history=None,
    ):
        started = time.perf_counter()
        request_text = prompt_with_attachments(prompt, attachments)
        if task == "image":
            yield GenerationChunk(
                text="Демо-режим: сгенерирована тестовая картинка.",
                done=True,
                stats=GenerationStats(tokens=0, route=list(route), demo=True),
                media=[
                    ChatAttachment(
                        MediaKind.IMAGE,
                        "torr-ai-demo.png",
                        "image/png",
                        data=make_demo_image(request_text),
                    )
                ],
            )
            return
        if task == "audio":
            yield GenerationChunk(
                text="Демо-режим: сгенерирован тестовый звуковой файл.",
                done=True,
                stats=GenerationStats(tokens=0, route=list(route), demo=True),
                media=[
                    ChatAttachment(
                        MediaKind.AUDIO,
                        "torr-ai-demo.wav",
                        "audio/wav",
                        data=make_demo_audio(),
                    )
                ],
            )
            return
        if task == "transcribe":
            names = ", ".join(item.name for item in attachments or []) or "аудиофайл"
            yield GenerationChunk(
                text=f"Демо-режим: транскрипция «{names}» недоступна без модели распознавания речи.",
                done=True,
                stats=GenerationStats(tokens=0, route=list(route), demo=True),
                error=True,
                error_code="bad_request",
            )
            return
        prefill_ms = int(min(len(request_text), params.context) * 0.55) + 80
        ttft_ms = prefill_ms + min(len(route) * 12, 500)
        time.sleep(min(ttft_ms, 1200) / 1000.0)
        if cancel.is_set():
            # INFER-05: отмена в prefill всё равно завершается финальным чанком с метриками.
            yield GenerationChunk(
                text="",
                done=True,
                stats=GenerationStats(
                    ttft_ms=int((time.perf_counter() - started) * 1000),
                    prefill_ms=prefill_ms,
                    tokens=0,
                    route=list(route),
                    demo=True,
                ),
            )
            return
        answer = self._answer(request_text)
        words = answer.replace("\n", " \n ").split(" ")
        delay = 1.0 / max(settings.demo_tokens_per_sec, 1.0)
        emitted = 0
        generation_started = time.perf_counter()
        for word in words:
            if cancel.is_set():
                break
            if word:
                emitted += 1
                yield GenerationChunk(text=word + " ")
            time.sleep(delay)
        elapsed = time.perf_counter() - generation_started
        yield GenerationChunk(
            text="",
            done=True,
            stats=GenerationStats(
                ttft_ms=ttft_ms,
                prefill_ms=prefill_ms,
                tokens=emitted,
                tokens_per_sec=emitted / max(elapsed, 0.001),
                route=list(route),
                demo=True,
            ),
        )

    @staticmethod
    def _answer(prompt: str) -> str:
        text = prompt.strip()
        if not text:
            return (
                "[Демо-режим] Это не ответ реальной модели. "
                "Для обычной генерации переключите режим на llama-server или OpenAI-совместимый API в настройках."
            )
        if "?" in text or text.endswith("?"):
            return (
                "[Демо-режим] Это диагностический ответ, а не ответ реальной языковой модели. "
                "Модель/маршрут проверены, но чтобы получить настоящий ответ на «"
                f"{text[:70]}», переключите режим инференса на llama-server "
                "(локальный GGUF через llama.cpp) или OpenAI-совместимый API (Ollama/LM Studio) в настройках."
            )
        return (
            "[Демо-режим] Это диагностический ответ, а не ответ реальной языковой модели. "
            f"Запрос «{text[:70]}» прошёл через проверку маршрута/слоёв, но текст сгенерирован заглушкой. "
            "Для нормальной генерации откройте Настройки и выберите режим llama-server "
            "(нужен llama-server и путь к GGUF) или OpenAI-совместимый API (например Ollama)."
        )


class OpenAICompatAdapter(BaseAdapter):
    """Streaming SSE client for llama.cpp / Ollama / OpenAI-compatible multimodal APIs."""

    def __init__(self, base_url: str, model: str, api_key: str = "", retries: int = 1) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.retries = max(0, int(retries))

    # ---------- request helpers ----------
    def _headers(self, content_type: str = "application/json") -> dict[str, str]:
        return {
            "Content-Type": content_type,
            "Authorization": f"Bearer {self.api_key or 'local'}",
        }

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def _timeout(self, settings: Settings) -> float:
        timeout_ms = int(getattr(settings, "runtime_request_timeout_ms", 0) or 0)
        if timeout_ms > 0:
            return max(30.0, timeout_ms / 1000.0)
        # Совместимость со старыми settings.json, где поля ещё нет.
        return settings.remote_layer_timeout_ms / 1000.0 + 30

    def _is_own_api(self, settings: Settings) -> bool:
        """Не дать adapter'у вызвать собственный API TorrAi и зациклиться."""
        try:
            parsed = urllib.parse.urlparse(self.base_url)
        except ValueError:
            return False
        host = (parsed.hostname or "").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            return False
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return (
            bool(getattr(settings, "api_enabled", True))
            and port == int(getattr(settings, "api_port", 8080))
        )

    def _open(self, request, settings: Settings):
        """INFER-03: открыть запрос с повторами только до получения ответа.

        Повторяем connection refused/reset, timeout и 502/503/504 — типичные
        состояния перезапускающегося локального рантайма. После начала
        стрима повторов нет: уже отданные токены не дублируются.
        """
        attempts = self.retries + 1
        for attempt in range(attempts):
            try:
                return urllib.request.urlopen(request, timeout=self._timeout(settings))
            except urllib.error.HTTPError as exc:
                if exc.code not in (502, 503, 504) or attempt == attempts - 1:
                    raise
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt == attempts - 1:
                    raise
            time.sleep(0.25 * (attempt + 1))
        raise RuntimeError("не удалось открыть запрос к рантайму")  # pragma: no cover

    def list_models(self, settings: Settings) -> list[str]:
        """INFER-03: GET /models — список id моделей внешнего рантайма."""
        request = urllib.request.Request(
            self._url("models"), headers=self._headers(), method="GET"
        )
        try:
            with self._open(request, settings) as response:
                raw = response.read()
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise RuntimeError(
                f"не удалось получить список моделей с {self.base_url}: {exc}"
            ) from exc
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"некорректный JSON списка моделей: {exc}") from exc
        models = data.get("data") or []
        return [
            str(item["id"])
            for item in models
            if isinstance(item, dict) and item.get("id")
        ]

    def _request_bytes(self, path: str, data: bytes, settings: Settings, content_type: str = "application/json") -> bytes:
        request = urllib.request.Request(
            self._url(path), data=data, headers=self._headers(content_type), method="POST"
        )
        with self._open(request, settings) as response:
            return response.read()

    def _request_json(self, path: str, payload: dict, settings: Settings) -> dict:
        raw = self._request_bytes(path, json.dumps(payload).encode("utf-8"), settings)
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"некорректный JSON от рантайма: {exc}") from exc

    @staticmethod
    def _content(text: str, attachments: list[ChatAttachment] | None) -> object:
        if not attachments:
            return text
        parts: list[dict] = [{"type": "text", "text": text or " "}]
        parts.extend(attachment_to_content_part(item) for item in attachments)
        return parts

    def _messages(
        self,
        prompt: str,
        params: ChatParams,
        attachments: list[ChatAttachment] | None,
        history: list[ChatMessage] | None,
    ) -> list[dict]:
        messages: list[dict] = [{"role": "system", "content": params.system_prompt}]
        for message in (history or [])[-24:]:
            role = message.role if message.role in ("user", "assistant", "system") else "user"
            messages.append(
                {"role": role, "content": self._content(message.content, message.attachments if role == "user" else None)}
            )
        messages.append({"role": "user", "content": self._content(prompt, attachments)})
        return messages

    # ---------- generation tasks ----------
    def _generate_image(
        self, prompt: str, params: ChatParams, settings: Settings, route: list[RouteHop], cancel
    ) -> Iterator[GenerationChunk]:
        model = settings.generation_model or self.model
        payload = {
            "model": model,
            "prompt": prompt,
            "n": 1,
            "size": "1024x1024",
            "response_format": "b64_json",
        }
        data = self._request_json("images/generations", payload, settings)
        if cancel.is_set():
            yield GenerationChunk(
                text="", done=True, stats=GenerationStats(tokens=0, route=list(route))
            )
            return
        item = (data.get("data") or [{}])[0]
        raw = b""
        name = "generated.png"
        mime = "image/png"
        if item.get("b64_json"):
            try:
                raw = base64.b64decode(item["b64_json"])
            except (ValueError, TypeError):
                raw = b""
        elif item.get("url"):
            url = str(item["url"])
            with self._open(urllib.request.Request(url), settings) as response:
                raw = response.read()
                mime = response.headers.get("Content-Type", mime).split(";")[0]
            name = url.split("?")[0].rsplit("/", 1)[-1] or name
        if not raw:
            yield GenerationChunk(text="\n[рантайм не вернул изображение]", done=True)
            return
        if "." not in name or len(name) > 60:
            name = "generated.png"
        yield GenerationChunk(
            text="Изображение сгенерировано.",
            done=True,
            stats=GenerationStats(tokens=0, route=list(route)),
            media=[ChatAttachment(MediaKind.IMAGE, name, mime, data=raw)],
        )

    def _generate_audio(
        self, prompt: str, settings: Settings, route: list[RouteHop], cancel
    ) -> Iterator[GenerationChunk]:
        payload = {
            "model": settings.generation_model or self.model,
            "input": prompt or " ",
            "voice": "alloy",
            "response_format": "mp3",
        }
        raw = self._request_bytes("audio/speech", json.dumps(payload).encode("utf-8"), settings)
        if cancel.is_set() or not raw:
            return
        yield GenerationChunk(
            text="Аудио сгенерировано.",
            done=True,
            stats=GenerationStats(tokens=0, route=list(route)),
            media=[ChatAttachment(MediaKind.AUDIO, "generated.mp3", "audio/mpeg", data=raw)],
        )

    def _transcribe(
        self, attachments: list[ChatAttachment] | None, settings: Settings, route: list[RouteHop], cancel
    ) -> Iterator[GenerationChunk]:
        audio = next((item for item in (attachments or []) if item.kind == MediaKind.AUDIO), None)
        if audio is None:
            yield GenerationChunk(text="\n[прикрепите аудиофайл для транскрипции]", done=True)
            return
        payload_bytes = audio.read_bytes()
        boundary = "----torr-ai-" + uuid.uuid4().hex
        fmt = audio.suffix.lstrip(".") or "wav"
        body = b"".join(
            (
                f"--{boundary}\r\n".encode(),
                b'Content-Disposition: form-data; name="model"\r\n\r\n',
                (settings.generation_model or self.model).encode("utf-8"),
                b"\r\n",
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="file"; filename="audio.{fmt}"\r\n'.encode("utf-8"),
                f"Content-Type: {audio.mime or 'application/octet-stream'}\r\n\r\n".encode(),
                payload_bytes,
                b"\r\n",
                f"--{boundary}--\r\n".encode(),
            )
        )
        data = json.loads(
            self._request_bytes(
                "audio/transcriptions", body, settings, f"multipart/form-data; boundary={boundary}"
            ).decode("utf-8", "replace")
        )
        if cancel.is_set():
            return
        yield GenerationChunk(
            text=str(data.get("text") or ""),
            done=True,
            stats=GenerationStats(tokens=0, route=list(route)),
        )

    # ---------- main stream ----------
    def stream(
        self,
        prompt,
        params,
        settings,
        cancel,
        route,
        plan=None,
        attachments=None,
        task="chat",
        history=None,
    ):
        started = time.perf_counter()
        try:
            if self._is_own_api(settings):
                yield GenerationChunk(
                    text=(
                        "[ошибка рантайма: Base URL указывает на собственный API TorrAi "
                        f"({settings.api_host}:{settings.api_port}), запрос зациклился. "
                        "Укажите внешний llama-server/Ollama/OpenAI endpoint или "
                        "переключите режим на demo/distributed.]"
                    ),
                    done=True,
                )
                return
            if task == "image":
                yield from self._generate_image(prompt, params, settings, route, cancel)
                return
            if task == "audio":
                yield from self._generate_audio(prompt, settings, route, cancel)
                return
            if task == "transcribe":
                yield from self._transcribe(attachments, settings, route, cancel)
                return
            body = json.dumps(
                {
                    "model": self.model,
                    "messages": self._messages(prompt, params, attachments, history),
                    "temperature": params.temperature,
                    "top_p": params.top_p,
                    "max_tokens": params.max_tokens,
                    "stream": True,
                }
            ).encode("utf-8")
            request = urllib.request.Request(
                self._url("chat/completions"),
                data=body,
                headers=self._headers(),
            )
            tokens = 0
            first_token_ms = 0
            with self._open(request, settings) as response:
                for raw in response:
                    if cancel.is_set():
                        break
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        chunk = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    delta = chunk.get("choices", [{}])[0].get("delta", {}).get("content", "")
                    if isinstance(delta, list):
                        delta = "".join(
                            str(part.get("text", "")) for part in delta if isinstance(part, dict)
                        )
                    if delta:
                        if not tokens:
                            first_token_ms = int((time.perf_counter() - started) * 1000)
                        tokens += 1
                        yield GenerationChunk(text=str(delta))
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError) as exc:
            hint = ""
            lowered = str(exc).lower()
            if "timed out" in lowered:
                hint = (
                    f" (ожидание {self._timeout(settings):.0f} с до {self._url('chat/completions')}; "
                    "проверьте, что сервер запущен, модель загружена, Base URL/имя модели верны, "
                    "или увеличьте «Таймаут рантайма» в дополнительных настройках)"
                )
            elif "refused" in lowered or "connection reset" in lowered or "10061" in lowered or "10054" in lowered:
                log_hint = "logs/llama-server.log" if settings.inference_mode == "llama-server" else "лог рантайма"
                hint = (
                    " (рантайм недоступен: сервер остановлен, упал или порт занят другим процессом; "
                    f"в режиме llama-server смотрите {log_hint} — следующая генерация попытается "
                    "перезапустить его через ensure())"
                )
            yield GenerationChunk(
                text=f"\n[ошибка рантайма: {exc}{hint}]",
                done=True,
                error=True,
                error_code=runtime_error_code(exc),
            )
            return
        elapsed = time.perf_counter() - started
        yield GenerationChunk(
            text="",
            done=True,
            stats=GenerationStats(
                ttft_ms=first_token_ms,
                prefill_ms=max(first_token_ms - 40, 0),
                tokens=tokens,
                tokens_per_sec=tokens / max(elapsed, 0.001),
                route=list(route),
            ),
        )


class DistributedAdapter(BaseAdapter):
    """Deterministic distributed forward: local layers locally, remote layers via signed RPC.

    This is a protocol-level stand-in: each layer applies a deterministic transform
    to a small activation vector. Replacing ``layer_transform`` with real tensor code
    keeps the HMAC/RPC/routing layer unchanged.
    """

    ACTIVATION_DIM = 8

    def __init__(self, remote: RemoteLayerClient, discovery=None, orchestrator=None, model_path_resolver=None) -> None:
        self.remote = remote
        self.discovery = discovery
        self.orchestrator = orchestrator
        # DIST-04: release_id -> (gguf_path, manifest_layers) для реального forward.
        self.model_path_resolver = model_path_resolver

    def stream(
        self,
        prompt,
        params,
        settings,
        cancel,
        route,
        plan=None,
        attachments=None,
        task="chat",
        history=None,
    ):
        if task in ("image", "audio", "transcribe"):
            # Распределённый прототип пока не умеет генерировать медиа через RPC:
            # используем детерминированный демо-генератор, чтобы UI работал без весов.
            yield from DemoAdapter().stream(
                prompt, params, settings, cancel, route, plan, attachments, task, history
            )
            return
        prompt = prompt_with_attachments(prompt, attachments)
        started = time.perf_counter()
        if plan is None or not hasattr(plan, "local_layers"):
            yield GenerationChunk(text="[распределённый режим требует план слоёв]", done=True)
            return
        layers = sorted(set(plan.local_layers) | set(plan.remote_layers)) or [0]
        setup = self._real_setup(plan)
        if setup is not None:
            yield from self._stream_real(setup, prompt, params, settings, cancel, route, plan, layers)
            return
        session_id = f"{plan.entry_id}:{uuid.uuid4().hex}"
        remote_nodes = self._node_map(route, plan.remote_layers, plan)
        window = max(1, min(params.context, MAX_KV_TOKENS))
        # R14: KV живёт только внутри одной генерации и не утекает в другие сессии.
        kv_cache: dict[int, KVState] = {index: [] for index in layers}
        prefill_ms = int(min(len(prompt), 256) * 0.5) + 20 + int(plan.estimated_rtt_ms)

        def apply_layers(state: list[float]) -> tuple[list[float], int]:
            calls = 0
            for index in layers:
                if cancel.is_set():
                    break
                if index in plan.remote_layers:
                    # Маршрут может быть перестроен watcher'ом на лету:
                    # читаем актуальный узел, а не снимок начала генерации.
                    address = (
                        plan.remote_node(index)
                        or remote_nodes.get(index)
                        or self._discovered_node(index, plan.entry_id)
                    )
                    if not address:
                        raise RuntimeError(f"нет узла для слоя {index}")
                    try:
                        state, kv_cache[index] = self._forward_remote(
                            address, plan.entry_id, index, state, kv_cache[index], window, session_id, cancel
                        )
                    except Exception as exc:
                        if self.orchestrator is not None:
                            self.orchestrator.mark_failure(address, str(exc))
                        raise
                    if self.orchestrator is not None:
                        self.orchestrator.mark_success(address)
                    calls += 1
                    continue
                state, kv_cache[index] = layer_transform_with_kv(
                    plan.entry_id, index, state, kv_cache[index], window
                )
            return state, calls

        activation = self._seed_activation(prompt, params.system_prompt, 0)
        prefill_tokens = prompt.split()[: min(8, window)]
        try:
            for token_number, token in enumerate(prefill_tokens):
                activation, _ = apply_layers(self._seed_activation(token, params.system_prompt, token_number))
        except Exception as exc:
            yield GenerationChunk(text=f"\n[ошибка RPC слоя: {exc}]", done=True, error=True, error_code="layer_rpc_error")
            return

        def _cancelled_chunk() -> GenerationChunk:
            # INFER-05: отмена до первого токена — финальный чанк с метриками, не голый return.
            return GenerationChunk(
                text="",
                done=True,
                stats=GenerationStats(
                    ttft_ms=prefill_ms,
                    prefill_ms=prefill_ms,
                    tokens=0,
                    route=list(route),
                    demo=True,
                ),
            )

        if cancel.is_set():
            yield _cancelled_chunk()
            return
        time.sleep(min(prefill_ms, settings.remote_layer_timeout_ms + 500) / 1000.0)
        if cancel.is_set():
            yield _cancelled_chunk()
            return

        digest = hashlib.sha256(json.dumps(activation).encode("utf-8")).hexdigest()[:12]
        answer = (
            f"KV-окно {window}. Распределённый forward (прототип протокола, без реальных весов LLM): "
            f"{len(plan.local_layers)} слоёв локально, {len(plan.remote_layers)} через RPC. "
            f"Контрольная сумма активации {digest}. " + DemoAdapter._answer(prompt)
        )
        words = answer.replace("\n", " \n ").split(" ")
        delay = 1.0 / max(settings.demo_tokens_per_sec, 1.0)
        limit = max(1, min(len(words), params.max_tokens))
        emitted = 0
        first_token_ms = 0
        generation_started = time.perf_counter()
        state = activation
        for word in words[:limit]:
            if cancel.is_set():
                break
            try:
                state, _ = apply_layers(self._seed_activation(word or ".", params.system_prompt, emitted + len(prefill_tokens)))
            except Exception as exc:
                yield GenerationChunk(text=f"\n[ошибка RPC слоя: {exc}]", done=True, error=True, error_code="layer_rpc_error")
                return
            if word:
                if not emitted:
                    first_token_ms = int((time.perf_counter() - generation_started) * 1000) + prefill_ms
                emitted += 1
                yield GenerationChunk(text=word + " ")
            time.sleep(delay)
        elapsed = time.perf_counter() - generation_started
        yield GenerationChunk(
            text="",
            done=True,
            stats=GenerationStats(
                ttft_ms=first_token_ms or prefill_ms,
                prefill_ms=prefill_ms,
                tokens=emitted,
                tokens_per_sec=emitted / max(elapsed, 0.001),
                route=list(route),
                # INFER-04: текст ответа берётся из DemoAdapter._answer — помечаем честно.
                demo=True,
            ),
        )

    def _forward_remote(self, address, entry_id, index, state, kv, window, session=None, cancel=None):
        """DIST-05/06: RPC с сессионным KV и отменой; fallback для старых клиентов."""
        try:
            return self.remote.forward_state(
                address, entry_id, index, state, kv, window, session=session, cancel=cancel
            )
        except TypeError:
            pass
        try:
            return self.remote.forward_state(
                address, entry_id, index, state, kv, window, session=session
            )
        except TypeError:
            return self.remote.forward_state(address, entry_id, index, state, kv, window)

    def _real_setup(self, plan):
        """DIST-04: (kernel, tokenizer) для реального forward или None → stub."""
        if self.model_path_resolver is None or plan is None:
            return None
        try:
            resolved = self.model_path_resolver(plan.entry_id)
        except Exception:
            return None
        if not resolved:
            return None
        if isinstance(resolved, tuple):
            path, layers_info = resolved
        else:
            path, layers_info = resolved, None
        if not path or not Path(path).is_file():
            return None
        tokenizer = tokenizer_for_model(path)
        if tokenizer is None:
            return None
        kernel = ensure_layer_kernel(plan.entry_id, str(path), layers_info)
        if kernel is None:
            return None
        try:
            info = kernel.file.embedding_info(expected_vocab=len(tokenizer))
        except ValueError:
            return None
        if info["embedding"] is None:
            return None
        return kernel, tokenizer

    def _stream_real(self, setup, prompt, params, settings, cancel, route, plan, layers):
        """DIST-04: токены → эмбеддинги → слои (локально/RPC) → LM-head → сэмплер → текст."""
        kernel, tokenizer = setup
        started = time.perf_counter()
        sampling = SamplingParams.from_chat_params(params)
        rng = sampling.make_rng()
        window = max(1, min(params.context, MAX_KV_TOKENS))
        kv_cache: dict[int, KVState] = {index: [] for index in layers}
        session_id = f"{plan.entry_id}:{uuid.uuid4().hex}"
        remote_nodes = self._node_map(route, plan.remote_layers, plan)

        embed_index = next(
            (
                i
                for i, layer in enumerate(kernel.layers)
                if "embed" in str(getattr(layer, "name", "")).lower()
            ),
            None,
        )
        output_index = next(
            (
                i
                for i, layer in enumerate(kernel.layers)
                if "output" in str(getattr(layer, "name", "")).lower()
                or "lm_head" in str(getattr(layer, "name", "")).lower()
            ),
            None,
        )

        def apply_layers(state):
            for index in layers:
                if cancel.is_set():
                    break
                if index in (embed_index, output_index):
                    # DIST-04: embedding — lookup координатора до слоёв,
                    # LM-head — после слоёв; в цепочке не применяем второй раз.
                    continue
                if index in plan.remote_layers:
                    address = (
                        plan.remote_node(index)
                        or remote_nodes.get(index)
                        or self._discovered_node(index, plan.entry_id)
                    )
                    if not address:
                        raise RuntimeError(f"нет узла для слоя {index}")
                    try:
                        state, kv_cache[index] = self._forward_remote(
                            address, plan.entry_id, index, state, kv_cache[index], window, session_id, cancel
                        )
                    except Exception:
                        if self.orchestrator is not None:
                            self.orchestrator.mark_failure(address, "forward failed")
                        raise
                    if self.orchestrator is not None:
                        self.orchestrator.mark_success(address)
                else:
                    state, kv_cache[index] = layer_transform_with_kv(
                        plan.entry_id, index, state, kv_cache[index], window
                    )
            return state

        def final_chunk(tokens: int, first_ms: int, gen_started: float):
            elapsed = time.perf_counter() - gen_started
            return GenerationChunk(
                text="",
                done=True,
                stats=GenerationStats(
                    ttft_ms=first_ms,
                    prefill_ms=first_ms,
                    tokens=tokens,
                    tokens_per_sec=tokens / max(elapsed, 0.001),
                    route=list(route),
                    demo=False,
                ),
            )

        text_in = (f"{params.system_prompt}\n" if params.system_prompt else "") + prompt
        try:
            token_ids = tokenizer.encode(text_in)
        except (ValueError, KeyError) as exc:
            # TEST-04: токен вне словаря GGUF — чистый терминальный чанк,
            # а не необработанное исключение через весь стрим.
            yield GenerationChunk(
                text=f"\n[ошибка токенизатора: {exc}]",
                done=True,
                error=True,
                error_code="tokenizer_error",
            )
            return
        if not token_ids:
            token_ids = [int(tokenizer.bos_id or 0)]
        hidden = None
        prefill_started = time.perf_counter()
        try:
            for token_id in token_ids:
                hidden = apply_layers(kernel.embedding_vector(int(token_id)))
                if cancel.is_set():
                    break
        except Exception as exc:
            yield GenerationChunk(
                text=f"\n[ошибка RPC слоя: {exc}]", done=True, error=True, error_code="layer_rpc_error"
            )
            return
        prefill_ms = int((time.perf_counter() - prefill_started) * 1000)
        if cancel.is_set():
            yield final_chunk(0, prefill_ms, prefill_started)
            return

        generated: list[int] = []
        seen = list(token_ids)
        out_text = ""
        emitted_text = ""
        first_token_ms = 0
        generation_started = time.perf_counter()
        stopped = False
        while not cancel.is_set() and len(generated) < max(1, int(params.max_tokens)):
            if hidden is None:
                break
            try:
                logits = kernel.logits(hidden)
            except Exception as exc:
                yield GenerationChunk(
                    text=f"\n[ошибка LM-head: {exc}]", done=True, error=True, error_code="inference_error"
                )
                return
            next_id = sample_token(logits, sampling, rng, seen_ids=seen)
            if tokenizer.eos_id is not None and next_id == int(tokenizer.eos_id):
                break
            generated.append(next_id)
            seen.append(next_id)
            out_text += tokenizer.decode([next_id], skip_special=True)
            visible = truncate_at_stop(out_text, sampling.stop)
            stopped = len(visible) != len(out_text)
            hold = 0 if stopped else partial_stop_suffix_len(visible, sampling.stop)
            safe = visible[: len(visible) - hold] if hold else visible
            if safe.startswith(emitted_text) and len(safe) > len(emitted_text):
                if not first_token_ms:
                    first_token_ms = int((time.perf_counter() - generation_started) * 1000) + prefill_ms
                yield GenerationChunk(text=safe[len(emitted_text) :])
                emitted_text = safe
            if stopped:
                break
            try:
                hidden = apply_layers(kernel.embedding_vector(next_id))
            except Exception as exc:
                yield GenerationChunk(
                    text=f"\n[ошибка RPC слоя: {exc}]", done=True, error=True, error_code="layer_rpc_error"
                )
                return
        if not stopped and not cancel.is_set():
            visible = truncate_at_stop(out_text, sampling.stop)
            if visible.startswith(emitted_text) and len(visible) > len(emitted_text):
                if not first_token_ms:
                    first_token_ms = int((time.perf_counter() - generation_started) * 1000) + prefill_ms
                yield GenerationChunk(text=visible[len(emitted_text) :])
        yield final_chunk(len(generated), first_token_ms or prefill_ms, generation_started)

    def _seed_activation(self, prompt: str, system_prompt: str, salt: int = 0) -> list[float]:
        digest = hashlib.sha256(f"{system_prompt}\n{prompt}\n{salt}".encode("utf-8")).digest()
        return [round((byte / 255.0) * 2 - 1, 6) for byte in digest[: self.ACTIVATION_DIM]]

    def _discovered_node(self, index: int, release_id: str) -> str:
        if not self.discovery or not hasattr(self.discovery, "nodes"):
            return ""
        for node in self.discovery.nodes(release_id):
            if index in node.layers:
                return node.address
        return ""

    @staticmethod
    def _node_map(route: list[RouteHop], remote_layers: list[int], plan=None) -> dict[int, str]:
        mapping: dict[int, str] = {}
        if plan is not None:
            mapping.update(dict(getattr(plan, "remote_nodes", {}) or {}))
        for hop in route:
            if not hop.remote:
                continue
            numbers = [int(value) for value in re.findall(r"\d+", hop.layers)]
            if len(numbers) >= 2:
                for index in range(numbers[0], numbers[1] + 1):
                    mapping[index] = hop.node
            elif numbers:
                mapping[numbers[0]] = hop.node
        for index in remote_layers:
            if index not in mapping:
                # route labels may be truncated by UI; fall back to any advertised node
                mapping.setdefault(index, "")
        return mapping


class RuntimeManager:
    """Starts/stops llama-server if configured; otherwise adapters talk to an existing endpoint."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.process: subprocess.Popen | None = None
        self.last_error = ""
        self.restarts = 0
        self._model_path = ""

    @property
    def active(self) -> bool:
        return self.process is not None and self.process.poll() is None

    @property
    def _port(self) -> int:
        return int(getattr(self.settings, "llama_port", 8081) or 8081)

    @property
    def _health_timeout(self) -> float:
        return max(0.5, float(getattr(self.settings, "llama_health_timeout_s", 30.0) or 30.0))

    def _log_path(self) -> Path:
        return Path(self.settings.data_dir).expanduser() / "logs" / "llama-server.log"

    def _health_url(self) -> str:
        host = str(self.settings.api_host or "127.0.0.1")
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        return f"http://{host}:{self._port}/health"

    def _health_once(self, timeout: float = 0.5) -> bool:
        try:
            with urllib.request.urlopen(self._health_url(), timeout=timeout) as response:
                return int(getattr(response, "status", 200) or 200) == 200
        except urllib.error.HTTPError:
            return False  # 503 = модель ещё загружается
        except (urllib.error.URLError, OSError):
            return False

    def _wait_healthy(self) -> bool:
        """INFER-01: поллинг /health до таймаута или смерти процесса."""
        deadline = time.monotonic() + self._health_timeout
        while time.monotonic() < deadline:
            if not self.active:
                return False
            if self._health_once(timeout=0.5):
                return True
            time.sleep(0.25)
        return self.active and self._health_once(timeout=1.0)

    def _log_tail(self, limit: int = 300) -> str:
        try:
            data = self._log_path().read_bytes()[-4096:]
            lines = [line.strip() for line in data.decode("utf-8", "replace").splitlines() if line.strip()]
            return lines[-1][:limit] if lines else ""
        except OSError:
            return ""

    def ensure(self, model_path: str = "") -> bool:
        if self.settings.inference_mode != "llama-server":
            return True
        requested = str(model_path or "").strip()
        if self.active and (not requested or requested == self._model_path):
            if self._health_once(timeout=min(2.0, self._health_timeout)):
                self.last_error = ""
                return True
            if self.active:
                self.last_error = "R4: llama-server не отвечает на /health — перезапуск"
                self.restarts += 1
                self.stop()
        if self.active and requested and requested != self._model_path:
            self.stop()
        if not self.settings.llama_server_path:
            self.last_error = "R4: не указан путь к llama-server"
            return False
        model = requested or self._model_path
        if not model:
            self.last_error = "R4: не выбран GGUF-файл модели для llama-server"
            return False
        model_file = Path(model)
        if not model_file.exists():
            self.last_error = f"R4: файл модели не найден: {model}"
            return False
        attempts = 2 if bool(getattr(self.settings, "llama_auto_restart", False)) else 1
        for attempt in range(attempts):
            if attempt:
                self.restarts += 1
            if self._start_once(model_file):
                return True
            self.stop()
        return False

    def restart(self, model_path: str = "") -> bool:
        """INFER-02: явный перезапуск рантайма (crash/timeout после генерации)."""
        self.stop()
        return self.ensure(model_path)

    def _start_once(self, model_file: Path) -> bool:
        port = self._port
        log_handle = None
        try:
            args = [
                self.settings.llama_server_path,
                "-m",
                str(model_file),
                "--host",
                self.settings.api_host,
                "--port",
                str(port),
            ]
            gpu_override = (
                int(getattr(self.settings, "gpu_layers", -1)) >= 0
                or int(getattr(self.settings, "gpu_device", -1)) >= 0
                or bool(str(getattr(self.settings, "tensor_split", "") or "").strip())
                or float(getattr(self.settings, "vram_budget_gb", 0.0) or 0.0) > 0
            )
            if gpu_override:
                args += llama_server_args(
                    self.settings, base=self.settings.llama_server_args
                ).split()
            else:
                args += self.settings.llama_server_args.split()
            log_path = self._log_path()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_handle = open(log_path, "ab")
            self.process = subprocess.Popen(
                args, stdout=log_handle, stderr=subprocess.STDOUT
            )
            self._model_path = str(model_file)
            if not self._wait_healthy():
                if not self.active:
                    tail = self._log_tail()
                    hint = f": {tail}" if tail else " (подробности в logs/llama-server.log)"
                    self.last_error = f"R4: llama-server завершился сразу после запуска{hint}"
                else:
                    self.last_error = (
                        f"R4: llama-server не прошёл health-check за "
                        f"{self._health_timeout:.0f}с на порту {port} (лог: {log_path})"
                    )
                    self.stop()
                return False
            self.last_error = ""
            return True
        except OSError as exc:
            self.last_error = str(exc)
            return False
        finally:
            if log_handle is not None:
                try:
                    log_handle.close()
                except OSError:
                    pass

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.process = None
