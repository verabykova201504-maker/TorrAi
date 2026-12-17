from __future__ import annotations

import hashlib
import io
import json
import shutil
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from torr_ai.app.service import ApplicationService
from torr_ai.app.settings_store import SettingsStore
from torr_ai.core.models import ChatParams, Manifest, ModelStatus, PieceStatus, Settings
from torr_ai.storage.cache import build_synthetic_layer_map
from torr_ai.trust.signing import sign_manifest


def wait_until(predicate, timeout=30.0, step=0.1, label="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    raise AssertionError(f"timeout waiting for {label}")


class FakeOpenAIHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            body = json.dumps(
                {
                    "data": [
                        {
                            "id": "fake-model",
                            "input_modalities": ["text", "image"],
                            "output_modalities": ["text"],
                        }
                    ]
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        _ = self.rfile.read(length)
        if self.path.rstrip("/").endswith("/chat/completions"):
            chunks = [
                b'data: {"choices":[{"delta":{"content":"ok "}}]}\n\n',
                b'data: {"choices":[{"delta":{"content":"from fake runtime"}}]}\n\n',
                b"data: [DONE]\n\n",
            ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            for chunk in chunks:
                self.wfile.write(chunk)
                self.wfile.flush()
                time.sleep(0.05)
            return
        self.send_error(404)


def make_service(tmp: str, **overrides):
    params = dict(
        data_dir=tmp,
        use_real_libtorrent=False,
        layer_node_enabled=False,
        layer_node_dht=False,
        discovery_enabled=False,
        reputation_gossip_enabled=False,
        api_enabled=False,
        webseeds_enabled=False,
        inference_mode="distributed",
    )
    params.update(overrides)
    config = Settings(**params)
    SettingsStore(Path(tmp) / "settings.json").save(config)
    service = ApplicationService(data_dir=tmp)
    service.start()
    return service


def seed_manifest(
    service,
    release_id="local/sim-ready",
    name="Sim Model",
    size=4 * 1024 * 1024,
    layer_count=4,
):
    piece_size = size // layer_count
    manifest = Manifest(
        release_id=release_id,
        name=name,
        total_size=size,
        piece_size=piece_size,
        files=[
            {
                "path": "model.gguf",
                "size": size,
                "priority": 5,
                "piece_start": 0,
                "piece_end": layer_count - 1,
            }
        ],
        layers=build_synthetic_layer_map(size, piece_size, layer_count),
    )
    return sign_manifest(Manifest.from_dict(manifest.to_dict()), service.signer)


def add_ready_entry(service, release_id="local/sim-ready", name="Sim Model"):
    entry = service.add_torrent(
        seed_manifest(service, release_id=release_id, name=name), initial_progress=1.0
    )
    for index in range(len(entry.pieces)):
        entry.pieces[index] = PieceStatus.VERIFIED
    entry.progress = 1.0
    entry.status = ModelStatus.READY
    service.store.save_torrent(entry)
    return entry


def collect_chat(service, release_id, prompt, task="chat", timeout=60, max_tokens=None):
    session = service.store.create_session(f"sim-{task}", release_id=release_id)
    # Tiny GGUF fixtures carry a minimal vocabulary; the default Russian
    # system prompt is not in it, so keep the prompt empty for test runs.
    session.params.system_prompt = ""
    if max_tokens is not None:
        session.params.max_tokens = max_tokens
    entry = service.entry(release_id)
    chunks = []
    done = threading.Event()

    def on_chunk(chunk):
        chunks.append(chunk)
        if chunk.done or chunk.stats:
            done.set()

    service.gateway.stream(session, prompt, entry, service.inference_peers(entry), on_chunk, task=task)
    ok = done.wait(timeout=timeout)
    text = "".join(c.text for c in chunks)
    return ok, text, chunks, session


def main():
    failures = []

    def check(name, fn):
        try:
            fn()
            print(f"[OK] {name}")
        except Exception as exc:
            failures.append((name, exc))
            print(f"[FAIL] {name}: {exc}")

    # 1) Real forward end-to-end on a tiny GGUF fixture
    def real_forward_flow():
        from tests.test_all import RealForwardTests

        tmp = tempfile.mkdtemp(prefix="torrai-sim-real-")
        try:
            service = make_service(tmp)
            try:
                gguf = Path(tmp) / "tiny.gguf"
                RealForwardTests(
                    "test_real_forward_local_layers_stream_tokens"
                )._write_real_gguf(gguf)
                entry = service.import_model(
                    str(gguf), name="Sim Tiny", piece_mb=1, layers=3
                )
                session = service.store.create_session("sim-real", release_id=entry.id)
                session.params.max_tokens = 3
                session.params.system_prompt = ""
                chunks = []
                done = threading.Event()

                def on_chunk(chunk):
                    chunks.append(chunk)
                    if chunk.done:
                        done.set()

                service.gateway.stream(
                    session,
                    "hi",
                    entry,
                    service.inference_peers(entry),
                    on_chunk,
                )
                assert done.wait(30), "real forward did not finish"
                text = "".join(c.text for c in chunks if not c.done)
                assert text == "hihihi", text[:120]
            finally:
                service.shutdown()
                service.store.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    check("real forward chat flow", real_forward_flow)

    # 2) OpenAI-compatible fake server flow
    def openai_flow():
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAIHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        tmp = tempfile.mkdtemp(prefix="torrai-sim-openai-")
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}/v1"
            service = make_service(
                tmp,
                inference_mode="openai",
                inference_base_url=base,
                inference_model="fake-model",
                runtime_request_timeout_ms=30_000,
            )
            try:
                entry = service.add_torrent(seed_manifest(service))
                ok, text, _, _ = collect_chat(service, entry.id, "ping")
                assert ok, "openai chat did not finish"
                assert "ok from fake runtime" in text, text
            finally:
                service.shutdown()
                service.store.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            shutil.rmtree(tmp, ignore_errors=True)

    check("openai-compatible chat flow", openai_flow)

    # 3) Add custom torrent-like manifest, publish, seed gating
    def add_publish_flow():
        tmp = tempfile.mkdtemp(prefix="torrai-sim-publish-")
        try:
            service = make_service(tmp, inference_mode="distributed")
            try:
                manifest = Manifest(
                    release_id="local/sim-bundle",
                    name="Sim Bundle",
                    family="bundle",
                    total_size=1024 * 1024,
                    piece_size=256 * 1024,
                    files=[{"path": "weights/model.gguf", "size": 1024 * 1024, "priority": 5, "piece_start": 0, "piece_end": 3}],
                    layers=build_synthetic_layer_map(1024 * 1024, 256 * 1024, 4),
                )
                manifest = Manifest.from_dict(manifest.to_dict())  # normalize
                manifest = sign_manifest(manifest, service.signer)
                entry = service.add_torrent(manifest, initial_progress=1.0)
                for i in range(len(entry.pieces)):
                    entry.pieces[i] = PieceStatus.VERIFIED
                entry.progress = 1.0
                service.store.save_torrent(entry)
                path = service.seed_from_cache(entry.id)
                assert Path(path).exists(), path
                published = service.publish_release(entry.id, consent=True)
                assert published.files[0].sha256, "file hash missing"
                assert all(layer.sha256 for layer in published.layers), "layer hashes missing"
            finally:
                service.shutdown()
                service.store.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    check("add/publish/seed flow", add_publish_flow)

    # 4) Bundle pack flow: model + agent code
    def bundle_flow():
        tmp = tempfile.mkdtemp(prefix="torrai-sim-bundle-")
        try:
            source = Path(tmp) / "bundle-src"
            model = source / "model.gguf"
            model.parent.mkdir(parents=True)
            model.write_bytes(bytes(range(256)) * 4096)
            agent = source / "agent-code"
            agent.mkdir()
            (agent / "agent.py").write_text("print('hello from agent')\n", encoding="utf-8")
            (agent / "config.json").write_text('{"name": "sim"}\n', encoding="utf-8")
            (agent / ".env").write_text("SECRET=1\n", encoding="utf-8")
            cache = agent / "__pycache__"
            cache.mkdir()
            (cache / "agent.pyc").write_bytes(b"junk")

            service = make_service(tmp, inference_mode="distributed")
            try:
                entry = service.pack_bundle(
                    release_id="local/sim-bundle-agent",
                    name="Sim Bundle + Agent",
                    model_path=model,
                    agent_path=agent,
                    piece_mb=1,
                    layers=4,
                )
                manifest = entry.manifest
                assert manifest.kind == "bundle", manifest.kind
                assert [item.kind for item in manifest.components] == ["model", "agent"]
                paths = {item.path for item in manifest.files}
                assert "model/model.gguf" in paths, paths
                assert "agent/agent.py" in paths, paths
                assert "agent/.env" not in paths, paths
                assert "agent/__pycache__/agent.pyc" not in paths, paths
                assert manifest.piece_hashes, "piece hashes missing"
                assert all(layer.sha256 for layer in manifest.layers), "layer hashes missing"
                ok, errors = service.verify_pieces(entry.id)
                assert ok, errors
                torrent_file = service.storage.torrent_path(entry.id)
                assert torrent_file.exists(), torrent_file
                from torr_ai.swarm.bep19 import torrent_summary

                summary = torrent_summary(torrent_file.read_bytes())
                assert summary.infohash == manifest.infohash, summary.infohash
                assert summary.total_size == manifest.total_size, summary.total_size
                assert len(summary.piece_hashes) == len(manifest.piece_hashes)
                assert service.seed_from_cache(entry.id)
                published = service.publish_release(entry.id, consent=True)
                assert published.components[0].sha256 == manifest.components[0].sha256
            finally:
                service.shutdown()
                service.store.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    check("bundle pack/seed/publish/chat flow", bundle_flow)

    # 5) DHT layer download simulation
    def dht_download_flow():
        from torr_ai.core.events import EventBus
        from torr_ai.inference.node import LayerNodeServer, LayerSource, RemoteLayerClient, layer_sha256
        from torr_ai.swarm.dht import DhtLayerDiscovery, FakeDhtSession
        from torr_ai.swarm.discovery import LayerDiscovery

        tmp = tempfile.mkdtemp(prefix="torrai-sim-dht-")
        try:
            service = make_service(tmp, inference_mode="distributed")
            try:
                manifest = Manifest(
                    release_id="local/dht-sim",
                    name="DHT sim",
                    total_size=4 * 1024 * 1024,
                    piece_size=1024 * 1024,
                    files=[{"path": "model.gguf", "size": 4 * 1024 * 1024, "priority": 5, "piece_start": 0, "piece_end": 3}],
                    layers=build_synthetic_layer_map(4 * 1024 * 1024, 1024 * 1024, 4),
                )
                manifest = Manifest.from_dict(manifest.to_dict())
                for layer in manifest.layers:
                    layer.sha256 = layer_sha256(manifest.release_id, layer)
                manifest = sign_manifest(manifest, service.signer)

                server = LayerNodeServer(
                    Settings(mesh_secret="sim", layer_node_tls=False, data_dir=tmp),
                    "alice",
                    {manifest.release_id: LayerSource(manifest)},
                )
                server.start(port=0)
                try:
                    session = FakeDhtSession()
                    publisher = DhtLayerDiscovery(
                        Settings(mesh_secret="sim", layer_node_tls=False),
                        LayerDiscovery(
                            Settings(mesh_secret="sim", layer_node_tls=False),
                            node_id="alice",
                            external_host="127.0.0.1",
                        ),
                        EventBus(),
                        session=session,
                    )
                    publisher.publish(
                        manifest.release_id,
                        [layer.index for layer in manifest.layers],
                        server.server.server_address[1],
                        tls=False,
                        immediate=True,
                    )

                    service.dht.set_session(session)
                    service.settings.mesh_secret = "sim"
                    service.settings.layer_node_tls = False
                    service.settings.layer_node_dht = True
                    service.dht.refresh_keys()
                    service.remote_layers = RemoteLayerClient(
                        service.settings, service.ledger, observer_key=service.observer_key
                    )

                    entry = service.add_torrent(manifest)
                    fetched = service.download_from_dht(entry, max_layers=2, refresh=True)
                    assert fetched, "no layers fetched from dht"
                    assert entry.layers_ready >= 1, f"layers_ready={entry.layers_ready}"
                finally:
                    server.stop()
            finally:
                service.shutdown()
                service.store.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    check("dht layer download flow", dht_download_flow)

    # 6) Agent code by URL with mandatory SHA-256
    def agent_url_flow():
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("agent/agent.py", "print('remote agent')\n")
            archive.writestr("agent/config.json", '{"name": "sim"}\n')
        payload = buffer.getvalue()
        digest = hashlib.sha256(payload).hexdigest()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                if self.path.split("?", 1)[0] != "/agent.zip":
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        tmp = tempfile.mkdtemp(prefix="torrai-sim-agent-url-")
        try:
            model = Path(tmp) / "model.gguf"
            model.write_bytes(bytes(range(256)) * 4096)
            service = make_service(tmp, inference_mode="distributed")
            try:
                url = f"http://127.0.0.1:{server.server_address[1]}/agent.zip"
                entry = service.pack_bundle(
                    release_id="local/sim-agent-url",
                    name="Sim Agent URL",
                    model_path=model,
                    agent_path="",
                    agent_url=url,
                    agent_sha256=digest,
                    piece_mb=1,
                    layers=4,
                )
                manifest = entry.manifest
                agent = manifest.components[1]
                assert agent.source_url == url, agent.source_url
                assert agent.archive_sha256 == digest, agent.archive_sha256
                paths = {item.path for item in manifest.files}
                assert any(path.endswith("agent/agent.py") for path in paths), paths
                ok, errors = service.verify_pieces(entry.id)
                assert ok, errors
            finally:
                service.shutdown()
                service.store.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            shutil.rmtree(tmp, ignore_errors=True)

    check("agent URL fetch/verify/pack flow", agent_url_flow)

    # 7) Download queue with manual priority and user pause
    def download_queue_flow():
        tmp = tempfile.mkdtemp(prefix="torrai-sim-queue-")
        try:
            service = make_service(
                tmp,
                inference_mode="distributed",
                max_active_downloads=1,
                download_limit_kbps=64,
            )
            try:
                def add(release_id, priority):
                    manifest = Manifest(
                        release_id=release_id,
                        name=release_id,
                        total_size=64 * 1024 * 1024,
                        piece_size=1024 * 1024,
                        files=[
                            {
                                "path": "model.gguf",
                                "size": 64 * 1024 * 1024,
                                "priority": 5,
                                "piece_start": 0,
                                "piece_end": 63,
                            }
                        ],
                        layers=build_synthetic_layer_map(
                            64 * 1024 * 1024, 1024 * 1024, 8
                        ),
                    )
                    manifest = Manifest.from_dict(manifest.to_dict())
                    manifest = sign_manifest(manifest, service.signer)
                    return service.add_torrent(
                        manifest, initial_progress=0.0, priority=priority
                    )

                low = add("local/sim-queue-low", 1)
                high = add("local/sim-queue-high", 9)
                assert low.status == ModelStatus.QUEUED, low.status
                assert high.status != ModelStatus.QUEUED, high.status

                service.set_torrent_priority(low.id, 9)
                assert low.status != ModelStatus.QUEUED, low.status
                assert high.status == ModelStatus.QUEUED, high.status

                service.set_torrent_priority(low.id, 1)
                assert low.status == ModelStatus.QUEUED, low.status
                assert high.status != ModelStatus.QUEUED, high.status

                service.pause(high.id)
                assert service.entry(high.id).status == ModelStatus.PAUSED
                service.set_torrent_priority(high.id, 9)
                assert service.entry(high.id).status == ModelStatus.PAUSED
            finally:
                service.shutdown()
                service.store.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    check("download queue/priority flow", download_queue_flow)

    # 8) Generation scheduler: priority, FIFO and cancel
    def generation_queue_flow():
        from torr_ai.inference.scheduler import GenerationScheduler

        scheduler = GenerationScheduler(max_concurrent=1, max_per_session=1)
        assert scheduler.acquire("main", 5)
        order = []

        def worker(session_id, priority):
            acquired = scheduler.acquire(session_id, priority)
            try:
                if acquired:
                    order.append(session_id)
                    time.sleep(0.02)
            finally:
                if acquired:
                    scheduler.release(session_id)

        threads = []
        try:
            for session_id, priority in (("first", 5), ("urgent", 9)):
                thread = threading.Thread(
                    target=worker, args=(session_id, priority)
                )
                thread.start()
                threads.append(thread)
                wait_until(
                    lambda: scheduler.waiting() >= len(threads),
                    label="scheduler queue",
                )
        finally:
            scheduler.release("main")
        for thread in threads:
            thread.join(timeout=5)
            assert not thread.is_alive(), "scheduler worker stuck"
        assert order == ["urgent", "first"], order

        assert scheduler.acquire("main", 5)
        cancel = threading.Event()
        result = []
        thread = threading.Thread(
            target=lambda: result.append(scheduler.acquire("waiting", 5, cancel))
        )
        thread.start()
        try:
            wait_until(
                lambda: scheduler.waiting() == 1, label="scheduler cancel queue"
            )
            cancel.set()
            thread.join(timeout=5)
            assert not thread.is_alive(), "cancelled request stuck"
            assert result == [False], result
        finally:
            scheduler.release("main")

    check("generation scheduler flow", generation_queue_flow)

    # 9) Incomplete models helper: list + heal through web-seed/DHT
    def incomplete_help_flow():
        tmp = tempfile.mkdtemp(prefix="torrai-sim-heal-")
        try:
            service = make_service(tmp, inference_mode="distributed")
            try:
                manifest = Manifest(
                    release_id="local/sim-heal",
                    name="Sim Heal",
                    total_size=4 * 1024 * 1024,
                    piece_size=1024 * 1024,
                    files=[
                        {
                            "path": "model.gguf",
                            "size": 4 * 1024 * 1024,
                            "priority": 5,
                            "piece_start": 0,
                            "piece_end": 3,
                        }
                    ],
                    layers=build_synthetic_layer_map(
                        4 * 1024 * 1024, 1024 * 1024, 4
                    ),
                )
                manifest = Manifest.from_dict(manifest.to_dict())
                manifest = sign_manifest(manifest, service.signer)
                entry = service.add_torrent(manifest, initial_progress=0.0)
                assert entry.id in [
                    item.id for item in service.incomplete_entries()
                ], "incomplete model not listed"

                def fake_web(entry, max_layers=4):
                    entry.pieces[0] = PieceStatus.VERIFIED
                    entry.downloaded = entry.manifest.piece_size
                    entry.progress = 0.25
                    return [0]

                def fake_dht(entry, max_layers=8, *, refresh=False):
                    entry.pieces[1] = PieceStatus.VERIFIED
                    entry.downloaded = 2 * entry.manifest.piece_size
                    entry.progress = 0.5
                    return [1]

                service.download_from_webseeds = fake_web
                service.download_from_dht = fake_dht
                result = service.heal_incomplete(entry.id, max_layers=2)
                assert result["webseed_layers"] == [0], result
                assert result["dht_layers"] == [1], result
                assert result["missing_pieces"] == 2, result
                assert entry.progress == 0.5, entry.progress
            finally:
                service.shutdown()
                service.store.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    check("incomplete model help flow", incomplete_help_flow)

    # 10) Orchestrator: clone equalization, nearest route, reroute
    def orchestrator_flow():
        from torr_ai.core.models import PeerInfo
        from torr_ai.inference.orchestrator import LayerOrchestrator

        tmp = tempfile.mkdtemp(prefix="torrai-sim-orch-")
        try:
            service = make_service(tmp, inference_mode="distributed")
            try:
                entry = add_ready_entry(service)
                entry.pieces = [PieceStatus.VERIFIED] * len(entry.pieces)
                entry.progress = 1.0
                entry.status = ModelStatus.READY
                service.store.save_torrent(entry)

                # Missing model: both clones hold every layer, so the nearest
                # route must win and reroute to the far clone after a failure.
                layer_indices = [layer.index for layer in entry.manifest.layers]
                assert layer_indices, "synthetic release has no layers"
                entry.pieces = [PieceStatus.MISSING] * len(entry.pieces)
                entry.progress = 0.0
                peers = [
                    PeerInfo(
                        "near:6883",
                        layers=layer_indices,
                        latency_ms=2.0,
                        queue_depth=0,
                        load=0.1,
                    ),
                    PeerInfo(
                        "far:6883",
                        layers=layer_indices,
                        latency_ms=30.0,
                        queue_depth=2,
                        load=0.8,
                    ),
                ]
                orch = LayerOrchestrator(service.settings)
                plan = orch.plan_route(entry, peers)
                assert plan.ready, plan.reason
                assert not plan.local_layers, plan.to_dict()
                remote_hops = [hop for hop in plan.route if hop.remote]
                assert remote_hops, plan.to_dict()
                assert all(hop.node == "near:6883" for hop in remote_hops), plan.to_dict()

                orch.mark_failure("near:6883", "timeout")
                rebuilt = orch.reroute(entry, peers, plan, failed_nodes={"near:6883"})
                assert rebuilt.ready, rebuilt.reason
                assert all(
                    hop.node == "far:6883"
                    for hop in rebuilt.route
                    if hop.remote
                ), rebuilt.to_dict()

                # Replication: a rare layer with one holder is preferred over
                # already replicated critical layers, then downloaded as a clone.
                rare = layer_indices[-1]
                held = [index for index in layer_indices if index != rare]
                peers2 = [
                    PeerInfo("p1:6883", layers=held, latency_ms=1.0),
                    PeerInfo("p2:6883", layers=held, latency_ms=2.0),
                    PeerInfo("rare:6883", layers=[rare], latency_ms=3.0),
                ]
                states = orch.clone_states(entry, peers2)
                deficits = {state.index: state.deficit for state in states}
                assert deficits[rare] > deficits[held[0]], deficits
                fetched: list[int] = []

                def fetcher(_entry, index, _peer):
                    fetched.append(index)
                    return True

                result = orch.auto_replicate(
                    entry,
                    peers2,
                    fetcher=fetcher,
                    max_layers=1,
                    force=True,
                )
                assert rare in result["fetched"], result
                assert fetched == [rare], fetched

                snapshot = service.orchestrator_status(entry.id)
                assert "layers" in snapshot and snapshot["layers"], snapshot
            finally:
                service.shutdown()
                service.store.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # 11) Mode transitions audit (TEST-04): openai/llama-server/distributed
    # на одном сервисе туда-обратно + жизненный цикл торрента и cancel.
    def mode_transitions_flow():
        from unittest import mock

        from torr_ai.inference import adapters as adapters_module
        from torr_ai.trust.signing import sign_manifest as _sign_manifest

        class _LlamaFakeHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                body = b'{"status":"ok"}'
                self.send_response(200 if self.path == "/health" else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                chunks = [
                    b'data: {"choices":[{"delta":{"content":"from fake llama"}}]}\n\n',
                    b"data: [DONE]\n\n",
                ]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(sum(len(c) for c in chunks)))
                self.end_headers()
                for chunk in chunks:
                    self.wfile.write(chunk)
                    self.wfile.flush()

        class _FakeProcess:
            def __init__(self, *args, **kwargs):
                self._alive = True

            def poll(self):
                return None if self._alive else 0

            def terminate(self):
                self._alive = False

            def wait(self, timeout=None):
                return 0

            def kill(self):
                self._alive = False

        def collect2(service, entry_id, prompt, max_tokens=None, timeout=30, system_prompt=None):
            entry = service.entry(entry_id) if entry_id else None
            session = service.store.create_session("audit", release_id=entry_id)
            if max_tokens is not None:
                session.params.max_tokens = max_tokens
            if system_prompt is not None:
                session.params.system_prompt = system_prompt
            chunks = []
            done = threading.Event()

            def on_chunk(chunk):
                chunks.append(chunk)
                if chunk.done or chunk.stats:
                    done.set()

            handle = service.gateway.stream(
                session, prompt, entry,
                service.inference_peers(entry) if entry else [],
                on_chunk, task="chat",
            )
            finished = done.wait(timeout=timeout)
            text = "".join(c.text for c in chunks)
            return finished, text, chunks, handle

        tmp = tempfile.mkdtemp(prefix="torrai-sim-modes-")
        fake_openai = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAIHandler)
        threading.Thread(target=fake_openai.serve_forever, daemon=True).start()
        llama_fake = ThreadingHTTPServer(("127.0.0.1", 0), _LlamaFakeHandler)
        threading.Thread(target=llama_fake.serve_forever, daemon=True).start()
        slow_server = None
        service = make_service(tmp)
        try:
            from tests.test_all import RealForwardTests

            gguf_path = Path(tmp) / "tiny.gguf"
            RealForwardTests(
                "test_real_forward_local_layers_stream_tokens"
            )._write_real_gguf(gguf_path)
            real_entry = service.import_model(
                str(gguf_path), name="Audit Tiny", piece_mb=1, layers=3
            )
            ok, text, chunks, _ = collect2(
                service, real_entry.id, "hi", max_tokens=3, system_prompt=""
            )
            assert ok and text == "hihihi", text[:120]

            manifest = Manifest(
                release_id="local/audit-incomplete",
                name="Audit Incomplete",
                total_size=1024 * 1024,
                piece_size=256 * 1024,
                files=[{"path": "weights/model.gguf", "size": 1024 * 1024, "priority": 5, "piece_start": 0, "piece_end": 3}],
                layers=build_synthetic_layer_map(1024 * 1024, 256 * 1024, 4),
            )
            manifest = Manifest.from_dict(manifest.to_dict())
            manifest = _sign_manifest(manifest, service.signer)
            bad_entry = service.add_torrent(manifest, initial_progress=0.0)
            ok, _text, chunks, _ = collect2(service, bad_entry.id, "hi", max_tokens=4)
            assert ok and "model_not_ready" in [getattr(c, "error_code", None) for c in chunks]

            service.settings.inference_base_url = f"http://127.0.0.1:{fake_openai.server_address[1]}/v1"
            service.gateway.set_mode("openai")
            ok, text, _chunks, _ = collect2(service, real_entry.id, "ping", max_tokens=8)
            assert ok and "from fake runtime" in text, text[:120]
            fake_openai.shutdown()
            fake_openai.server_close()
            ok, _text, chunks, _ = collect2(service, real_entry.id, "ping", max_tokens=8, timeout=20)
            assert ok and any(getattr(c, "error_code", None) for c in chunks)
            service.gateway.set_mode("distributed")
            ok, text, chunks, _ = collect2(
                service, real_entry.id, "hi", max_tokens=3, system_prompt=""
            )
            assert ok and text == "hihihi", text[:120]

            service.gateway.set_mode("llama-server")
            ok, _text, chunks, _ = collect2(service, real_entry.id, "hi", max_tokens=4)
            assert ok and "runtime_unavailable" in [getattr(c, "error_code", None) for c in chunks]

            service.settings.llama_port = llama_fake.server_address[1]
            service.settings.llama_server_path = str(Path(tmp) / "fake-llama-server.exe")
            service.settings.llama_health_timeout_s = 5.0
            service.gateway.set_mode("llama-server")
            with mock.patch.object(adapters_module.subprocess, "Popen", _FakeProcess):
                ok, text, _chunks, _ = collect2(service, real_entry.id, "hi", max_tokens=4)
                assert ok and "from fake llama" in text, text[:120]
                service.gateway.runtime.stop()

            service.gateway.set_mode("distributed")
            ok, _text, chunks, _ = collect2(service, bad_entry.id, "hi", max_tokens=4)
            assert ok and "model_not_ready" in [getattr(c, "error_code", None) for c in chunks]
            ok, _text, chunks, _ = collect2(service, real_entry.id, "hi", max_tokens=3)
            assert ok and "tokenizer_error" in [getattr(c, "error_code", None) for c in chunks]
            ok, text, chunks, _ = collect2(service, real_entry.id, "hi", max_tokens=3, system_prompt="")
            assert ok and text == "hihihi" and chunks[-1].stats, text[:120]

            service.pause(real_entry.id)
            assert service.entry(real_entry.id).status == ModelStatus.PAUSED
            service.resume(real_entry.id)
            wait_until(
                lambda: service.entry(real_entry.id).progress >= 0.999
                and service.entry(real_entry.id).status in (ModelStatus.READY, ModelStatus.SEEDING),
                timeout=15, label="resume to ready",
            )
            assert Path(service.seed_from_cache(real_entry.id)).exists()
            try:
                service.seed_from_cache(bad_entry.id)
                raise AssertionError("seed_from_cache incomplete must refuse")
            except RuntimeError:
                pass
            try:
                service.publish_release(real_entry.id, consent=False)
                raise AssertionError("publish without consent must refuse")
            except PermissionError:
                pass
            assert service.recheck_report(real_entry.id)

            gguf2 = Path(tmp) / "tiny2.gguf"
            RealForwardTests("test_real_forward_local_layers_stream_tokens")._write_real_gguf(gguf2)
            entry2 = service.import_model(str(gguf2), name="Audit Tiny2", piece_mb=1, layers=3)
            (Path(entry2.path) / entry2.manifest.files[0].path).unlink()
            ok, _text, chunks, _ = collect2(service, entry2.id, "hi", max_tokens=3)
            assert ok and any(
                getattr(c, "error_code", None) == "real_forward_unavailable"
                for c in chunks
            ), chunks

            class _SlowHandler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"
                def log_message(self, *args):
                    pass
                def do_GET(self):
                    if self.path.rstrip("/").endswith("/models"):
                        body = b'{"data":[{"id":"fake-model"}]}'
                        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
                    else:
                        self.send_error(404)
                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0")); _ = self.rfile.read(length)
                    self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
                    try:
                        for word in (b"slow ", b"stream ", b"here"):
                            self.wfile.write(b'data: {"choices":[{"delta":{"content":"' + word + b'"}}]}\n\n'); self.wfile.flush(); time.sleep(1.5)
                        self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass

            slow_server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
            threading.Thread(target=slow_server.serve_forever, daemon=True).start()
            service.settings.inference_base_url = f"http://127.0.0.1:{slow_server.server_address[1]}/v1"
            service.gateway.set_mode("openai")
            cancel_chunks = []
            cancel_done = threading.Event()
            session = service.store.create_session("audit-cancel", release_id=real_entry.id)
            def _on_cancel(chunk):
                cancel_chunks.append(chunk)
                if chunk.done:
                    cancel_done.set()
            handle = service.gateway.stream(session, "hi", real_entry, [], _on_cancel, task="chat")
            time.sleep(2.0)
            handle.cancel()
            assert cancel_done.wait(timeout=15), "cancelled stream did not finish"
            assert sum(1 for c in cancel_chunks if c.done) == 1
            service.gateway.set_mode("distributed")

            result = service.remove_torrent(bad_entry.id, delete_files=True)
            assert service.entry(bad_entry.id) is None and result.get("files_deleted"), result
        finally:
            if slow_server is not None:
                slow_server.shutdown(); slow_server.server_close()
            try:
                fake_openai.server_close()
            except Exception:
                pass
            llama_fake.shutdown(); llama_fake.server_close()
            service.shutdown()
            service.store.close()
            shutil.rmtree(tmp, ignore_errors=True)

    check("mode transitions flow", mode_transitions_flow)
    check("orchestrator route/replication flow", orchestrator_flow)

    if failures:
        print(f"\n{len(failures)} failure(s)")
        for name, exc in failures:
            print(f"- {name}: {exc}")
        raise SystemExit(1)
    print("\nAll simulation flows passed")


if __name__ == "__main__":
    main()
