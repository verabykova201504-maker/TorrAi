"""Chat orchestration: sessions, streaming, cancellation, stats (R13-R19)."""
from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from ..app.state import StateStore
from ..core.autoconfig import context_for
from ..core.models import (
    ChatMessage,
    ChatParams,
    ChatSession,
    GenerationStats,
    Settings,
    TorrentEntry,
)
from ..core.multimodal import (
    ChatAttachment,
    ModelCapabilities,
    detect_capabilities,
    fetch_openai_capabilities,
)
from ..core.rules import can_run
from .adapters import BaseAdapter, DistributedAdapter, GenerationChunk, OpenAICompatAdapter, RuntimeManager
from .node import RemoteLayerClient, ensure_layer_kernel
from .planner import build_plan
from .tokenizer import tokenizer_for_model
from .scheduler import GenerationScheduler


class GenerationHandle:
    def __init__(self) -> None:
        self.cancel_event = threading.Event()
        self.stats: GenerationStats | None = None
        self.text = ""
        self.media: list[ChatAttachment] = []
        self.terminal = False

    def cancel(self) -> None:
        self.cancel_event.set()


class ChatGateway:
    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        runtime: RuntimeManager,
        ledger=None,
        remote_layers: RemoteLayerClient | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.runtime = runtime
        self.ledger = ledger
        self.adapter: BaseAdapter | None = None
        self._active: dict[str, GenerationHandle] = {}
        self._lock = threading.Lock()
        self.last_activity = time.time()
        self.discovery = None
        self.orchestrator = None
        # ApplicationService подключает расширенный снимок (узлы, очереди,
        # квоты); без него API отдаёт базовый snapshot оркестратора.
        self.orchestrator_state_provider = None
        self.remote_layers = remote_layers or RemoteLayerClient(self.settings, ledger)
        self._caps_cache: dict[str, tuple[float, ModelCapabilities]] = {}
        self._caps_lock = threading.Lock()
        self._entry_models: dict[str, tuple[str, list]] = {}
        self._real_probe_cache: dict[tuple[str, str, int, int], tuple[bool, str]] = {}
        self.scheduler = GenerationScheduler(
            max_concurrent=int(getattr(settings, "max_concurrent_generations", 2) or 0),
            max_per_session=int(getattr(settings, "max_concurrent_per_session", 1) or 0),
            enabled=bool(getattr(settings, "generation_queue_enabled", True)),
        )
        self._configure_adapter()

    def _media_dir(self) -> Path:
        folder = str(getattr(self.settings, "chat_media_dir", "chat_media") or "chat_media")
        base = Path(folder)
        return base if base.is_absolute() else Path(self.settings.data_dir) / base

    def capabilities(self, entry: TorrentEntry | None = None) -> ModelCapabilities:
        """Определить модальности текущей модели (кэш 5 минут, чтобы не дёргать API каждый тик)."""
        override = str(getattr(self.settings, "capability_mode", "auto") or "auto")
        name = str(getattr(self.settings, "inference_model", "") or "")
        description = str(entry.manifest.description or "") if entry else ""
        remote = self.settings.inference_mode in ("openai", "llama-server")
        key = "|".join(
            (
                self.settings.inference_mode,
                name,
                override,
                "" if remote else description[:120],
                self.settings.inference_base_url if remote else "",
            )
        )
        now = time.monotonic()
        with self._caps_lock:
            cached = self._caps_cache.get(key)
            if cached and now - cached[0] < 300:
                return cached[1]
        if override and override.lower() != "auto":
            caps = detect_capabilities(name, None, override, description)
        elif remote:
            caps = fetch_openai_capabilities(self.settings.inference_base_url, name)
            if caps is None:
                caps = detect_capabilities(name, None, "auto", description)
        else:
            caps = detect_capabilities(name, None, "auto", description)
        with self._caps_lock:
            self._caps_cache[key] = (now, caps)
        return caps

    def set_discovery(self, discovery) -> None:
        self.discovery = discovery
        if self.settings.inference_mode == "distributed":
            self._configure_adapter()

    def set_orchestrator(self, orchestrator) -> None:
        """Подключить логический оркестратор для маршрутов и перестроения."""
        self.orchestrator = orchestrator
        if self.settings.inference_mode == "distributed":
            self._configure_adapter()

    def real_forward_probe(self, entry: TorrentEntry | None) -> tuple[bool, str]:
        """DIST-08: доступен ли реальный forward для релиза + причина fallback.

        Результат кэшируется по (release_id, путь, mtime, размер): UI честно
        показывает доступность реального forward до отправки, а не только по
        факту ответа.
        """
        mode = str(self.settings.inference_mode or "")
        if mode != "distributed":
            return False, mode
        if entry is None:
            return False, "модель не выбрана"
        path = self._model_path_for(entry)
        if not path or not Path(path).is_file():
            return False, "GGUF-файл не найден локально"
        try:
            stat = Path(path).stat()
            cache_key = (entry.id, path, stat.st_mtime_ns, stat.st_size)
        except OSError:
            return False, "GGUF-файл не найден локально"
        cached = self._real_probe_cache.get(cache_key)
        if cached is not None:
            return cached
        tokenizer = tokenizer_for_model(path)
        if tokenizer is None:
            result = (False, "в GGUF нет токенизатора")
        else:
            kernel = ensure_layer_kernel(entry.id, path, list(entry.manifest.layers or []))
            if kernel is None:
                result = (False, "ядро не поддерживает слои GGUF")
            else:
                try:
                    kernel.file.embedding_info(expected_vocab=len(tokenizer))
                    result = (True, "")
                except ValueError as exc:
                    result = (False, str(exc))
        self._real_probe_cache[cache_key] = result
        return result

    def _resolve_model(self, release_id: str):
        """DIST-04: (путь GGUF, слои манифеста) для реального forward по release_id."""
        return self._entry_models.get(release_id)

    def _configure_adapter(self) -> None:
        if self.settings.inference_mode == "distributed":
            self.adapter = DistributedAdapter(
                self.remote_layers,
                self.discovery,
                self.orchestrator,
                model_path_resolver=self._resolve_model,
            )
        elif self.settings.inference_mode == "openai":
            self.adapter = OpenAICompatAdapter(self.settings.inference_base_url, self.settings.inference_model)
        elif self.settings.inference_mode == "llama-server":
            self.adapter = OpenAICompatAdapter(
                f"http://{self.settings.api_host}:{self.settings.llama_port if hasattr(self.settings, 'llama_port') else 8081}/v1",
                self.settings.inference_model,
            )
        else:
            raise ValueError(f"неизвестный режим инференса: {self.settings.inference_mode}")

    def set_mode(self, mode: str) -> None:
        if mode not in ("distributed", "openai", "llama-server"):
            raise ValueError(f"неизвестный режим инференса: {mode}")
        self.settings.inference_mode = mode
        self._configure_adapter()

    @staticmethod
    def _model_path_for(entry: TorrentEntry | None) -> str:
        """Путь к основному GGUF-файлу релиза для локального рантайма."""
        if entry is None or not entry.path:
            return ""
        root = Path(entry.path)
        candidates: list[Path] = []
        for info in getattr(entry.manifest, "files", []) or []:
            name = str(getattr(info, "path", "") or "")
            if not name:
                continue
            candidate = root / name
            if candidate.suffix.lower() == ".gguf":
                candidates.append(candidate)
            elif not candidates:
                candidates.append(candidate)
        if not candidates and root.is_file():
            candidates = [root]
        if not candidates and root.is_dir():
            candidates = sorted(root.rglob("*.gguf"))
        for candidate in candidates:
            if candidate.exists():
                return str(candidate)
        return str(candidates[0]) if candidates else ""

    @property
    def mode_label(self) -> str:
        return {"openai": "OpenAI-совместимый API", "llama-server": "llama-server", "distributed": "распределённый RPC"}.get(
            self.settings.inference_mode, self.settings.inference_mode
        )

    def sessions(self) -> list[ChatSession]:
        return self.store.list_sessions()

    def session(self, session_id: str) -> ChatSession | None:
        for session in self.sessions():
            if session.id == session_id:
                session.messages = self.store.load_messages(session_id)
                return session
        return None

    def new_session(self, release_id: str = "") -> ChatSession:
        session = self.store.create_session("Новый чат", release_id)
        session.messages = []
        profile = str(getattr(self.settings, "resource_profile", "auto") or "auto")
        session.params.context = max(1024, min(131072, context_for(profile, self.settings)[0]))
        self.store.save_session(session)
        return session

    def delete_session(self, session_id: str) -> bool:
        """Удалить чат вместе с историей и остановить его генерацию."""
        if not any(item.id == session_id for item in self.sessions()):
            return False
        self.cancel(session_id)
        with self._lock:
            self._active.pop(session_id, None)
        self.store.delete_session(session_id)
        return True

    def update_params(self, session: ChatSession, params: ChatParams) -> None:
        session.params = params
        self.store.save_session(session)

    def stream(
        self,
        session: ChatSession,
        prompt: str,
        entry: TorrentEntry | None,
        peers: list,
        on_chunk: Callable[[GenerationChunk], None],
        attachments: list[ChatAttachment] | None = None,
        task: str = "chat",
        history: list[ChatMessage] | None = None,
    ) -> GenerationHandle:
        """R13: refuse to run unverified/incomplete models."""
        handle = GenerationHandle()
        self.last_activity = time.time()
        # All chunks, including refusals, are emitted from the worker thread.
        # A synchronous "done" would arrive before the caller stores the handle
        # returned here and leave the chat stuck in the generating state.
        with self._lock:
            self._active[session.id] = handle

        def emit(chunk: GenerationChunk) -> None:
            if handle.terminal and chunk.done:
                return
            if chunk.done:
                handle.terminal = True
            on_chunk(chunk)

        def run() -> None:
            stop_watch = threading.Event()
            scheduled = False
            try:
                self.scheduler.configure(
                    max_concurrent=int(
                        getattr(self.settings, "max_concurrent_generations", 2) or 0
                    ),
                    max_per_session=int(
                        getattr(self.settings, "max_concurrent_per_session", 1) or 0
                    ),
                    enabled=bool(
                        getattr(self.settings, "generation_queue_enabled", True)
                    ),
                )
                # Очередь общая для чата, API и распределённых запросов.
                scheduled = self.scheduler.acquire(
                    session.id, session.params.priority, handle.cancel_event
                )
                if not scheduled:
                    emit(GenerationChunk(text="", done=True, error=True, error_code="queue_unavailable"))
                    return
                # Внешние бэкенды (openai/llama-server) не зависят от состояния
                # торрент-релиза: им нужен только доступный сервер/модель.
                needs_model = self.settings.inference_mode == "distributed"
                plan = None
                if entry is not None:
                    if self.orchestrator is not None:
                        plan = self.orchestrator.plan_route(
                            entry,
                            peers,
                            local_only=session.params.local_only,
                        )
                    else:
                        plan = build_plan(
                            entry, peers, self.settings, session.params.local_only
                        )
                if entry is not None and needs_model and plan is not None and not plan.ready:
                    reason = plan.reason or can_run(entry, self.settings, peers)[1]
                    emit(GenerationChunk(text=f"[запуск заблокирован: {reason}]", done=True, error=True, error_code="model_not_ready"))
                    handle.cancel_event.set()
                    return
                route = plan.route if plan else []
                for item in attachments or []:
                    item.ensure_saved(self._media_dir())
                if entry is not None:
                    self._entry_models[entry.id] = (
                        self._model_path_for(entry),
                        list(entry.manifest.layers or []),
                    )
                model_path = (
                    self._model_path_for(entry)
                    if self.settings.inference_mode == "llama-server"
                    else ""
                )
                if not self.runtime.ensure(model_path):
                    emit(GenerationChunk(text=f"[{self.runtime.last_error}]", done=True, error=True, error_code="runtime_unavailable"))
                    handle.cancel_event.set()
                    return
                remote_nodes = [hop.node for hop in route if hop.remote]

                def watch_nodes() -> None:
                    """R16: перестроить маршрут при отвале или деградации клона."""
                    misses = 0
                    while not stop_watch.is_set() and not handle.cancel_event.wait(0.5):
                        current = [
                            hop.node for hop in plan.route if hop.remote
                        ] if plan else []
                        if not current:
                            break
                        alive = True
                        if self.orchestrator is not None and plan is not None:
                            health = self.orchestrator.plan_health(plan)
                            if not health["ok"]:
                                failed = set(health.get("failed", [])) | set(
                                    health.get("slow", [])
                                )
                                rebuilt = self.orchestrator.reroute(
                                    entry, peers, plan, failed_nodes=failed
                                )
                                if rebuilt.ready and rebuilt.remote_nodes:
                                    plan.apply_routing(rebuilt)
                                    route[:] = plan.route
                                    emit(
                                        GenerationChunk(
                                            text=(
                                                "\n[R16: маршрут перестроен — "
                                                f"{rebuilt.route_reason}]"
                                            )
                                        )
                                    )
                                    misses = 0
                                    continue
                                alive = False
                        elif self.discovery:
                            alive = any(
                                self.discovery.is_alive(node) for node in current
                            )
                        if not alive:
                            misses += 1
                            if misses >= 2:
                                emit(GenerationChunk(text="\n[R16: узел слоя исчез, генерация прервана]", done=True, error=True, error_code="route_lost"))
                                handle.cancel()
                                break
                        else:
                            misses = 0

                if remote_nodes:
                    threading.Thread(target=watch_nodes, name=f"torr-ai-watch-{session.id[:8]}", daemon=True).start()
                for chunk in self.adapter.stream(
                    prompt,
                    session.params,
                    self.settings,
                    handle.cancel_event,
                    route,
                    plan,
                    attachments,
                    task,
                    history,
                ):
                    if chunk.text:
                        handle.text += chunk.text
                    if chunk.stats:
                        handle.stats = chunk.stats
                    for item in chunk.media or []:
                        item.ensure_saved(self._media_dir())
                        handle.media.append(item)
                    emit(chunk)
            except Exception as exc:
                emit(GenerationChunk(text=f"[ошибка инференса: {exc}]", done=True, error=True, error_code="inference_error"))
            finally:
                stop_watch.set()
                if scheduled:
                    self.scheduler.release(session.id)
                with self._lock:
                    self._active.pop(session.id, None)
                # Adapters may stop on cancel without emitting a final chunk.
                if not handle.terminal:
                    try:
                        emit(GenerationChunk(text="", done=True))
                    except Exception:
                        pass

        threading.Thread(target=run, name=f"torr-ai-gen-{session.id[:8]}", daemon=True).start()
        return handle

    def maybe_unload_idle(self, entry) -> bool:
        """R19: free the runtime after an idle timeout."""
        if not entry or not entry.runtime_loaded:
            return False
        limit = self.settings.unload_idle_minutes * 60
        if limit > 0 and time.time() - self.last_activity < limit:
            return False
        self.runtime.stop()
        entry.runtime_loaded = False
        return True

    def cancel(self, session_id: str) -> None:
        with self._lock:
            handle = self._active.get(session_id)
        if handle:
            handle.cancel()

    def save_exchange(
        self,
        session: ChatSession,
        prompt: str,
        answer: str,
        handle: GenerationHandle,
        attachments: list[ChatAttachment] | None = None,
    ) -> None:
        incomplete = handle.cancel_event.is_set() or not (answer.strip() or handle.media)
        user_message = ChatMessage("user", prompt, attachments=list(attachments or []))
        assistant_message = ChatMessage(
            "assistant", answer, stats=handle.stats, incomplete=incomplete, media=list(handle.media)
        )
        self.store.append_message(session.id, user_message)
        self.store.append_message(session.id, assistant_message)
        session.messages.extend([user_message, assistant_message])
        if session.title == "Новый чат" and prompt.strip():
            session.title = prompt.strip()[:42]
            self.store.save_session(session)

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())
