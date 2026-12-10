"""DIST-07: сверка forward TorrAi с настоящим бинарём llama.cpp.

Собирает маленькую GGUF-фикстуру архитектуры llama (2 блока, feed_forward=8 при
hidden=4, сидированные веса) в настоящем GGUF-layout, прогоняет жадную генерацию
через llama-server и через ядро TorrAi и сравнивает токены по id, а также
вероятности первого шага. Бинаря llama.cpp в CI нет — это ручной шаг:

    python tools/compare_llama.py --llama-dir C:\\llama-cpp

Код выхода 0 — токены совпали; 1 — расхождение или нет бинаря.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

HIDDEN = 4
FF = 8
BLOCKS = 2
TOKENS = ["<unk>", "<s>", "</s>", "▁hi", "hi", "▁bye", "bye", "▁ok", "ok"]
TOKEN_TYPES = [2, 3, 3, 1, 1, 1, 1, 1, 1]
SCORES = [-10.0, 0.0, 0.0, 6.0, 5.0, 6.0, 5.0, 6.0, 5.0]
VOCAB = len(TOKENS)
BOS, EOS = 1, 2
PROMPT = "hi"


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
    for value in values:
        out += w_string(value)
    return out


def kv_float_array(key: str, values: list[float]) -> bytes:
    out = w_string(key) + struct.pack("<I", 9) + struct.pack("<I", 6) + struct.pack("<Q", len(values))
    for value in values:
        out += struct.pack("<f", value)
    return out


def kv_int_array(key: str, values: list[int]) -> bytes:
    out = w_string(key) + struct.pack("<I", 9) + struct.pack("<I", 5) + struct.pack("<Q", len(values))
    for value in values:
        out += struct.pack("<i", value)
    return out


def build_fixture(path: Path, seed: int = 1234) -> None:
    """GGUF-фикстура в настоящем layout: dims перевёрнуты, данные контигуативны по ne0."""
    from torr_ai.storage.cache import gguf_data_offset

    rng = random.Random(seed)

    def mat(rows: int, cols: int, scale: float = 0.5) -> list[list[float]]:
        return [[round(rng.gauss(0.0, scale), 4) for _ in range(cols)] for _ in range(rows)]

    def norm_vec(n: int) -> list[float]:
        return [round(1.0 + rng.gauss(0.0, 0.1), 4) for _ in range(n)]

    specs: list[tuple[str, tuple[int, ...], list[float]]] = []

    def add_matrix(name: str, hf: list[list[float]]) -> None:
        rows = len(hf)
        cols = len(hf[0]) if rows else 0
        flat = [hf[o][i] for o in range(rows) for i in range(cols)]
        specs.append((name, (cols, rows), flat))

    def add_vector(name: str, values: list[float]) -> None:
        specs.append((name, (len(values),), list(values)))

    add_matrix("token_embd.weight", mat(VOCAB, HIDDEN, 0.7))
    for blk in range(BLOCKS):
        prefix = f"blk.{blk}."
        add_vector(prefix + "attn_norm.weight", norm_vec(HIDDEN))
        add_matrix(prefix + "attn_q.weight", mat(HIDDEN, HIDDEN))
        add_matrix(prefix + "attn_k.weight", mat(HIDDEN, HIDDEN))
        add_matrix(prefix + "attn_v.weight", mat(HIDDEN, HIDDEN))
        add_matrix(prefix + "attn_output.weight", mat(HIDDEN, HIDDEN))
        add_vector(prefix + "ffn_norm.weight", norm_vec(HIDDEN))
        add_matrix(prefix + "ffn_gate.weight", mat(FF, HIDDEN))
        add_matrix(prefix + "ffn_up.weight", mat(FF, HIDDEN))
        add_matrix(prefix + "ffn_down.weight", mat(HIDDEN, FF))
    add_vector("output_norm.weight", norm_vec(HIDDEN))
    add_matrix("output.weight", mat(VOCAB, HIDDEN))

    entries = [
        kv_string("general.architecture", "llama"),
        kv_string("general.name", "torrai-tiny-dist07"),
        kv_uint("llama.context_length", 128),
        kv_uint("llama.embedding_length", HIDDEN),
        kv_uint("llama.block_count", BLOCKS),
        kv_uint("llama.feed_forward_length", FF),
        kv_uint("llama.attention.head_count", 1),
        kv_uint("llama.attention.head_count_kv", 1),
        kv_float("llama.attention.layer_norm_rms_epsilon", 1e-5),
        kv_float("llama.rope.freq_base", 10000.0),
        kv_string("tokenizer.ggml.model", "llama"),
        kv_str_array("tokenizer.ggml.tokens", TOKENS),
        kv_float_array("tokenizer.ggml.scores", SCORES),
        kv_int_array("tokenizer.ggml.token_type", TOKEN_TYPES),
        kv_uint("tokenizer.ggml.bos_token_id", BOS),
        kv_uint("tokenizer.ggml.eos_token_id", EOS),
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


def find_llama_binary(name: str, llama_dir: str | None) -> str | None:
    exe = name if os.name != "nt" else name + ".exe"
    if llama_dir:
        candidate = Path(llama_dir) / exe
        if candidate.is_file():
            return str(candidate)
    found = shutil.which(name) or shutil.which(exe)
    if found:
        return found
    env_dir = os.environ.get("TORRAI_LLAMA_DIR")
    if env_dir:
        candidate = Path(env_dir) / exe
        if candidate.is_file():
            return str(candidate)
    return None


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def llama_tokenize(tokenize_exe: str, model: Path, prompt: str) -> list[int]:
    proc = subprocess.run(
        [tokenize_exe, "-m", str(model), "-p", prompt, "--ids"],
        capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"llama-tokenize failed: {proc.stderr[-800:]}")
    line = proc.stdout.strip().splitlines()[-1].strip()
    return [int(value) for value in eval(line)]  # noqa: S307 - вывод локального бинаря


def llama_generate(server_exe: str, model: Path, prompt: str, steps: int) -> tuple[list[int], list[float]]:
    port = free_port()
    server = subprocess.Popen(
        [server_exe, "-m", str(model), "--port", str(port), "--host", "127.0.0.1", "-c", "128"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(60):
            time.sleep(0.5)
            try:
                with urllib.request.urlopen(base + "/health", timeout=2) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                continue
        else:
            raise RuntimeError("llama-server did not become healthy")
        body = json.dumps({
            "prompt": prompt,
            "n_predict": steps,
            "temperature": 0,
            "logprobs": VOCAB,
            "cache_prompt": False,
            "ignore_eos": True,
        }).encode()
        request = urllib.request.Request(
            base + "/completions", data=body, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=180) as resp:
            payload = json.loads(resp.read())
        probabilities = payload["completion_probabilities"]
        generated = [int(item["id"]) for item in probabilities]
        first_probs = [0.0] * VOCAB
        for item in probabilities[0]["top_logprobs"]:
            first_probs[int(item["id"])] = math.exp(float(item["logprob"]))
        return generated, first_probs
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except Exception:
            server.kill()


def torrai_generate(model: Path, prompt_ids: list[int], steps: int) -> tuple[list[int], list[float], float]:
    from torr_ai.core.models import LayerInfo
    from torr_ai.inference.gguf import GGUFLayerKernel

    layers = [LayerInfo(0, "token_embd.weight", 1, 0, 0)]
    for blk in range(BLOCKS):
        layers.append(LayerInfo(len(layers), f"blk.{blk}.attn_q.weight", 1, 0, 0))
    layers.append(LayerInfo(len(layers), "output.weight", 1, 0, 0))
    kernel = GGUFLayerKernel(model, layers)
    block_indexes = list(range(1, 1 + BLOCKS))
    try:
        kv = {index: {"k": [], "v": []} for index in block_indexes}
        hidden = None
        for token_id in prompt_ids:
            hidden = kernel.embedding_vector(int(token_id))
            for index in block_indexes:
                hidden, kv[index] = kernel.forward(index, hidden, kv[index], window=32)
        generated: list[int] = []
        first_probs: list[float] = []
        min_margin = math.inf
        for step in range(steps):
            logits = kernel.logits(hidden)
            peak = max(logits)
            exps = [math.exp(value - peak) for value in logits]
            total = sum(exps)
            ranked = sorted(range(len(logits)), key=lambda i: logits[i], reverse=True)
            min_margin = min(min_margin, float(logits[ranked[0]] - logits[ranked[1]]))
            if step == 0:
                first_probs = [value / total for value in exps]
            next_id = ranked[0]
            generated.append(next_id)
            hidden = kernel.embedding_vector(next_id)
            for index in block_indexes:
                hidden, kv[index] = kernel.forward(index, hidden, kv[index], window=32)
        return generated, first_probs, min_margin
    finally:
        kernel.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="DIST-07: TorrAi forward vs llama.cpp binary")
    parser.add_argument("--llama-dir", default=None, help="папка с llama-server/llama-tokenize")
    parser.add_argument("--steps", type=int, default=6)
    parser.add_argument("--seed", type=int, default=1234)
    parser.add_argument("--keep-fixture", default=None, help="путь, куда сохранить фикстуру GGUF")
    args = parser.parse_args()

    server_exe = find_llama_binary("llama-server", args.llama_dir)
    tokenize_exe = find_llama_binary("llama-tokenize", args.llama_dir)
    if not server_exe or not tokenize_exe:
        print("llama.cpp binary not found: pass --llama-dir or set TORRAI_LLAMA_DIR")
        return 1

    with tempfile.TemporaryDirectory() as tmp:
        model = Path(args.keep_fixture) if args.keep_fixture else Path(tmp) / "tiny-dist07.gguf"
        build_fixture(model, seed=args.seed)
        prompt_ids = llama_tokenize(tokenize_exe, model, PROMPT)
        llama_ids, llama_probs = llama_generate(server_exe, model, PROMPT, args.steps)
        torrai_ids, torrai_probs, min_margin = torrai_generate(model, prompt_ids, args.steps)
        max_diff = max(abs(a - b) for a, b in zip(torrai_probs, llama_probs))
        print(f"prompt ids (llama-tokenize): {prompt_ids}")
        print(f"llama.cpp generated ids:     {llama_ids}")
        print(f"TorrAi generated ids:        {torrai_ids}")
        print(f"first-step probs max diff:   {max_diff:.5f}")
        print(f"min greedy margin (logits):  {min_margin:.4f}")
        if torrai_ids == llama_ids:
            print("PASS: token-for-token agreement with llama.cpp")
            return 0
        print("FAIL: token mismatch vs llama.cpp")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
