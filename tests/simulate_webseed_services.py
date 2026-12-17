"""TEST-03 E2E: два сервиса, B докачивает слои через web-seed (HTTP Range).

Сервис A импортирует tiny-GGUF и публикует релиз; файл раздаётся локальным
HTTP-сервером с Range. Сервис B (отдельный data_dir, webseed_urls) качает
все слои через web-seed, файл сходится побайтно, куски и верификация в
порядке, чат отвечает. Запуск:

    python tests/simulate_webseed_services.py

Одна машина/процесс: HTTP ходит по-настоящему, но через 127.0.0.1.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.simulate_process import collect_chat, make_service  # noqa: E402
from tests.test_all import RealForwardTests  # noqa: E402

SECRET = "webseed-services-secret"


class RangeFileHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003 - имя из шаблона http.server
        pass

    def do_GET(self) -> None:
        source: Path = self.server.gguf_path  # type: ignore[attr-defined]
        data = source.read_bytes()
        range_header = self.headers.get("Range", "")
        start, end = 0, len(data) - 1
        status = 200
        if range_header.startswith("bytes="):
            spec = range_header[len("bytes=") :].split(",", 1)[0]
            first, _, last = spec.partition("-")
            start = int(first or 0)
            end = int(last) if last else len(data) - 1
            status = 206
        body = data[start : end + 1]
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    from torr_ai.core.models import Manifest

    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        print(f"[{'OK' if condition else 'FAIL'}] {name}" + (f": {detail}" if detail and not condition else ""))
        if not condition:
            failures.append(name)

    tmp = tempfile.mkdtemp(prefix="torrai-webseed-services-")
    dir_a = str(Path(tmp) / "a")
    dir_b = str(Path(tmp) / "b")
    Path(dir_a).mkdir(parents=True)
    Path(dir_b).mkdir(parents=True)
    service_a = make_service(dir_a, inference_mode="distributed", mesh_secret=SECRET, layer_node_tls=False)
    service_b = None
    httpd = None
    started = time.perf_counter()
    try:
        gguf_path = Path(dir_a) / "tiny.gguf"
        helper = RealForwardTests("test_real_forward_local_layers_stream_tokens")
        helper._write_real_gguf(gguf_path)

        entry_a = service_a.import_model(str(gguf_path), name="WebSeed Services", piece_mb=1, layers=3)
        manifest_a = service_a.publish_release(entry_a.id, consent=True)
        check(
            "A published manifest with layer hashes",
            bool(manifest_a.layers) and all(layer.sha256 for layer in manifest_a.layers),
        )

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), RangeFileHandler)
        httpd.gguf_path = gguf_path  # type: ignore[attr-defined]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
        print(f"web-seed base: {base_url}")

        service_b = make_service(
            dir_b,
            inference_mode="distributed",
            mesh_secret=SECRET,
            layer_node_tls=False,
            webseeds_enabled=True,
            webseed_urls=[base_url],
        )
        pinned = list(service_b.settings.pinned_public_keys or [])
        if service_a.signer.public_hex not in pinned:
            pinned.append(service_a.signer.public_hex)
        service_b.settings.pinned_public_keys = pinned

        manifest_b = Manifest.from_dict(manifest_a.to_dict())
        entry_b = service_b.add_torrent(manifest_b)
        fetched = service_b.download_from_webseeds(entry_b, max_layers=99)
        check("B downloaded all layers via web-seed", sorted(fetched) == [l.index for l in manifest_b.layers], f"fetched={fetched}")
        check(
            "B has all layers ready",
            entry_b.layers_ready == len(manifest_b.layers),
            f"ready={entry_b.layers_ready}/{len(manifest_b.layers)}",
        )

        target_b = Path(entry_b.path) / manifest_b.files[0].path
        assembled = target_b.read_bytes() if target_b.exists() else b""
        original = gguf_path.read_bytes()
        check("B file matches original byte-for-byte", assembled == original, f"{len(assembled)} vs {len(original)} bytes")

        ok, errors = service_b.verify_pieces(entry_b.id)
        check("B verified pieces", ok, str(errors))
        check(
            "B verification refreshed after download (TEST-02)",
            entry_b.verification is not None and entry_b.verification.ok,
            str(entry_b.verification),
        )

        chat_ok, text, _chunks, _session = collect_chat(service_b, entry_b.id, "hi", max_tokens=3)
        check("B answered in chat", chat_ok and bool(text.strip()) and "ошибка" not in text.lower(), text[:160])
    except Exception as exc:
        import traceback

        traceback.print_exc()
        failures.append(f"scenario exception: {exc}")
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        for service in (service_b, service_a):
            if service is not None:
                service.shutdown()
                service.store.close()
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"elapsed: {time.perf_counter() - started:.2f}s")
    if failures:
        print(f"\n{len(failures)} failure(s): {failures}")
        return 1
    print("\nWeb-seed two-service E2E passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
