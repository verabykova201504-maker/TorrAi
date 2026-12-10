"""DIST-10 E2E: два узла в отдельных процессах, потеря основного, reroute.

Координатор генерирует tiny-GGUF через RPC к первичному узлу, убивает его,
фиксирует ошибку и телеметрию оркестратора (clone-down), перестраивает маршрут
на запасной клон и сверяет текст с локальным baseline. Запуск:

    python tests/simulate_two_nodes.py [--wide]

``--wide`` (TEST-05) — та же схема на фикстуре hidden=64 (2 блока, SPM):
кросс-процессный RPC при размерностях реальных моделей (>256).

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


def _fixture(path: Path, wide: bool = False):
    if wide:
        return _build_wide_fixture(path)
    from tests.test_all import RealForwardTests

    helper = RealForwardTests("test_real_forward_local_layers_stream_tokens")
    return helper._write_real_gguf(path)


def _build_wide_fixture(path: Path):
    """TEST-05: hidden=64 вариант фикстуры (как в tools/compare_llama.py).

    Сидированные веса детерминированы между процессами: координатор и оба
    узла строят одинаковый файл из одного seed.
    """
    import random
    import struct

    from torr_ai.core.models import LayerInfo
    from torr_ai.storage.cache import gguf_data_offset

    hidden, ff, blocks = 64, 128, 2
    tokens = ["<unk>", "<s>", "</s>", "▁hi", "hi", "▁bye", "bye", "▁ok", "ok"]
    token_types = [2, 3, 3, 1, 1, 1, 1, 1, 1]
    scores = [-10.0, 0.0, 0.0, 6.0, 5.0, 6.0, 5.0, 6.0, 5.0]
    rng = random.Random(1234)

    def mat(rows: int, cols: int, scale: float = 0.5):
        return [[round(rng.gauss(0.0, scale), 4) for _ in range(cols)] for _ in range(rows)]

    def norm_vec(count: int):
        return [round(1.0 + rng.gauss(0.0, 0.1), 4) for _ in range(count)]

    specs: list[tuple[str, tuple[int, ...], list[float]]] = []

    def add_matrix(name: str, hf: list[list[float]]) -> None:
        rows = len(hf)
        cols = len(hf[0]) if rows else 0
        specs.append((name, (cols, rows), [hf[o][i] for o in range(rows) for i in range(cols)]))

    def add_vector(name: str, values: list[float]) -> None:
        specs.append((name, (len(values),), list(values)))

    embedding = mat(len(tokens), hidden, 0.7)
    # TEST-05: токены 3/4 («▁hi»/«hi») — почти базисные векторы, блоки ниже
    # около-тождественны (малый масштаб): greedy-цикл детерминированно
    # даёт «hi» за «hi», а не случайный EOS на первом шаге.
    for token_index in (3, 4):
        embedding[token_index] = [0.0] * hidden
        embedding[token_index][0] = 1.0
        embedding[token_index][1] = 0.03
    add_matrix("token_embd.weight", embedding)
    layer_sizes: dict[int, int] = {0: len(tokens) * hidden * 4}
    for blk in range(blocks):
        prefix = f"blk.{blk}."
        group = [
            ("attn_norm.weight", norm_vec(hidden), False),
            ("attn_q.weight", mat(hidden, hidden, 0.08), True),
            ("attn_k.weight", mat(hidden, hidden, 0.08), True),
            ("attn_v.weight", mat(hidden, hidden, 0.08), True),
            ("attn_output.weight", mat(hidden, hidden, 0.08), True),
            ("ffn_norm.weight", norm_vec(hidden), False),
            ("ffn_gate.weight", mat(ff, hidden, 0.08), True),
            ("ffn_up.weight", mat(ff, hidden, 0.08), True),
            ("ffn_down.weight", mat(hidden, ff, 0.08), True),
        ]
        layer_sizes[blk + 1] = 0
        for suffix, value, is_matrix in group:
            if is_matrix:
                add_matrix(prefix + suffix, value)
                layer_sizes[blk + 1] += len(value) * len(value[0]) * 4
            else:
                add_vector(prefix + suffix, value)
                layer_sizes[blk + 1] += len(value) * 4
    add_vector("output_norm.weight", norm_vec(hidden))
    output = mat(len(tokens), hidden)
    for row in output:
        for col in range(hidden):
            row[col] = 0.0
    output[4][0] = 5.0  # «hi» — единственный кандидат с положительным логитом
    add_matrix("output.weight", output)
    layer_sizes[3] = len(tokens) * hidden * 4

    def w_string(value: str) -> bytes:
        enc = value.encode("utf-8")
        return struct.pack("<Q", len(enc)) + enc

    def kv_string(key: str, value: str) -> bytes:
        return w_string(key) + struct.pack("<I", 8) + w_string(value)

    def kv_uint(key: str, value: int) -> bytes:
        return w_string(key) + struct.pack("<I", 4) + struct.pack("<I", value)

    def kv_float(key: str, value: float) -> bytes:
        return w_string(key) + struct.pack("<I", 6) + struct.pack("<f", value)

    def kv_bool(key: str, value: bool) -> bytes:
        return w_string(key) + struct.pack("<I", 7) + struct.pack("<B", 1 if value else 0)

    def kv_str_array(key: str, values: list[str]) -> bytes:
        out = w_string(key) + struct.pack("<I", 9) + struct.pack("<I", 8) + struct.pack("<Q", len(values))
        for item in values:
            out += w_string(item)
        return out

    def kv_float_array(key: str, values: list[float]) -> bytes:
        out = w_string(key) + struct.pack("<I", 9) + struct.pack("<I", 6) + struct.pack("<Q", len(values))
        for item in values:
            out += struct.pack("<f", item)
        return out

    def kv_int_array(key: str, values: list[int]) -> bytes:
        out = w_string(key) + struct.pack("<I", 9) + struct.pack("<I", 5) + struct.pack("<Q", len(values))
        for item in values:
            out += struct.pack("<i", item)
        return out

    entries = [
        kv_string("general.architecture", "llama"),
        kv_string("general.name", "torrai-wide-dist07"),
        kv_uint("llama.context_length", 128),
        kv_uint("llama.embedding_length", hidden),
        kv_uint("llama.block_count", blocks),
        kv_uint("llama.feed_forward_length", ff),
        kv_uint("llama.attention.head_count", 1),
        kv_uint("llama.attention.head_count_kv", 1),
        kv_float("llama.attention.layer_norm_rms_epsilon", 1e-5),
        kv_float("llama.rope.freq_base", 10000.0),
        kv_string("tokenizer.ggml.model", "llama"),
        kv_str_array("tokenizer.ggml.tokens", tokens),
        kv_float_array("tokenizer.ggml.scores", scores),
        kv_int_array("tokenizer.ggml.token_type", token_types),
        kv_uint("tokenizer.ggml.bos_token_id", 1),
        kv_uint("tokenizer.ggml.eos_token_id", 2),
        kv_uint("tokenizer.ggml.unknown_token_id", 0),
        kv_bool("tokenizer.ggml.add_bos_token", True),
    ]
    header = bytearray(b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", len(specs), len(entries)))
    for entry in entries:
        header.extend(entry)
    data = bytearray()
    offsets: dict[str, int] = {}
    for name, _dims, values in specs:
        while len(data) % 32:
            data.extend(b"\0")
        offsets[name] = len(data)
        data.extend(struct.pack(f"<{len(values)}f", *values))
    for name, dims, _values in specs:
        enc = name.encode()
        header.extend(struct.pack("<Q", len(enc)) + enc)
        header.extend(struct.pack("<I", len(dims)))
        for dim in dims:
            header.extend(struct.pack("<Q", dim))
        header.extend(struct.pack("<I", 0) + struct.pack("<Q", offsets[name]))
    header.extend(b"\0" * (gguf_data_offset(len(header)) - len(header)))
    path.write_bytes(bytes(header) + bytes(data))
    return [
        LayerInfo(0, "token_embd.weight", layer_sizes[0], 0, 0),
        LayerInfo(1, "blk.0.attn_q.weight", layer_sizes[1], 0, 0),
        LayerInfo(2, "blk.1.attn_q.weight", layer_sizes[2], 0, 0),
        LayerInfo(3, "output.weight", layer_sizes[3], 0, 0),
    ]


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


def serve_node(gguf_path: str, secret: str, name: str, wide: bool = False) -> int:
    """Дочерний процесс: LayerNodeServer на эфемерном порту, READY в stdout."""
    from torr_ai.core.models import Settings
    from torr_ai.inference.node import LayerNodeServer, LayerSource

    path = Path(gguf_path)
    layers = _fixture(path, wide=wide)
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
    def __init__(self, gguf_path: Path, name: str, wide: bool = False) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        args = [sys.executable, str(Path(__file__).resolve()), "--serve-node",
                str(gguf_path), SECRET, name]
        if wide:
            args.append("--wide")
        self.proc = subprocess.Popen(
            args,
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


def main(wide: bool = False) -> int:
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
        layers = _fixture(coord_path, wide=wide)
        all_indexes = [layer.index for layer in layers]
        blk_indexes = [layer.index for layer in layers if str(layer.name).startswith("blk.")]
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
                local_layers=[i for i in all_indexes if i not in blk_indexes],
                remote_layers=list(blk_indexes),
                estimated_rtt_ms=0.0,
                remote_node=lambda index, addr=address: addr,
            )

        node_a = NodeProcess(tmp_path / "node-a.gguf", "node-a", wide=wide)
        node_b = NodeProcess(tmp_path / "node-b.gguf", "node-b", wide=wide)
        addr_a, addr_b = node_a.address, node_b.address
        print(f"node-a: {addr_a}\nnode-b: {addr_b}")
        try:
            baseline, _chunks, base_s = generate(
                SimpleNamespace(
                    entry_id=RELEASE, local_layers=list(all_indexes), remote_layers=[],
                    estimated_rtt_ms=0.0, remote_node=lambda index: "",
                )
            )
            check(
                "local baseline",
                baseline == "hihihi" if not wide else bool(baseline.strip()),
                repr(baseline),
            )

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
                PeerInfo(addr_a, layers=list(all_indexes), latency_ms=1.0),
                PeerInfo(addr_b, layers=list(all_indexes), latency_ms=5.0),
            ]
            probe_index = blk_indexes[0]
            initial = orch.plan_route(entry, peers)
            check("initial route picks primary", initial.remote_node(probe_index) == addr_a,
                  str(initial.remote_nodes))
            rebuilt = orch.reroute(entry, peers, initial, failed_nodes={addr_a})
            check("reroute ready and targets backup",
                  rebuilt.ready and rebuilt.remote_node(probe_index) == addr_b,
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
                "wide": wide,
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
        raise SystemExit(
            serve_node(sys.argv[2], sys.argv[3], sys.argv[4], wide="--wide" in sys.argv[5:])
        )
    raise SystemExit(main(wide="--wide" in sys.argv[1:]))
