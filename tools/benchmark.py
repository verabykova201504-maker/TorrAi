"""OPS-05/DIST-10 🧪: локальные ориентировочные бенчмарки на синтетической фикстуре.

Замеряет на текущей машине:
- импорт локального .gguf (хеши + сборка манифеста/торрента);
- реальный forward ядра (токены/с на tiny-модели);
- RPC round-trip к локальному LayerNodeServer (RTT, мс).

Это НЕ сравнительные цифры с llama.cpp: фикстура синтетическая, веса
поддельные. Скрипт только печатает результаты и пишет JSON рядом
(``benchmark.json`` в корне data_dir по умолчанию — текущая папка).
Запуск: ``python tools/benchmark.py [--json PATH]``
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.test_all import UrlImportTests, write_tiny_gguf  # noqa: E402

from torr_ai.app.service import ApplicationService  # noqa: E402
from torr_ai.core.models import Settings  # noqa: E402


def benchmark_import(tmp: str) -> dict:
    source = Path(tmp) / "tiny.gguf"
    write_tiny_gguf(source)
    service = UrlImportTests._service(tmp)
    started = time.perf_counter()
    try:
        entry = service.import_model(str(source), name="Bench", piece_mb=1, layers=4)
        elapsed = time.perf_counter() - started
        return {
            "elapsed_s": round(elapsed, 3),
            "bytes": entry.manifest.total_size,
            "status": entry.status.value,
            "mb_per_s": round(entry.manifest.total_size / 1024 / 1024 / max(elapsed, 1e-9), 2),
        }
    finally:
        service.store.close()


def benchmark_forward(tmp: str) -> dict:
    from tests.test_all import RealForwardTests

    helper = RealForwardTests("test_real_forward_local_layers_stream_tokens")
    path = Path(tmp) / "real.gguf"
    layers = helper._write_real_gguf(path)
    from types import SimpleNamespace

    from torr_ai.core.models import ChatParams
    from torr_ai.inference.adapters import DistributedAdapter

    plan = SimpleNamespace(
        entry_id="bench/forward",
        local_layers=[0, 1, 2],
        remote_layers=[],
        estimated_rtt_ms=0.0,
        remote_node=lambda index: "",
    )
    adapter = DistributedAdapter(
        None, model_path_resolver=lambda release_id: (str(path), layers)
    )
    params = ChatParams(max_tokens=16, temperature=0.0, seed=0, system_prompt="")
    started = time.perf_counter()
    chunks = list(
        adapter.stream(
            "hi",
            params,
            Settings(demo_tokens_per_sec=1000.0),
            threading.Event(),
            [],
            plan=plan,
        )
    )
    elapsed = time.perf_counter() - started
    stats = chunks[-1].stats if chunks else None
    return {
        "elapsed_s": round(elapsed, 3),
        "tokens": int(stats.tokens) if stats else 0,
        "demo": bool(stats and stats.demo),
    }


def benchmark_rpc(tmp: str) -> dict:
    from tests.test_all import small_manifest
    from torr_ai.inference.node import LayerNodeServer, LayerSource, RemoteLayerClient
    from torr_ai.trust.signing import Signer

    settings = Settings(mesh_secret="bench-rpc-secret")
    manifest = small_manifest(Signer(Path(tmp) / "key.key"))
    node = LayerNodeServer(settings, "bench-node", {manifest.release_id: LayerSource(manifest)})
    address = node.start(port=0)
    client = RemoteLayerClient(settings)
    latencies: list[float] = []
    try:
        for _ in range(5):
            started = time.perf_counter()
            client.forward_state(address, manifest.release_id, 0, [0.1, 0.2, 0.3], window=4)
            latencies.append((time.perf_counter() - started) * 1000.0)
    finally:
        node.stop()
    return {
        "rtt_ms_median": round(sorted(latencies)[len(latencies) // 2], 2),
        "rtt_ms_min": round(min(latencies), 2),
        "rtt_ms_max": round(max(latencies), 2),
        "samples": len(latencies),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="TorrAi local benchmarks (synthetic fixture)")
    parser.add_argument("--json", default="", help="куда записать JSON с результатами")
    args = parser.parse_args()

    results: dict[str, object] = {"kind": "torrai-benchmark-synthetic", "results": {}}
    with tempfile.TemporaryDirectory() as tmp:
        results["results"]["import"] = benchmark_import(tmp)
        results["results"]["forward"] = benchmark_forward(tmp)
        results["results"]["rpc"] = benchmark_rpc(tmp)

    print(json.dumps(results, ensure_ascii=False, indent=2))
    if args.json:
        Path(args.json).write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
