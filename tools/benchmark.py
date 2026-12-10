"""OPS-05/DIST-10 🧪: локальные ориентировочные бенчмарки.

По умолчанию — синтетическая фикстура (импорт, forward ядра tiny-модели,
RPC RTT); веса поддельные, цифры НЕ сравнительные с llama.cpp.
С ``--model PATH.gguf`` — реальный forward на настоящей модели через
DistributedAdapter (жадная генерация, ``demo=False`` обязателен): время,
токены/с и образец текста; скорость голого Python-ядра на mmap планируется
намного ниже llama.cpp, это честный ориентир локальной машины.
Добавка ``--distributed --remote-start/--remote-count`` (PERF-02) выносит
диапазон блоков на локальный LayerNodeServer по RPC (сессионный KV).

Запуск: ``python tools/benchmark.py [--json PATH] [--model PATH --tokens N]``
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


def benchmark_real_forward(model_path: str, tokens: int = 4, prompt: str = "The capital of France is") -> dict:
    """OPS-05: реальный forward на настоящей GGUF-модели (локально, без RPC)."""
    from types import SimpleNamespace

    from torr_ai.core.models import ChatParams
    from torr_ai.inference.adapters import DistributedAdapter
    from torr_ai.inference.gguf import GgufFile
    from torr_ai.inference.node import clear_layer_kernels
    from torr_ai.storage.cache import parse_gguf_layers

    path = Path(model_path)
    if not path.is_file():
        raise FileNotFoundError(f"модель не найдена: {path}")
    layers = parse_gguf_layers(path, piece_size=4 * 1024 * 1024)
    gguf = GgufFile(path)
    try:
        metadata = gguf.metadata
        info = gguf.embedding_info()
    finally:
        gguf.close()
    plan = SimpleNamespace(
        entry_id="bench/real",
        local_layers=[layer.index for layer in layers],
        remote_layers=[],
        estimated_rtt_ms=0.0,
        remote_node=lambda index: "",
    )
    adapter = DistributedAdapter(
        None, model_path_resolver=lambda release_id: (str(path), layers)
    )
    params = ChatParams(
        max_tokens=max(1, int(tokens)), temperature=0.0, seed=0, system_prompt=""
    )
    started = time.perf_counter()
    try:
        chunks = list(
            adapter.stream(
                prompt,
                params,
                Settings(demo_tokens_per_sec=1000.0),
                threading.Event(),
                [],
                plan=plan,
            )
        )
    finally:
        clear_layer_kernels()
    elapsed = time.perf_counter() - started
    stats = chunks[-1].stats if chunks else None
    generated = int(stats.tokens) if stats else 0
    text = "".join(chunk.text for chunk in chunks if not chunk.done)
    return {
        "elapsed_s": round(elapsed, 3),
        "tokens": generated,
        "tok_per_s": round(generated / max(elapsed, 1e-9), 3) if generated else 0.0,
        "demo": bool(stats and stats.demo),
        "text_sample": text.strip()[:160],
        "prompt": prompt,
        "file_bytes": path.stat().st_size,
        "architecture": str(metadata.get("general.architecture", "")),
        "block_count": metadata.get(f"{metadata.get('general.architecture', 'llama')}.block_count"),
        "embedding_length": info.get("hidden"),
        "vocab": info.get("vocab"),
        "layers": len(layers),
    }


def benchmark_distributed_forward(
    model_path: str,
    tokens: int = 4,
    prompt: str = "The capital of France is",
    remote_start: int = 10,
    remote_count: int = 15,
) -> dict:
    """PERF-02: реальный forward с RPC-диапазоном блоков на локальный узел."""
    from types import SimpleNamespace

    from torr_ai.core.models import ChatParams, FileInfo, Manifest
    from torr_ai.inference.adapters import DistributedAdapter
    from torr_ai.inference.node import (
        LayerNodeServer,
        LayerSource,
        RemoteLayerClient,
        clear_layer_kernels,
    )
    from torr_ai.storage.cache import parse_gguf_layers

    path = Path(model_path)
    if not path.is_file():
        raise FileNotFoundError(f"модель не найдена: {path}")
    layers = parse_gguf_layers(path, piece_size=4 * 1024 * 1024)
    block_indexes = sorted(
        layer.index for layer in layers if str(layer.name).startswith("blk.")
    )
    remote = block_indexes[int(remote_start) : int(remote_start) + int(remote_count)]
    if not remote:
        raise ValueError("пустой диапазон удалённых блоков (remote-start/remote-count)")
    size = path.stat().st_size
    manifest = Manifest(
        release_id="bench/distributed",
        name="distributed-bench",
        total_size=size,
        piece_size=4 * 1024 * 1024,
        files=[FileInfo("model.gguf", size)],
        layers=layers,
    )
    settings = Settings(mesh_secret="bench-dist-secret", layer_node_tls=False)
    node = LayerNodeServer(settings, "bench-dist-node", {})
    node.add_source(LayerSource(manifest, str(path)))
    address = node.start(port=0)
    try:
        adapter = DistributedAdapter(
            RemoteLayerClient(settings),
            model_path_resolver=lambda release_id: (str(path), layers),
        )
        plan = SimpleNamespace(
            entry_id=manifest.release_id,
            local_layers=[layer.index for layer in layers if layer.index not in remote],
            remote_layers=list(remote),
            estimated_rtt_ms=0.0,
            remote_node=lambda index, addr=address: addr,
        )
        params = ChatParams(
            max_tokens=max(1, int(tokens)), temperature=0.0, seed=0, system_prompt=""
        )
        started = time.perf_counter()
        chunks = list(
            adapter.stream(
                prompt,
                params,
                Settings(demo_tokens_per_sec=1000.0),
                threading.Event(),
                [],
                plan=plan,
            )
        )
        elapsed = time.perf_counter() - started
    finally:
        node.stop()
        clear_layer_kernels()
    stats = chunks[-1].stats if chunks else None
    generated = int(stats.tokens) if stats else 0
    text = "".join(
        chunk.text for chunk in chunks if not chunk.done and not getattr(chunk, "error", False)
    )
    errors = sum(1 for chunk in chunks if getattr(chunk, "error", False))
    return {
        "elapsed_s": round(elapsed, 3),
        "tokens": generated,
        "tok_per_s": round(generated / max(elapsed, 1e-9), 3) if generated else 0.0,
        "generation_tok_per_s": round(float(stats.tokens_per_sec), 3) if stats else 0.0,
        "demo": bool(stats and stats.demo),
        "errors": errors,
        "text_sample": text.strip()[:160],
        "prompt": prompt,
        "remote_layers": list(remote),
        "remote_count": len(remote),
        "file_bytes": size,
        "layers": len(layers),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="TorrAi local benchmarks (synthetic fixture)")
    parser.add_argument("--json", default="", help="куда записать JSON с результатами")
    parser.add_argument("--model", default="", help="реальная GGUF-модель для forward-замера")
    parser.add_argument("--tokens", type=int, default=4, help="токенов жадной генерации (режим --model)")
    parser.add_argument("--prompt", default="The capital of France is", help="промпт (режим --model)")
    parser.add_argument("--distributed", action="store_true", help="RPC-диапазон блоков на локальный узел (режим --model)")
    parser.add_argument("--remote-start", type=int, default=10, help="первый удалённый блок в списке blk.* (режим --distributed)")
    parser.add_argument("--remote-count", type=int, default=15, help="сколько блоков вынести на узел (режим --distributed)")
    args = parser.parse_args()

    if args.model and args.distributed:
        results: dict[str, object] = {
            "kind": "torrai-benchmark-distributed",
            "results": {
                "forward_distributed": benchmark_distributed_forward(
                    args.model,
                    args.tokens,
                    args.prompt,
                    remote_start=args.remote_start,
                    remote_count=args.remote_count,
                )
            },
        }
        print(json.dumps(results, ensure_ascii=False, indent=2))
        if args.json:
            Path(args.json).write_text(
                json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        return 0

    if args.model:
        results = {
            "kind": "torrai-benchmark-real",
            "results": {"forward_real": benchmark_real_forward(args.model, args.tokens, args.prompt)},
        }
        print(json.dumps(results, ensure_ascii=False, indent=2))
        if args.json:
            Path(args.json).write_text(
                json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        return 0

    results = {"kind": "torrai-benchmark-synthetic", "results": {}}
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
