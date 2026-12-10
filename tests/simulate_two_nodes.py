"""DIST-10 E2E: два узла в отдельных процессах, потеря основного, reroute.

Координатор генерирует tiny-GGUF через RPC к первичному узлу, убивает его,
фиксирует ошибку и телеметрию оркестратора (clone-down), перестраивает маршрут
на запасной клон и сверяет текст с локальным baseline. Запуск:

    python tests/simulate_two_nodes.py

Это два процесса на одной машине, а не две физические машины; сетевые
задержки localhost не измеряются.
"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RELEASE = "sim/two-nodes"
SECRET = "two-nodes-secret"


def _fixture(path: Path):
    from tests.test_all import RealForwardTests

    helper = RealForwardTests("test_real_forward_local_layers_stream_tokens")
    return helper._write_real_gguf(path)


def _manifest(path: Path, layers, signer=None):
    from torr_ai.core.models import FileInfo, Manifest
    from torr_ai.trust.signing import sign_manifest

    size = path.stat().st_size
    manifest = Manifest(
        release_id=RELEASE,
        name="two-nodes",
        total_size=size,
        piece_size=1024 * 1024,
        files=[FileInfo("model.gguf", size)],
        layers=layers,
    )
    return sign_manifest(manifest, signer) if signer is not None else manifest


def serve_node(gguf_path: str, secret: str, name: str) -> int:
    """Дочерний процесс: LayerNodeServer на эфемерном порту, READY в stdout."""
    from torr_ai.core.models import Settings
    from torr_ai.inference.node import LayerNodeServer, LayerSource

    path = Path(gguf_path)
    layers = _fixture(path)
    settings = Settings(
        mesh_secret=secret, layer_node_tls=False, data_dir=str(path.parent)
    )
    node = LayerNodeServer(settings, name, {})
    node.add_source(LayerSource(_manifest(path, layers), str(path)))
    address = node.start(port=0)
    print(f"READY {address}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        node.stop()
    return 0


class NodeProcess:
    def __init__(self, gguf_path: Path, name: str) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        self.proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--serve-node",
             str(gguf_path), SECRET, name],
            cwd=str(ROOT), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.address = self._read_ready()

    def _read_ready(self, timeout: float = 60.0) -> str:
        lines: queue.Queue[str] = queue.Queue()

        def reader() -> None:
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                lines.put(line)
                if line.startswith("READY "):
                    return

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=0.2)
            except queue.Empty:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"node process exited early: rc={self.proc.returncode}")
                continue
            if line.startswith("READY "):
                return line.split()[1].strip()
        raise RuntimeError("timeout waiting for node READY line")

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)


def main() -> int:
    import tempfile

    from torr_ai.core.models import (
        ChatParams,
        ModelStatus,
        PeerInfo,
        PieceStatus,
        Settings,
        TorrentEntry,
        VerificationVerdict,
    )
    from torr_ai.inference.adapters import DistributedAdapter
    from torr_ai.inference.node import RemoteLayerClient, clear_layer_kernels
    from torr_ai.inference.orchestrator import LayerOrchestrator
    from torr_ai.trust.signing import Signer

    failures: list[str] = []
    summary: dict[str, object] = {}

    def check(name: str, condition: bool, detail: str = "") -> None:
        print(f"[{'OK' if condition else 'FAIL'}] {name}" + (f": {detail}" if detail and not condition else ""))
        if not condition:
            failures.append(name)

    with tempfile.TemporaryDirectory(prefix="torrai-two-nodes-") as tmp:
        tmp_path = Path(tmp)
        coord_path = tmp_path / "model.gguf"
        layers = _fixture(coord_path)
        signer = Signer(tmp_path / "key.key")
        manifest = _manifest(coord_path, layers, signer)
        settings = Settings(mesh_secret=SECRET, layer_node_tls=False, data_dir=tmp)
        orch = LayerOrchestrator(settings)
        adapter = DistributedAdapter(
            RemoteLayerClient(settings),
            orchestrator=orch,
            model_path_resolver=lambda release_id: (str(coord_path), layers),
        )

        def generate(plan):
            params = ChatParams(max_tokens=3, temperature=0.0, seed=0, system_prompt="")
            started = time.perf_counter()
            chunks = list(
                adapter.stream(
                    "hi", params, Settings(demo_tokens_per_sec=1000.0),
                    threading.Event(), [], plan=plan,
                )
            )
            elapsed = time.perf_counter() - started
            text = "".join(
                chunk.text for chunk in chunks if not getattr(chunk, "error", False)
            )
            return text, chunks, elapsed

        def plan_to(address: str):
            return SimpleNamespace(
                entry_id=RELEASE,
                local_layers=[0, 2],
                remote_layers=[1],
                estimated_rtt_ms=0.0,
                remote_node=lambda index, addr=address: addr,
            )

        node_a = NodeProcess(tmp_path / "node-a.gguf", "node-a")
        node_b = NodeProcess(tmp_path / "node-b.gguf", "node-b")
        addr_a, addr_b = node_a.address, node_b.address
        print(f"node-a: {addr_a}\nnode-b: {addr_b}")
        try:
            baseline, _chunks, base_s = generate(
                SimpleNamespace(
                    entry_id=RELEASE, local_layers=[0, 1, 2], remote_layers=[],
                    estimated_rtt_ms=0.0, remote_node=lambda index: "",
                )
            )
            check("local baseline", baseline == "hihihi", repr(baseline))

            text_a, chunks_a, a_s = generate(plan_to(addr_a))
            check("generation via primary node process", text_a == baseline, repr(text_a))
            check(
                "primary path is real forward",
                bool(chunks_a and chunks_a[-1].stats and not chunks_a[-1].stats.demo),
            )

            node_a.stop()
            _text_dead, chunks_dead, dead_s = generate(plan_to(addr_a))
            check(
                "dead node surfaces an error chunk",
                any(getattr(chunk, "error", False) for chunk in chunks_dead),
            )
            snapshot = orch.snapshot()
            check(
                "orchestrator recorded clone-down",
                snapshot["stats"]["probe_failures"] >= 1
                and any("clone-down" in str(event) for event in snapshot["events"]),
                str(snapshot["stats"]),
            )

            entry = TorrentEntry(
                manifest=manifest,
                pieces=[PieceStatus.MISSING],
                progress=0.0,
                status=ModelStatus.READY,
                verification=VerificationVerdict(
                    "Verified", signer.public_hex[:12], True, True
                ),
            )
            peers = [
                PeerInfo(addr_a, layers=[0, 1, 2], latency_ms=1.0),
                PeerInfo(addr_b, layers=[0, 1, 2], latency_ms=5.0),
            ]
            initial = orch.plan_route(entry, peers)
            check("initial route picks primary", initial.remote_node(1) == addr_a,
                  str(initial.remote_nodes))
            rebuilt = orch.reroute(entry, peers, initial, failed_nodes={addr_a})
            check("reroute ready and targets backup",
                  rebuilt.ready and rebuilt.remote_node(1) == addr_b,
                  f"ready={rebuilt.ready} reason={rebuilt.reason} nodes={rebuilt.remote_nodes}")

            text_b, chunks_b, b_s = generate(rebuilt)
            check("generation via backup node process", text_b == baseline, repr(text_b))
            check(
                "backup path is real forward",
                bool(chunks_b and chunks_b[-1].stats and not chunks_b[-1].stats.demo),
            )
            snapshot = orch.snapshot(entry, peers)
            check(
                "orchestrator recorded reroute",
                snapshot["stats"]["reroutes"] >= 1
                and any("reroute" in str(event) for event in snapshot["events"]),
                str(snapshot["stats"]),
            )
            summary = {
                "baseline_text": baseline,
                "local_s": round(base_s, 3),
                "via_primary_s": round(a_s, 3),
                "via_dead_s": round(dead_s, 3),
                "via_backup_s": round(b_s, 3),
                "probe_failures": snapshot["stats"]["probe_failures"],
                "reroutes": snapshot["stats"]["reroutes"],
            }
        finally:
            node_a.stop()
            node_b.stop()
            clear_layer_kernels()

    print(f"summary: {summary}")
    if failures:
        print(f"\n{len(failures)} failure(s): {failures}")
        return 1
    print("\nTwo-node E2E passed")
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 5 and sys.argv[1] == "--serve-node":
        raise SystemExit(serve_node(sys.argv[2], sys.argv[3], sys.argv[4]))
    raise SystemExit(main())
