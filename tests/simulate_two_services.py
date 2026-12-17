"""TEST-01 E2E: два сервиса (A импортирует/публикует, B докачивает и чатится).

Один процесс, два ApplicationService с отдельными data_dir: A импортирует
tiny-GGUF, LayerNodeServer публикует слои в общую FakeDhtSession, B качает
слои через DHT, сверяет куски и отвечает в чате. Запуск:

    python tests/simulate_two_services.py

Честная оговорка: это одна машина и один процесс; две физические машины и
настоящий libtorrent-пиринг здесь не проверяются.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.simulate_process import collect_chat, make_service  # noqa: E402
from tests.test_all import RealForwardTests  # noqa: E402

SECRET = "two-services-secret"


def main() -> int:
    from torr_ai.core.events import EventBus
    from torr_ai.core.models import Manifest, Settings
    from torr_ai.inference.node import LayerNodeServer, LayerSource, RemoteLayerClient
    from torr_ai.swarm.bep19 import torrent_summary
    from torr_ai.swarm.dht import DhtLayerDiscovery, FakeDhtSession
    from torr_ai.swarm.discovery import LayerDiscovery

    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        print(f"[{'OK' if condition else 'FAIL'}] {name}" + (f": {detail}" if detail and not condition else ""))
        if not condition:
            failures.append(name)

    tmp = tempfile.mkdtemp(prefix="torrai-two-services-")
    dir_a = str(Path(tmp) / "a")
    dir_b = str(Path(tmp) / "b")
    Path(dir_a).mkdir(parents=True)
    Path(dir_b).mkdir(parents=True)
    service_a = make_service(dir_a, inference_mode="distributed", mesh_secret=SECRET, layer_node_tls=False)
    service_b = None
    server = None
    started = time.perf_counter()
    try:
        gguf_path = Path(dir_a) / "tiny.gguf"
        helper = RealForwardTests("test_real_forward_local_layers_stream_tokens")
        helper._write_real_gguf(gguf_path)

        entry_a = service_a.import_model(str(gguf_path), name="Two Services", piece_mb=1, layers=3)
        check("A imported local GGUF", entry_a.id == entry_a.manifest.release_id and entry_a.manifest.layers, entry_a.id)

        # Публикация дополняет подписанный манифест SHA-256 файлов/слоёв —
        # без неё сеть не примет слои (R1), что и показал первый прогон.
        manifest_a = service_a.publish_release(entry_a.id, consent=True)
        check(
            "A published manifest with layer hashes",
            bool(manifest_a.layers) and all(layer.sha256 for layer in manifest_a.layers),
            str([layer.sha256[:8] for layer in manifest_a.layers]),
        )

        torrent_file = service_a.storage.torrent_path(entry_a.id)
        summary = torrent_summary(torrent_file.read_bytes()) if torrent_file.exists() else None
        check(
            "A built a valid .torrent",
            summary is not None and summary.infohash == manifest_a.infohash,
            str(torrent_file),
        )

        server_settings = Settings(mesh_secret=SECRET, layer_node_tls=False, data_dir=dir_a)
        server = LayerNodeServer(
            server_settings,
            "alice",
            {manifest_a.release_id: LayerSource(manifest_a, str(gguf_path))},
        )
        node_address = server.start(port=0)
        session = FakeDhtSession()
        publisher = DhtLayerDiscovery(
            Settings(mesh_secret=SECRET, layer_node_tls=False),
            LayerDiscovery(
                Settings(mesh_secret=SECRET, layer_node_tls=False),
                node_id="alice",
                external_host="127.0.0.1",
            ),
            EventBus(),
            session=session,
        )
        publisher.publish(
            manifest_a.release_id,
            [layer.index for layer in manifest_a.layers],
            server.server.server_address[1],
            tls=False,
            immediate=True,
        )
        check("A published layers to DHT", True)

        service_b = make_service(
            dir_b,
            inference_mode="distributed",
            mesh_secret=SECRET,
            layer_node_tls=False,
            layer_node_dht=True,
        )
        service_b.dht.set_session(session)
        service_b.dht.refresh_keys()
        # B доверяет подписи A только после явного пина её публичного ключа.
        pinned = list(service_b.settings.pinned_public_keys or [])
        if service_a.signer.public_hex not in pinned:
            pinned.append(service_a.signer.public_hex)
        service_b.settings.pinned_public_keys = pinned
        service_b.remote_layers = RemoteLayerClient(
            service_b.settings, service_b.ledger, observer_key=service_b.observer_key
        )
        manifest_b = Manifest.from_dict(manifest_a.to_dict())
        entry_b = service_b.add_torrent(manifest_b)
        fetched = service_b.download_from_dht(entry_b, max_layers=99, refresh=True)
        check("B downloaded layers via DHT", bool(fetched), f"fetched={fetched}")
        check(
            "B has all layers ready",
            entry_b.layers_ready == len(manifest_b.layers),
            f"ready={entry_b.layers_ready}/{len(manifest_b.layers)} fetched={fetched}",
        )

        target_b = Path(entry_b.path) / manifest_b.files[0].path
        assembled = target_b.read_bytes() if target_b.exists() else b""
        original = gguf_path.read_bytes()
        first_diff = next(
            (i for i, (x, y) in enumerate(zip(assembled, original)) if x != y), None
        )
        print(
            f"B file: {len(assembled)} bytes (original {len(original)}), "
            f"first diff at {first_diff}"
        )

        ok, errors = service_b.verify_pieces(entry_b.id)
        check("B verified pieces", ok, str(errors))
        print(
            f"B entry after download: status={entry_b.status} "
            f"verification={entry_b.verification}"
        )
        check(
            "B verification refreshed after download (TEST-02)",
            entry_b.verification is not None and entry_b.verification.ok,
            str(entry_b.verification),
        )

        chat_ok, text, _chunks, _session = collect_chat(service_b, entry_b.id, "hi", max_tokens=3)
        check("B answered in chat", chat_ok and bool(text.strip()) and "ошибка" not in text.lower(), text[:160])
    except Exception as exc:  # сценарий падает целиком, но с понятным маркером
        import traceback

        traceback.print_exc()
        failures.append(f"scenario exception: {exc}")
    finally:
        if server is not None:
            server.stop()
        for service in (service_b, service_a):
            if service is not None:
                service.shutdown()
                service.store.close()
        shutil.rmtree(tmp, ignore_errors=True)

    elapsed = time.perf_counter() - started
    print(f"elapsed: {elapsed:.2f}s")
    if failures:
        print(f"\n{len(failures)} failure(s): {failures}")
        return 1
    print("\nTwo-service E2E passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
