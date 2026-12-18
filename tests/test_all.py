from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import shutil
import struct
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from torr_ai.app.catalog import Catalog
from torr_ai.app.service import ApplicationService
from torr_ai.app.state import StateStore
from torr_ai.core.models import (
    ChatParams,
    ChatSession,
    FileInfo,
    LayerInfo,
    Manifest,
    PeerInfo,
    PieceStatus,
    ModelStatus,
    Settings,
    TorrentEntry,
    VerificationVerdict,
)
from torr_ai.core.paths import UnsafePathError, is_safe_relative, safe_relative_path
from torr_ai.core.pieces import piece_indices
from torr_ai.core.rules import can_run, download_order, quota_ok
from torr_ai.inference import adapters as adapters_module
from torr_ai.inference.planner import build_plan
from torr_ai.storage.cache import StorageManager, build_synthetic_layer_map, parse_gguf_layers
from torr_ai.swarm.backend import SimulatedSwarm
from torr_ai.trust.signing import Signer, hash_file, sign_manifest, verify_manifest, verify_pieces, verify_release


def small_manifest(signer: Signer) -> Manifest:
    manifest = Manifest(
        release_id="test/model-q4",
        name="Тестовая модель",
        total_size=8 * 1024 * 1024,
        piece_size=1024 * 1024,
        files=[FileInfo("model.gguf", 8 * 1024 * 1024)],
        layers=build_synthetic_layer_map(8 * 1024 * 1024, 1024 * 1024, 4),
    )
    return sign_manifest(manifest, signer)


def write_tiny_gguf(
    path: Path,
    metadata: dict[str, int] | None = None,
    with_value: bool = False,
) -> None:
    """F32 GGUF fixture with a complete tiny llama-style block."""
    from torr_ai.storage.cache import gguf_data_offset

    hidden = 4

    def matrix(seed: int) -> list[float]:
        return [round(((row * 3 + col + seed) % 7) / 7.0 - 0.3, 4) for row in range(hidden) for col in range(hidden)]

    specs: list[tuple[str, tuple[int, ...], list[float]]] = [
        ("tok_embeddings.weight", (hidden, hidden), matrix(1)),
        ("blk.0.attn_norm.weight", (hidden,), [round(0.8 + i * 0.1, 4) for i in range(hidden)]),
        ("blk.0.attn_q.weight", (hidden, hidden), matrix(2)),
        ("blk.0.attn_k.weight", (hidden, hidden), matrix(3)),
        ("blk.0.attn_output.weight", (hidden, hidden), matrix(4)),
        ("blk.0.ffn_norm.weight", (hidden,), [round(0.9 - i * 0.05, 4) for i in range(hidden)]),
        ("blk.0.ffn_up.weight", (hidden, hidden), matrix(5)),
        ("blk.0.ffn_down.weight", (hidden, hidden), matrix(6)),
        ("output.weight", (hidden, hidden), matrix(7)),
    ]
    if with_value:
        specs.insert(4, ("blk.0.attn_v.weight", (hidden, hidden), matrix(11)))
    data = bytearray()
    offsets: dict[str, int] = {}
    for name, _, values in specs:
        offsets[name] = len(data)
        data.extend(struct.pack(f"<{len(values)}f", *values))
    metadata = metadata or {}
    header = bytearray(b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", len(specs), len(metadata)))
    for key, value in metadata.items():
        encoded = key.encode("utf-8")
        header.extend(struct.pack("<Q", len(encoded)) + encoded)
        header.extend(struct.pack("<I", 4) + struct.pack("<I", value))
    for name, dims, _ in specs:
        encoded = name.encode("utf-8")
        header.extend(struct.pack("<Q", len(encoded)) + encoded)
        header.extend(struct.pack("<I", len(dims)))
        for dim in dims:
            header.extend(struct.pack("<Q", dim))
        header.extend(struct.pack("<I", 0))  # F32
        header.extend(struct.pack("<Q", offsets[name]))
    data_offset = gguf_data_offset(len(header))
    header.extend(b"\0" * (data_offset - len(header)))
    path.write_bytes(bytes(header) + bytes(data))


def write_single_tensor_gguf(
    path: Path, name: str, dims: tuple[int, ...], dtype: int, raw: bytes
) -> None:
    """GGUF-фикстура с одним тензором в заданном квантованном формате."""
    from torr_ai.storage.cache import gguf_data_offset

    header = bytearray(b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", 1, 0))
    encoded = name.encode("utf-8")
    header.extend(struct.pack("<Q", len(encoded)) + encoded)
    header.extend(struct.pack("<I", len(dims)))
    for dim in dims:
        header.extend(struct.pack("<Q", dim))
    header.extend(struct.pack("<I", dtype))
    header.extend(struct.pack("<Q", 0))
    data_offset = gguf_data_offset(len(header))
    header.extend(b"\0" * (data_offset - len(header)))
    path.write_bytes(bytes(header) + raw)


def write_tiny_kquant_gguf(path: Path, dtype: int) -> None:
    """Маленький llama-блок, где каждый тензор — один K-квантованный блок."""
    from torr_ai.inference.gguf import DT_Q4_K, DT_Q5_K, DT_Q6_K, K_BLOCK_BYTES

    hidden = 4
    names = [
        ("tok_embeddings.weight", (hidden, hidden)),
        ("blk.0.attn_norm.weight", (hidden,)),
        ("blk.0.attn_q.weight", (hidden, hidden)),
        ("blk.0.attn_k.weight", (hidden, hidden)),
        ("blk.0.attn_output.weight", (hidden, hidden)),
        ("blk.0.attn_v.weight", (hidden, hidden)),
        ("blk.0.ffn_norm.weight", (hidden,)),
        ("blk.0.ffn_up.weight", (hidden, hidden)),
        ("blk.0.ffn_gate.weight", (hidden, hidden)),
        ("blk.0.ffn_down.weight", (hidden, hidden)),
        ("output.weight", (hidden, hidden)),
    ]
    block = bytearray(K_BLOCK_BYTES[dtype])
    if dtype in (DT_Q4_K, DT_Q5_K):
        struct.pack_into("<e", block, 0, 0.5)
        struct.pack_into("<e", block, 2, 0.0)
        block[4:16] = bytes([1, 1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 1])
        if dtype == DT_Q4_K:
            block[16:144] = bytes([0x21] * 128)
        else:
            block[16:48] = bytes([0x03] + [0] * 31)
            block[48:176] = bytes([0x01] * 128)
    else:
        if dtype != DT_Q6_K:
            raise ValueError(f"неподдерживаемый K-квант: {dtype}")
        struct.pack_into("<e", block, 208, 0.5)
        block[192:208] = bytes([1] * 16)
        block[0:128] = bytes([0x21] * 128)

    from torr_ai.storage.cache import gguf_data_offset

    size = len(block)
    data = bytes(block) * len(names)
    header = bytearray(b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", len(names), 0))
    for index, (name, dims) in enumerate(names):
        encoded = name.encode("utf-8")
        header.extend(struct.pack("<Q", len(encoded)) + encoded)
        header.extend(struct.pack("<I", len(dims)))
        for dim in dims:
            header.extend(struct.pack("<Q", dim))
        header.extend(struct.pack("<I", dtype))
        header.extend(struct.pack("<Q", index * size))
    data_offset = gguf_data_offset(len(header))
    header.extend(b"\0" * (data_offset - len(header)))
    path.write_bytes(bytes(header) + data)


class TrustTests(unittest.TestCase):
    def test_signature_and_tamper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            verdict = verify_manifest(manifest, [signer.public_hex], signer)
            self.assertTrue(verdict.origin)
            manifest.name = "Подменённая модель"
            verdict = verify_manifest(manifest, [signer.public_hex], signer)
            self.assertFalse(verdict.origin)
            self.assertIn("подпись не совпадает", " ".join(verdict.reasons))

    def test_unknown_key_is_unverified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "k1.key")
            other = Signer(Path(tmp) / "k2.key")
            manifest = small_manifest(signer)
            verdict = verify_manifest(manifest, [other.public_hex], other)
            self.assertEqual(verdict.label, "Unverified")


class RuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.signer = Signer(Path(self.tmp.name) / "key.key")
        self.manifest = small_manifest(self.signer)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def entry(self) -> TorrentEntry:
        from torr_ai.core.models import VerificationVerdict

        entry = TorrentEntry(
            manifest=self.manifest,
            pieces=[PieceStatus.VERIFIED] * 8,
            verification=VerificationVerdict("Verified", self.signer.public_hex[:12], True, True),
        )
        return entry

    def test_can_run_requires_trust(self) -> None:
        entry = self.entry()
        ok, reason = can_run(entry, Settings())
        self.assertTrue(ok, reason)
        entry.verification = None
        ok, reason = can_run(entry, Settings())
        self.assertFalse(ok)
        self.assertIn("R13", reason)

    def test_can_run_requires_critical_layers(self) -> None:
        entry = self.entry()
        entry.pieces[0] = PieceStatus.MISSING
        ok, reason = can_run(entry, Settings())
        self.assertFalse(ok)
        self.assertIn("R8", reason)

    def test_download_order_critical_first_then_rarest(self) -> None:
        layers = self.manifest.layers
        peers = [PeerInfo("a", layers=[0, 1, 2]), PeerInfo("b", layers=[0, 1])]
        order = download_order(layers, peers)
        self.assertEqual(order[:2], [0, 3])  # критический путь: эмбеддинг + output
        self.assertEqual(order[2:], [2, 1])  # затем редкие слои (rarest-first)

    def test_quota(self) -> None:
        ok, reason = quota_ok(Settings(quota_gb=0.001), 10**9, 10**12)
        self.assertFalse(ok)
        self.assertIn("R5", reason)


class SignaturePreservationTests(unittest.TestCase):
    def test_simulated_priority_keeps_manifest_signature(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            entry = TorrentEntry(manifest=manifest, pieces=[PieceStatus.MISSING] * 8)
            swarm = SimulatedSwarm(Settings(data_dir=tmp))
            swarm.add(entry)
            swarm.set_piece_priority(entry.id, [0, 1], 7)
            verdict = verify_manifest(manifest, [signer.public_hex], signer)
            self.assertTrue(verdict.origin, verdict.reasons)

    def test_repair_restores_signed_manifest_from_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            manifest = sign_manifest(small_manifest(service.signer), service.signer)
            service.catalog.save([manifest])
            path = service.storage.reserve(manifest)
            service.store.save_torrent(TorrentEntry(manifest=manifest, path=path))

            tampered = Manifest.from_dict(manifest.to_dict())
            tampered.files[0].priority = 7
            self.assertFalse(service.verify(tampered).ok)

            repaired = service._repair_manifest(tampered)
            self.assertEqual(repaired.signature, manifest.signature)
            self.assertTrue(service.verify(repaired).ok)
            service.store.conn.close()


class StorageTests(unittest.TestCase):
    def test_sparse_reserve_and_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=tmp, quota_gb=1)
            storage = StorageManager(settings)
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            path = storage.reserve(manifest)
            target = Path(path) / manifest.files[0].path
            self.assertEqual(target.stat().st_size, manifest.total_size)
            self.assertTrue(storage.hardlink_view(manifest))

    def test_parse_gguf_layer_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny.gguf"
            data = bytearray()
            data += b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", 2, 1)
            data += struct.pack("<Q", 5) + b"magic" + struct.pack("<I", 4) + struct.pack("<I", 0x67676D66)
            for name, tensor_offset in (("tok_embeddings.weight", 0), ("blk.0.attn.weight", 16)):
                encoded = name.encode()
                data += struct.pack("<Q", len(encoded)) + encoded
                data += (
                    struct.pack("<I", 1)
                    + struct.pack("<Q", 4)
                    + struct.pack("<I", 2)
                    + struct.pack("<Q", tensor_offset)
                )
            data += b"\0" * 32  # данные тензоров: смещения обязаны лежать внутри файла (MODEL-03)
            path.write_bytes(data)
            layers = parse_gguf_layers(path, 1024 * 1024)
            self.assertEqual(len(layers), 2)
            self.assertIn("embeddings", layers[0].name)


class PlannerTests(unittest.TestCase):
    def test_route_groups_contiguous_layers(self) -> None:
        manifest = Manifest(
            release_id="x",
            name="Тест",
            total_size=4 * 1024 * 1024,
            piece_size=1024 * 1024,
            layers=[LayerInfo(i, f"blk.{i}", 1024 * 1024, i, i) for i in range(4)],
        )
        entry = TorrentEntry(
            manifest=manifest,
            pieces=[PieceStatus.VERIFIED, PieceStatus.MISSING, PieceStatus.MISSING, PieceStatus.VERIFIED],
        )
        from torr_ai.core.models import VerificationVerdict

        entry.verification = VerificationVerdict("Verified", "abc", True, True)
        peers = [PeerInfo("192.168.1.5:6881", layers=[1, 2], latency_ms=1.0)]
        plan = build_plan(entry, peers, Settings())
        self.assertEqual(plan.local_layers, [0, 3])
        self.assertEqual(plan.remote_layers, [1, 2])
        self.assertEqual(len(plan.route), 2)
        self.assertTrue(plan.route[0].remote is False)
        self.assertIn("1-2", plan.route[1].layers)

    def test_route_ping_budget_uses_network_ping_not_penalties(self) -> None:
        from torr_ai.core.models import VerificationVerdict

        manifest = Manifest(
            release_id="budget",
            name="Budget",
            total_size=4 * 1024 * 1024,
            piece_size=1024 * 1024,
            layers=[LayerInfo(i, f"blk.{i}", 1024 * 1024, i, i) for i in range(4)],
        )
        entry = TorrentEntry(
            manifest=manifest,
            pieces=[PieceStatus.MISSING] * 4,
            verification=VerificationVerdict("Verified", "abc", True, True),
        )
        busy = PeerInfo(
            "busy:1",
            layers=[0, 1, 2, 3],
            latency_ms=5.0,
            queue_depth=100,
            load=1.0,
        )
        plan = build_plan(
            entry,
            [busy],
            Settings(route_ping_budget_ms=25.0),
        )
        self.assertTrue(plan.ready)
        self.assertAlmostEqual(plan.route_ping_ms, 20.0)
        self.assertGreater(plan.total_cost_ms, 25.0)

        slow = PeerInfo("slow:1", layers=[0, 1, 2, 3], latency_ms=30.0)
        blocked = build_plan(
            entry,
            [slow],
            Settings(route_ping_budget_ms=25.0),
        )
        self.assertFalse(blocked.ready)
        self.assertIn("R10", blocked.reason)


class LayerNodeTests(unittest.TestCase):
    def setUp(self) -> None:
        from torr_ai.inference.node import clear_layer_kernels

        clear_layer_kernels()

    def tearDown(self) -> None:
        from torr_ai.inference.node import clear_layer_kernels

        clear_layer_kernels()

    def test_authenticated_layer_transfer(self) -> None:
        from torr_ai.inference.node import LayerNodeServer, LayerSource, RemoteLayerClient, layer_sha256

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(mesh_secret="test-secret")
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            for layer in manifest.layers:
                layer.sha256 = layer_sha256(manifest.release_id, layer)
            node = LayerNodeServer(settings, "node-A", {manifest.release_id: LayerSource(manifest)})
            address = node.start(port=0)
            client = RemoteLayerClient(settings)
            try:
                info = client.probe(address)
                self.assertEqual(info["node_id"], "node-A")
                self.assertIn(0, info["releases"][manifest.release_id])
                data = client.fetch_layer(address, manifest.release_id, 0, manifest.layers[0].sha256)
                self.assertTrue(data.startswith(b"TORRAI-LAYER-v1"))
                with self.assertRaises(Exception):
                    client.fetch_layer(address, manifest.release_id, 0, "0" * 64)
            finally:
                node.stop()

    def test_layer_rpc_via_lan_ip(self) -> None:
        """TEST-13: probe/fetch по не-loopback LAN-IP (путь двух физических машин)."""
        import socket

        from torr_ai.inference.node import LayerNodeServer, LayerSource, RemoteLayerClient, layer_sha256

        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect(("8.8.8.8", 80))
            lan_ip = sock.getsockname()[0]
            sock.close()
        except OSError:
            try:
                lan_ip = socket.gethostbyname(socket.gethostname())
            except OSError:
                lan_ip = ""
        if not lan_ip or lan_ip.startswith("127."):
            self.skipTest("no non-loopback IPv4 interface")
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(mesh_secret="lan-secret", data_dir=tmp)
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            for layer in manifest.layers:
                layer.sha256 = layer_sha256(manifest.release_id, layer)
            node = LayerNodeServer(
                settings, "node-lan", {manifest.release_id: LayerSource(manifest)}
            )
            node.start(port=0)
            client = RemoteLayerClient(settings)
            try:
                lan_address = f"https://{lan_ip}:{node.server.server_address[1]}"
                info = client.probe(lan_address)
                self.assertEqual(info["node_id"], "node-lan")
                data = client.fetch_layer(
                    lan_address, manifest.release_id, 0, manifest.layers[0].sha256
                )
                self.assertTrue(data.startswith(b"TORRAI-LAYER-v1"))
            finally:
                node.stop()

    def test_forward_tokens_and_bandwidth_units(self) -> None:
        from torr_ai.inference.node import LayerNodeServer, LayerSource, RemoteLayerClient, layer_sha256

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(mesh_secret="tok", data_dir=tmp)
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            for layer in manifest.layers:
                layer.sha256 = layer_sha256(manifest.release_id, layer)
            node = LayerNodeServer(
                settings, "node-tok", {manifest.release_id: LayerSource(manifest)}
            )
            address = node.start(port=0)
            client = RemoteLayerClient(settings)
            try:
                node._served_bytes = 1_000_000
                node._started_at = time.time() - 2.0
                telemetry = node.telemetry()
                self.assertAlmostEqual(telemetry["bandwidth_mbps"], 4.0, delta=0.6)
                client.forward(address, manifest.release_id, 0, [0.1, 0.2])
                self.assertEqual(client.requested_tokens, 1)
                self.assertGreaterEqual(node.telemetry()["served_tokens"], 1)
            finally:
                node.stop()

    def test_tls_pinned_channel(self) -> None:
        from torr_ai.inference.node import LayerNodeServer, LayerSource, NodeUnavailable, RemoteLayerClient
        from torr_ai.inference.tls import derive_certificate

        cert, key, fingerprint = derive_certificate("tls-secret")
        self.assertEqual((cert, key, fingerprint), derive_certificate("tls-secret"))
        self.assertNotEqual(fingerprint, derive_certificate("other-secret")[2])

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(mesh_secret="tls-secret", data_dir=tmp)
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            node = LayerNodeServer(settings, "node-tls", {manifest.release_id: LayerSource(manifest)})
            address = node.start(port=0)
            self.assertTrue(address.startswith("https://"))
            try:
                client = RemoteLayerClient(settings)
                result = client.forward(address, manifest.release_id, 0, [0.1, 0.2])
                self.assertEqual(len(result), 2)

                wrong = RemoteLayerClient(Settings(mesh_secret="other-secret", data_dir=tmp))
                with self.assertRaises(NodeUnavailable):
                    wrong.forward(address, manifest.release_id, 0, [0.1, 0.2])

                import urllib.request

                plain = address.split("://", 1)[1]
                with self.assertRaises(Exception):
                    urllib.request.urlopen(f"http://{plain}/v1/node/info", timeout=3)
            finally:
                node.stop()

            legacy_settings = Settings(mesh_secret="tls-secret", layer_node_tls=False, data_dir=tmp)
            legacy_node = LayerNodeServer(
                legacy_settings, "node-plain", {manifest.release_id: LayerSource(manifest)}
            )
            legacy_address = legacy_node.start(port=0)
            self.assertTrue(legacy_address.startswith("http://"))
            try:
                info = RemoteLayerClient(legacy_settings).probe(legacy_address)
                self.assertEqual(info["node_id"], "node-plain")
            finally:
                legacy_node.stop()

    def test_signed_forward_and_forgery(self) -> None:
        from torr_ai.inference.node import (
            LayerNodeServer,
            LayerSource,
            NodeUnavailable,
            RemoteLayerClient,
            canonical_json,
        )

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(mesh_secret="rpc-secret")
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            node = LayerNodeServer(settings, "node-rpc", {manifest.release_id: LayerSource(manifest)})
            address = node.start(port=0)
            client = RemoteLayerClient(settings)
            try:
                activation = [0.1, -0.2, 0.3, 0.4]
                result = client.forward(address, manifest.release_id, 1, activation)
                self.assertEqual(len(result), len(activation))
                self.assertNotEqual(result, activation)
                self.assertEqual(result, client.forward(address, manifest.release_id, 1, activation))
                with self.assertRaises(NodeUnavailable):
                    client.forward(address, manifest.release_id, 99, activation)

                import urllib.error
                import urllib.request

                forged = canonical_json(
                    {
                        "release": manifest.release_id,
                        "index": 1,
                        "activation": activation,
                        "ts": int(time.time()),
                        "nonce": "forged-nonce",
                    }
                )
                request = urllib.request.Request(
                    f"{node.address}/v1/forward",
                    data=forged,
                    headers={"Content-Type": "application/json", "X-TorrAi-Sig": "0" * 64},
                    method="POST",
                )
                from torr_ai.inference.tls import client_context
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(request, timeout=3, context=client_context(settings.mesh_secret))
                self.assertEqual(ctx.exception.code, 403)
            finally:
                node.stop()

    def test_rpc_kv_state(self) -> None:
        from torr_ai.inference.node import (
            LayerNodeServer,
            LayerSource,
            RemoteLayerClient,
            layer_transform_with_kv,
        )

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(mesh_secret="kv-secret")
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            node = LayerNodeServer(settings, "node-kv", {manifest.release_id: LayerSource(manifest)})
            address = node.start(port=0)
            client = RemoteLayerClient(settings)
            try:
                first, kv1 = client.forward_state(address, manifest.release_id, 0, [0.1, -0.2, 0.3], window=4)
                second, kv2 = client.forward_state(
                    address, manifest.release_id, 0, [0.4, -0.5, 0.6], kv=kv1, window=4
                )
                self.assertEqual(len(kv1), 1)
                self.assertEqual(len(kv2), 2)
                self.assertEqual(kv1[-1], first)
                self.assertEqual(kv2[-1], second)
                self.assertNotEqual(first, second)
                expected, _ = layer_transform_with_kv(
                    manifest.release_id, 0, [0.4, -0.5, 0.6], kv1, 4
                )
                self.assertEqual(second, expected)
                for _ in range(6):
                    _, kv2 = client.forward_state(
                        address, manifest.release_id, 0, [0.1, 0.2, 0.3], kv=kv2, window=4
                    )
                self.assertEqual(len(kv2), 4)
            finally:
                node.stop()

    def test_real_gguf_layer_kernel(self) -> None:
        from torr_ai.inference.gguf import GGUFLayerKernel, GgufFile
        from torr_ai.inference.node import layer_transform_with_kv, register_layer_kernel

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny-f32.gguf"
            write_tiny_gguf(path)
            gguf = GgufFile(path)
            self.assertEqual(gguf.tensor("blk.0.attn_q.weight").shape, (4, 4))
            layers = [
                LayerInfo(0, "tok_embeddings.weight", 64, 0, 0),
                LayerInfo(1, "blk.0.attn_norm.weight", 64, 0, 0),
                LayerInfo(2, "output.weight", 64, 0, 0),
            ]
            kernel = GGUFLayerKernel(path, layers)
            self.assertTrue(kernel.supports(0))
            self.assertTrue(kernel.supports(1))
            self.assertTrue(kernel.supports(2))
            activation = [0.2, -0.1, 0.35, 0.5]
            output, kv = kernel.forward(1, activation, window=4)
            self.assertEqual(len(output), 4)
            self.assertEqual(set(kv), {"k", "v"})
            self.assertEqual(len(kv["k"]), 1)
            self.assertEqual(kv["k"], kv["v"])  # без attn_v.weight K и V связаны
            second, kv2 = kernel.forward(1, [0.4, 0.1, -0.2, 0.3], kv, 4)
            self.assertEqual(len(kv2["k"]), 2)
            self.assertNotEqual(output, second)

            register_layer_kernel("test/real-gguf", kernel)
            real_output, _ = layer_transform_with_kv("test/real-gguf", 1, activation, window=4)
            stub_output, _ = layer_transform_with_kv("test/stub", 1, activation, window=4)
            self.assertEqual(real_output, output)
            self.assertNotEqual(real_output, stub_output)

    def test_gguf_quantized_blocks(self) -> None:
        from torr_ai.inference.gguf import (
            DT_BF16,
            DT_Q4_0,
            DT_Q4_1,
            DT_Q4_K,
            DT_Q5_0,
            DT_Q5_1,
            DT_Q5_K,
            DT_Q6_K,
            DT_Q8_0,
            GgufFile,
        )

        # Идентификаторы типов должны совпадать с ggml.h.
        self.assertEqual((DT_Q8_0, DT_BF16, DT_Q4_K, DT_Q5_K, DT_Q6_K), (8, 30, 12, 13, 14))

        # ggml-layout: младшие нибблы — первая половина блока, старшие — вторая.
        q4_raw = struct.pack("<e", 1.0) + bytes([0x88, 0x99] + [0x88] * 14)
        q4 = GgufFile._dequant_blocks(q4_raw, DT_Q4_0, 32)
        self.assertEqual(q4[:4].tolist(), [0.0, 1.0, 0.0, 0.0])
        self.assertEqual(q4[16:20].tolist(), [0.0, 1.0, 0.0, 0.0])

        q41_raw = struct.pack("<ee", 2.0, 1.0) + bytes([0x21] * 16)
        q41 = GgufFile._dequant_blocks(q41_raw, DT_Q4_1, 32)
        self.assertEqual(float(q41[0]), 3.0)  # младший ниббл 1*2+1
        self.assertEqual(float(q41[16]), 5.0)  # старший ниббл 2*2+1

        # OPS-05: Q5_0 встречается в реальных конверсиях (SmolLM2 Q4_K_M);
        # порядок блока ggml — d, qh[4], qs[16].
        q50_raw = struct.pack("<e", 1.0) + bytes([0x01, 0x00, 0x01, 0x00]) + bytes([0x10] * 16)
        q50 = GgufFile._dequant_blocks(q50_raw, DT_Q5_0, 32)
        self.assertEqual(float(q50[0]), 0.0)  # (0|16)-16 — бит 0 в qh
        self.assertEqual(float(q50[1]), -16.0)  # (0|0)-16
        self.assertEqual(float(q50[16]), 1.0)  # (1|16)-16 — бит 16 в qh
        self.assertEqual(float(q50[17]), -15.0)  # (1|0)-16

        q51_raw = struct.pack("<ee", 2.0, 0.5) + bytes(4) + bytes([0x10] * 16)
        q51 = GgufFile._dequant_blocks(q51_raw, DT_Q5_1, 32)
        self.assertEqual(float(q51[0]), 0.5)
        self.assertEqual(float(q51[16]), 2.5)

        q8_raw = struct.pack("<e", 2.0) + bytes([0, 1, 255, 254] + [0] * 28)
        q8 = GgufFile._dequant_blocks(q8_raw, DT_Q8_0, 32)
        self.assertEqual(q8[:4].tolist(), [0.0, 2.0, -2.0, -4.0])

        scales = bytes([1, 1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 1])
        q4k_raw = struct.pack("<ee", 1.0, 0.0) + scales + bytes([0x10] * 128)
        q4k = GgufFile._dequant_blocks(q4k_raw, DT_Q4_K, 256)
        self.assertEqual(q4k[:4].tolist(), [0.0, 0.0, 0.0, 0.0])
        self.assertEqual(q4k[32:35].tolist(), [1.0, 1.0, 1.0])

        q5k_raw = (
            struct.pack("<ee", 1.0, 0.0)
            + scales
            + bytes([0xFF] + [0] * 31)
            + bytes([0x01] * 128)
        )
        q5k = GgufFile._dequant_blocks(q5k_raw, DT_Q5_K, 256)
        self.assertEqual(q5k[:4].tolist(), [17.0, 1.0, 1.0, 1.0])
        self.assertEqual(q5k[32:35].tolist(), [16.0, 0.0, 0.0])

        q6k_raw = bytes([0x21] + [0] * 127) + bytes(64) + bytes([1] * 16) + struct.pack("<e", 1.0)
        q6k = GgufFile._dequant_blocks(q6k_raw, DT_Q6_K, 256)
        self.assertEqual(q6k[:4].tolist(), [-31.0, -32.0, -32.0, -32.0])
        self.assertEqual(q6k[64], -30.0)
        self.assertEqual(q6k[96], -32.0)
        self.assertEqual(q6k[128], -32.0)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "q4k.gguf"
            write_single_tensor_gguf(path, "blk.0.attn_q.weight", (8, 8), DT_Q4_K, q4k_raw)
            tensor = GgufFile(path).tensor("blk.0.attn_q.weight")
            self.assertEqual(tensor.shape, (8, 8))
            self.assertEqual(tensor[0, 0], 0.0)
            self.assertEqual(tensor[0, 4], 1.0)  # старший полубайт 32-го веса (ggml ne0=8)

    def test_gguf_k_quant_kernel_and_rpc(self) -> None:
        from torr_ai.inference.gguf import DT_Q4_K, DT_Q5_K, DT_Q6_K, GGUFLayerKernel, GgufFile
        from torr_ai.inference.node import LayerNodeServer, LayerSource, RemoteLayerClient, register_layer_kernel

        layers = [
            LayerInfo(0, "tok_embeddings.weight", 64, 0, 0),
            LayerInfo(1, "blk.0.attn_norm.weight", 64, 0, 0),
            LayerInfo(2, "output.weight", 64, 0, 0),
        ]
        activation = [0.2, -0.1, 0.35, 0.5]
        for dtype in (DT_Q4_K, DT_Q5_K, DT_Q6_K):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / f"kquant-{dtype}.gguf"
                write_tiny_kquant_gguf(path, dtype)
                values = GgufFile(path).tensor("blk.0.attn_q.weight")
                self.assertEqual(values.shape, (4, 4))
                self.assertTrue(all(math.isfinite(float(value)) for value in values.flat))

                kernel = GGUFLayerKernel(path, layers)
                self.assertTrue(kernel.supports(1))
                output, kv = kernel.forward(1, activation, window=4)
                self.assertEqual(len(output), 4)
                self.assertTrue(all(math.isfinite(value) for value in output))
                self.assertEqual(set(kv), {"k", "v"})

                release_id = f"test/kquant-{dtype}"
                register_layer_kernel(release_id, kernel)
                manifest = Manifest(
                    release_id=release_id,
                    name="kquant",
                    total_size=64,
                    piece_size=64,
                    files=[],
                    layers=layers,
                )
                settings = Settings(mesh_secret="kquant-secret")
                node = LayerNodeServer(settings, f"node-{dtype}", {})
                node.add_source(LayerSource(manifest, str(path)))
                address = node.start(port=0)
                client = RemoteLayerClient(settings)
                try:
                    remote, remote_kv = client.forward_state(
                        address, release_id, 1, activation, window=4
                    )
                    self.assertEqual(remote, output)
                    self.assertEqual(remote_kv, kv)
                finally:
                    node.stop()

    def test_rope_and_grouped_query_attention(self) -> None:
        from torr_ai.inference.gguf import GGUFLayerKernel

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gqa.gguf"
            write_tiny_gguf(
                path,
                {
                    "llama.attention.head_count": 2,
                    "llama.attention.head_count_kv": 1,
                    "llama.rope.freq_base": 10000,
                },
            )
            layers = [
                LayerInfo(0, "tok_embeddings.weight", 64, 0, 0),
                LayerInfo(1, "blk.0.attn_norm.weight", 64, 0, 0),
                LayerInfo(2, "output.weight", 64, 0, 0),
            ]
            kernel = GGUFLayerKernel(path, layers)
            activation = [0.2, -0.1, 0.35, 0.5]
            first, _ = kernel.forward(1, activation, window=4)
            second, _ = kernel.forward(1, activation, [[0.1, 0.2, -0.3, 0.4]], window=4)
            self.assertTrue(all(math.isfinite(value) for value in first))
            self.assertNotEqual(first, second)

    def test_split_kv_uses_explicit_value_projection(self) -> None:
        from torr_ai.inference.gguf import GGUFLayerKernel

        with tempfile.TemporaryDirectory() as tmp:
            metadata = {
                "llama.attention.head_count": 2,
                "llama.attention.head_count_kv": 1,
            }
            tied_path = Path(tmp) / "tied.gguf"
            split_path = Path(tmp) / "split.gguf"
            write_tiny_gguf(tied_path, metadata)
            write_tiny_gguf(split_path, metadata, with_value=True)
            layers = [
                LayerInfo(0, "tok_embeddings.weight", 64, 0, 0),
                LayerInfo(1, "blk.0.attn_norm.weight", 64, 0, 0),
                LayerInfo(2, "output.weight", 64, 0, 0),
            ]
            activation = [0.2, -0.1, 0.35, 0.5]
            tied_output, _ = GGUFLayerKernel(tied_path, layers).forward(1, activation, window=4)
            split_kernel = GGUFLayerKernel(split_path, layers)
            split_output, split_kv = split_kernel.forward(1, activation, window=4)
            self.assertEqual(set(split_kv), {"k", "v"})
            self.assertEqual(len(split_kv["k"]), 1)
            self.assertNotEqual(split_kv["k"][0][:2], split_kv["v"][0][:2])
            self.assertNotEqual(split_output, tied_output)
            _, next_kv = split_kernel.forward(1, [0.4, 0.1, -0.2, 0.3], split_kv, 4)
            self.assertEqual(len(next_kv["k"]), 2)
            self.assertNotEqual(next_kv["k"][0][:2], next_kv["v"][0][:2])

    def test_activation_limit_accepts_real_hidden_sizes(self) -> None:
        """DIST-11: валидация активации принимает hidden реальных моделей."""
        from torr_ai.inference.node import MAX_ACTIVATION_DIM, _clean_activation

        self.assertEqual(MAX_ACTIVATION_DIM, 16384)
        self.assertEqual(len(_clean_activation([0.1] * 576)), 576)
        self.assertEqual(
            len(_clean_activation([0.1] * MAX_ACTIVATION_DIM)), MAX_ACTIVATION_DIM
        )
        with self.assertRaises(ValueError):
            _clean_activation([0.1] * (MAX_ACTIVATION_DIM + 1))
        with self.assertRaises(ValueError):
            _clean_activation([])

    def test_rpc_forward_with_wide_activation(self) -> None:
        """DIST-11: RPC forward возвращает активацию той же широкой размерности."""
        from torr_ai.inference.node import (
            LayerNodeServer,
            LayerSource,
            RemoteLayerClient,
        )

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(mesh_secret="wide-secret", layer_node_tls=False)
            manifest = small_manifest(Signer(Path(tmp) / "key.key"))
            node = LayerNodeServer(
                settings, "node-wide", {manifest.release_id: LayerSource(manifest)}
            )
            address = node.start(port=0)
            client = RemoteLayerClient(settings)
            try:
                result, _kv = client.forward_state(
                    address, manifest.release_id, 0, [0.1] * 300, window=4
                )
                self.assertEqual(len(result), 300)
            finally:
                node.stop()

    def test_node_rpc_uses_real_kernel(self) -> None:
        from torr_ai.inference.gguf import GGUFLayerKernel
        from torr_ai.inference.node import LayerNodeServer, LayerSource, RemoteLayerClient, register_layer_kernel

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rpc-f32.gguf"
            write_tiny_gguf(path, with_value=True)
            layers = [
                LayerInfo(0, "tok_embeddings.weight", 64, 0, 0),
                LayerInfo(1, "blk.0.attn_norm.weight", 64, 0, 0),
                LayerInfo(2, "output.weight", 64, 0, 0),
            ]
            kernel = GGUFLayerKernel(path, layers)
            release_id = "test/rpc-real"
            register_layer_kernel(release_id, kernel)
            manifest = Manifest(release_id=release_id, name="real", total_size=64, piece_size=64, files=[], layers=layers)
            settings = Settings(mesh_secret="real-secret")
            node = LayerNodeServer(settings, "node-real", {})
            node.add_source(LayerSource(manifest, str(path)))
            address = node.start(port=0)
            client = RemoteLayerClient(settings)
            try:
                activation = [0.1, 0.2, -0.3, 0.4]
                remote, remote_kv = client.forward_state(address, release_id, 1, activation, window=4)
                expected, expected_kv = kernel.forward(1, activation, window=4)
                self.assertEqual(remote, expected)
                self.assertEqual(remote_kv, expected_kv)
                self.assertEqual(set(remote_kv), {"k", "v"})
                self.assertNotEqual(remote_kv["k"][0][:2], remote_kv["v"][0][:2])
            finally:
                node.stop()

    def test_distributed_adapter_uses_remote_rpc(self) -> None:
        from types import SimpleNamespace

        from torr_ai.core.models import VerificationVerdict
        from torr_ai.inference.adapters import DistributedAdapter
        from torr_ai.inference.node import LayerNodeServer, LayerSource, RemoteLayerClient

        helper = RealForwardTests("test_real_forward_local_layers_stream_tokens")
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(mesh_secret="adapter-secret", layer_node_tls=False)
            path = Path(tmp) / "real.gguf"
            layers = helper._write_real_gguf(path)
            size = path.stat().st_size
            signer = Signer(Path(tmp) / "key.key")
            manifest = sign_manifest(
                Manifest(
                    release_id="test/adapter-rpc",
                    name="adapter-rpc",
                    total_size=size,
                    piece_size=1024 * 1024,
                    files=[FileInfo("model.gguf", size)],
                    layers=layers,
                ),
                signer,
            )
            node = LayerNodeServer(settings, "node-adapter", {})
            node.add_source(LayerSource(manifest, str(path)))
            address = node.start(port=0)
            client = RemoteLayerClient(settings)

            class CountingRemote:
                def __init__(self, inner) -> None:
                    self.inner = inner
                    self.layers: list[int] = []

                def forward_state(self, addr, entry_id, index, state, kv, window, **kwargs):
                    self.layers.append(index)
                    return self.inner.forward_state(
                        addr, entry_id, index, state, kv, window, **kwargs
                    )

            remote = CountingRemote(client)
            try:
                entry = TorrentEntry(
                    manifest=manifest,
                    pieces=[PieceStatus.VERIFIED] * len(layers),
                    verification=VerificationVerdict(
                        "Verified", signer.public_hex[:12], True, True
                    ),
                )
                plan = SimpleNamespace(
                    entry_id=manifest.release_id,
                    local_layers=[0, 2],
                    remote_layers=[1],
                    remote_nodes={1: address},
                    estimated_rtt_ms=0.0,
                    remote_node=lambda index: address,
                )
                adapter = DistributedAdapter(
                    remote,
                    model_path_resolver=lambda release_id: (str(path), layers),
                )
                chunks = list(
                    adapter.stream(
                        "hi",
                        ChatParams(max_tokens=3, system_prompt=""),
                        settings,
                        threading.Event(),
                        [],
                        plan,
                    )
                )
                text = "".join(chunk.text for chunk in chunks if not chunk.done)
                self.assertEqual(text, "hihihi")
                self.assertTrue(remote.layers and set(remote.layers) == {1})
                self.assertTrue(chunks[-1].stats and chunks[-1].stats.tokens >= 1)
            finally:
                node.stop()

    def test_forged_request_rejected(self) -> None:
        from torr_ai.inference.node import LayerNodeServer, LayerSource

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(mesh_secret="real-secret")
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            node = LayerNodeServer(settings, "node-B", {manifest.release_id: LayerSource(manifest)})
            node.start(port=0)
            try:
                import urllib.error
                import urllib.request

                url = f"{node.address}/v1/node/info?ts={int(time.time())}&nonce=abc&sig={'0' * 64}"
                from torr_ai.inference.tls import client_context
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(url, timeout=3, context=client_context(settings.mesh_secret))
                self.assertEqual(ctx.exception.code, 403)
            finally:
                node.stop()


class ReputationTests(unittest.TestCase):
    def test_ledger_score_and_credits(self) -> None:
        from torr_ai.app.state import StateStore
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            settings = Settings(initial_credits=10.0, credit_per_mb=1.0)
            ledger.record_success("1.2.3.4:6883", bytes_count=2 * 1024 * 1024, served=True, settings=settings)
            ledger.record_success("1.2.3.4:6883", bytes_count=1024 * 1024, settings=settings)
            record = ledger.get("https://1.2.3.4:6883")
            self.assertEqual(record.bytes_served, 2 * 1024 * 1024)
            self.assertEqual(record.bytes_fetched, 1024 * 1024)
            self.assertAlmostEqual(record.credits_earned, 2.0)
            self.assertAlmostEqual(record.credits_spent, 1.0)
            self.assertAlmostEqual(ledger.balance(settings), 11.0)
            self.assertGreaterEqual(record.score, 5)

            ledger.record_failure("1.2.3.4:6883", reason="timeout")
            self.assertEqual(ledger.get("1.2.3.4:6883").failures, 1)
            store.close()

    def test_source_binding_rejects_key_reuse(self) -> None:
        from torr_ai.app.state import StateStore
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            self.assertTrue(ledger.mark_voter("node-A", "abc", "peer-a:6883"))
            # Перезапуск узла с тем же ключом и адресом — нормально.
            self.assertTrue(ledger.mark_voter("node-A2", "abc", "peer-a:6883"))
            # Один ключ с другого адреса и чужой ключ с того же адреса — конфликт.
            self.assertFalse(ledger.mark_voter("node-B", "abc", "peer-b:6883"))
            self.assertFalse(ledger.mark_voter("node-C", "def", "peer-a:6883"))
            self.assertEqual(ledger.verified_voters().get("node-A2"), "abc")
            store.close()

    def test_scoped_release_service_required_for_vote(self) -> None:
        from torr_ai.trust.reputation import AttestationTrust, ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "scoped.db")
            ledger = ReputationLedger(store.conn)
            ledger.set_trust(
                AttestationTrust(mode="secret", min_release_service_mb=0.0005)
            )
            addr = "peer:6883"
            ledger.record_success(
                addr, bytes_count=512, release_id="rel", layer_index=0
            )
            self.assertFalse(
                ledger.mark_voter(
                    "observer-A", "abc", addr, release_id="rel", layer_index=0
                )
            )
            ledger.record_success(
                addr, bytes_count=1024, release_id="rel", layer_index=0
            )
            self.assertTrue(
                ledger.mark_voter(
                    "observer-A", "abc", addr, release_id="rel", layer_index=0
                )
            )
            self.assertEqual(
                ledger.verified_voter_proofs().get("observer-A"), ("rel", 0)
            )
            ledger.record_success(
                "peer-b:6883", bytes_count=4096, release_id="other", layer_index=0
            )
            self.assertFalse(
                ledger.mark_voter(
                    "observer-B",
                    "def",
                    "peer-b:6883",
                    release_id="rel",
                    layer_index=0,
                )
            )
            # При включённом R23 непрявязанное подтверждение не проходит.
            self.assertFalse(ledger.mark_voter("observer-C", "ghi", "peer-c:6883"))
            store.close()

    def test_credit_exhaustion_blocks_remote_read(self) -> None:
        from torr_ai.app.state import StateStore
        from torr_ai.inference.node import NodeUnavailable, RemoteLayerClient
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            settings = Settings(initial_credits=0.0)
            client = RemoteLayerClient(settings, ReputationLedger(store.conn))
            with self.assertRaises(NodeUnavailable):
                client._check_credit(settings.credit_per_forward)
            store.close()

    def test_reputation_influences_plan(self) -> None:
        from torr_ai.core.models import VerificationVerdict

        manifest = Manifest(
            release_id="rep",
            name="Тест",
            total_size=2 * 1024 * 1024,
            piece_size=1024 * 1024,
            layers=[LayerInfo(0, "blk.0", 1024 * 1024, 0, 0)],
        )
        entry = TorrentEntry(
            manifest=manifest,
            pieces=[PieceStatus.MISSING, PieceStatus.MISSING],
            verification=VerificationVerdict("Verified", "abc", True, True),
        )
        peers = [
            PeerInfo("slow-trusted:6883", layers=[0], latency_ms=5.0, reputation=10),
            PeerInfo("fast-untrusted:6883", layers=[0], latency_ms=4.0, reputation=-5),
        ]
        plan = build_plan(entry, peers, Settings())
        self.assertEqual(plan.route[0].node, "slow-trusted:6883")

    def test_served_layer_earns_credit(self) -> None:
        from torr_ai.app.state import StateStore
        from torr_ai.inference.node import LayerNodeServer, LayerSource, RemoteLayerClient
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(mesh_secret="rep-secret", layer_node_tls=False)
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            node = LayerNodeServer(
                settings, "rep-node", {manifest.release_id: LayerSource(manifest)}, ledger=ledger
            )
            node.start(port=0)
            try:
                client = RemoteLayerClient(settings, ledger)
                data = client.fetch_layer(node.address, manifest.release_id, 0)
                self.assertTrue(data)
                served = ledger.get(node.address)
                self.assertGreater(served.bytes_served, 0)
                self.assertGreater(served.credits_earned, 0)
                self.assertGreater(ledger.get(node.address).bytes_fetched, 0)
            finally:
                node.stop()
                store.close()


class ReputationGossipTests(unittest.TestCase):
    SECRET = "gossip-secret"

    def test_signature_freshness_and_self_attestation(self) -> None:
        from torr_ai.trust.reputation import make_attestation, verify_attestation

        item = make_attestation(
            self.SECRET,
            "observer-A",
            "peer:6883",
            node_id="peer-A",
            successes=6,
            failures=1,
            bytes_served=20 * 1024 * 1024,
        )
        payload = item.to_dict()
        self.assertIsNotNone(verify_attestation(payload, self.SECRET))
        self.assertIsNone(verify_attestation(payload, "wrong-secret"))

        forged = dict(payload)
        forged["successes"] = 999
        self.assertIsNone(verify_attestation(forged, self.SECRET))
        stale = make_attestation(
            self.SECRET, "observer-A", "peer:6883", ts=time.time() - 3600
        ).to_dict()
        self.assertIsNone(verify_attestation(stale, self.SECRET))

        self.assertIsNone(
            verify_attestation(
                make_attestation(self.SECRET, "observer-A", "observer-A").to_dict(),
                self.SECRET,
            )
        )
        self.assertIsNone(
            verify_attestation(
                make_attestation(
                    self.SECRET, "observer-A", "peer:6883", node_id="observer-A"
                ).to_dict(),
                self.SECRET,
            )
        )
        self.assertIsNone(
            verify_attestation(
                payload, self.SECRET, local_addresses=["peer:6883"]
            )
        )

    def test_trust_policy_pins_blocks_and_off(self) -> None:
        from torr_ai.trust.reputation import (
            AttestationTrust,
            attestation_public_hex,
            make_attestation,
            verify_attestation,
        )

        item = make_attestation(
            self.SECRET, "observer-A", "peer:6883", successes=6
        ).to_dict()
        key = attestation_public_hex(self.SECRET, "observer-A")
        wrong_key = attestation_public_hex(self.SECRET, "observer-B")

        self.assertIsNone(
            verify_attestation(
                item, self.SECRET, trust=AttestationTrust(mode="pinned")
            )
        )
        pinned = AttestationTrust(
            mode="pinned",
            trusted_observers=("observer-A",),
            pinned_observer_keys=(f"observer-A={key}",),
            max_observers=4,
        )
        self.assertIsNotNone(verify_attestation(item, self.SECRET, trust=pinned))
        self.assertIsNone(
            verify_attestation(
                item,
                self.SECRET,
                trust=AttestationTrust(
                    mode="pinned",
                    trusted_observers=("observer-A",),
                    pinned_observer_keys=(f"observer-A={wrong_key}",),
                ),
            )
        )
        self.assertIsNone(
            verify_attestation(
                item,
                self.SECRET,
                trust=AttestationTrust(mode="secret", blocked_observers=("observer-A",)),
            )
        )
        self.assertIsNone(
            verify_attestation(item, self.SECRET, trust=AttestationTrust(mode="off"))
        )

    def test_independent_key_accept_forgery_and_legacy(self) -> None:
        from torr_ai.trust.observer_key import ObserverKey
        from torr_ai.trust.reputation import (
            AttestationTrust,
            make_attestation,
            verify_attestation,
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "trust" / "observer_key.key"
            first = ObserverKey(path)
            second = ObserverKey(path)
            self.assertEqual(first.public_hex, second.public_hex)

            item = make_attestation(
                self.SECRET,
                "observer-A",
                "peer:6883",
                node_id="peer-A",
                successes=8,
                signing_key=first.signing_key,
                pubkey=first.public_hex,
            ).to_dict()
            trust = AttestationTrust(
                mode="pinned",
                trusted_observers=("observer-A",),
                pinned_observer_keys=(f"observer-A={first.public_hex}",),
            )
            self.assertIsNotNone(verify_attestation(item, self.SECRET, trust=trust))
            # Независимый ключ без явного пинка не принимается ни в одном режиме.
            self.assertIsNone(verify_attestation(item, self.SECRET))
            self.assertIsNone(
                verify_attestation(item, self.SECRET, trust=AttestationTrust(mode="secret"))
            )
            self.assertIsNone(
                verify_attestation(
                    item,
                    self.SECRET,
                    trust=AttestationTrust(
                        mode="pinned",
                        trusted_observers=("observer-A",),
                        pinned_observer_keys=(f"observer-A={'0' * 64}",),
                    ),
                )
            )
            forged_pubkey = dict(item)
            forged_pubkey["pubkey"] = "1" * 64
            self.assertIsNone(
                verify_attestation(forged_pubkey, self.SECRET, trust=trust)
            )
            forged_value = dict(item)
            forged_value["successes"] = 999
            self.assertIsNone(verify_attestation(forged_value, self.SECRET, trust=trust))
            # Знание mesh_secret не позволяет подделать независимую подпись.
            impostor = make_attestation(
                self.SECRET, "observer-A", "peer:6883", successes=999
            ).to_dict()
            impostor["pubkey"] = first.public_hex
            self.assertIsNone(verify_attestation(impostor, self.SECRET, trust=trust))

            legacy = make_attestation(
                self.SECRET, "observer-B", "peer:6883", successes=3
            ).to_dict()
            self.assertIsNotNone(verify_attestation(legacy, self.SECRET))
            self.assertIsNotNone(
                verify_attestation(
                    legacy, self.SECRET, trust=AttestationTrust(mode="secret")
                )
            )

    def test_ledger_independent_attestation_roundtrip(self) -> None:
        from torr_ai.trust.observer_key import ObserverKey
        from torr_ai.trust.reputation import AttestationTrust, ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "observer.key")
            source_store = StateStore(Path(tmp) / "source.db")
            target_store = StateStore(Path(tmp) / "target.db")
            source = ReputationLedger(source_store.conn)
            target = ReputationLedger(target_store.conn)
            source.record_success(
                "peer:6883",
                node_id="peer-A",
                bytes_count=20 * 1024 * 1024,
                served=True,
                settings=Settings(credit_per_mb=1.0),
            )
            item = source.attestation_for(
                "peer:6883", self.SECRET, "observer-A", observer_key=key
            )
            self.assertIsNotNone(item)
            trust = AttestationTrust(
                mode="pinned",
                trusted_observers=("observer-A",),
                pinned_observer_keys=(f"observer-A={key.public_hex}",),
            )
            target.set_trust(trust)
            self.assertTrue(target.import_attestation(item.to_dict(), self.SECRET))
            stored = target.attestations("peer:6883")
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0].pubkey, key.public_hex)
            self.assertGreater(
                target.reputation("peer:6883", self.SECRET),
                target.reputation("peer:6883"),
            )
            source_store.close()
            target_store.close()

    def test_dht_source_requirement(self) -> None:
        from torr_ai.trust.reputation import (
            AttestationTrust,
            attestation_public_hex,
            make_attestation,
            verify_attestation,
        )

        key_pin = attestation_public_hex(self.SECRET, "observer-A")
        trust = AttestationTrust(
            mode="pinned",
            trusted_observers=("observer-A",),
            pinned_observer_keys=(f"observer-A={key_pin}",),
            require_dht_source=True,
        )
        proof_checker = lambda release, index: (
            "a" * 64 if release == "test/model-q4" and index == 0 else ""
        )
        item = make_attestation(
            self.SECRET,
            "observer-A",
            "peer:6883",
            node_id="peer-A",
            successes=8,
            release_id="test/model-q4",
            layer_index=0,
            layer_sha256="a" * 64,
        ).to_dict()
        known_source = lambda node_id, release, index: (
            node_id == "observer-A"
            and release == "test/model-q4"
            and index == 0
        )
        self.assertIsNotNone(
            verify_attestation(
                item,
                self.SECRET,
                trust=trust,
                proof_checker=proof_checker,
                source_checker=known_source,
            )
        )
        self.assertIsNone(
            verify_attestation(
                item,
                self.SECRET,
                trust=trust,
                proof_checker=proof_checker,
                source_checker=lambda *_: False,
            )
        )
        self.assertIsNone(
            verify_attestation(
                item, self.SECRET, trust=trust, proof_checker=proof_checker
            )
        )
        legacy = make_attestation(
            self.SECRET, "observer-A", "peer:6883", successes=8
        ).to_dict()
        self.assertIsNone(
            verify_attestation(
                legacy,
                self.SECRET,
                trust=trust,
                proof_checker=proof_checker,
                source_checker=known_source,
            )
        )

    def test_release_scoped_attestation_verifies_manifest_hash(self) -> None:
        from torr_ai.inference.node import layer_sha256
        from torr_ai.trust.reputation import (
            AttestationTrust,
            attestation_public_hex,
            make_attestation,
            verify_attestation,
        )

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            for layer in manifest.layers:
                layer.sha256 = layer_sha256(manifest.release_id, layer)
            sign_manifest(manifest, signer)
            digest = manifest.layers[0].sha256
            key_pin = attestation_public_hex(self.SECRET, "observer-A")
            proof_checker = lambda release, index: (
                digest
                if release == manifest.release_id and index == 0
                else ""
            )
            trust = AttestationTrust(
                mode="pinned",
                trusted_observers=("observer-A",),
                pinned_observer_keys=(f"observer-A={key_pin}",),
                require_release=True,
            )
            scoped = make_attestation(
                self.SECRET,
                "observer-A",
                "peer:6883",
                node_id="peer-A",
                successes=8,
                release_id=manifest.release_id,
                layer_index=0,
                layer_sha256=digest,
            )
            checked = verify_attestation(
                scoped.to_dict(), self.SECRET, trust=trust, proof_checker=proof_checker
            )
            self.assertIsNotNone(checked)
            self.assertEqual(checked.release_id, manifest.release_id)
            self.assertEqual(checked.layer_sha256, digest)

            forged = make_attestation(
                self.SECRET,
                "observer-A",
                "peer:6883",
                successes=999,
                release_id=manifest.release_id,
                layer_index=0,
                layer_sha256="1" * 64,
            )
            self.assertIsNone(
                verify_attestation(
                    forged.to_dict(), self.SECRET, trust=trust, proof_checker=proof_checker
                )
            )
            self.assertIsNone(
                verify_attestation(scoped.to_dict(), self.SECRET, trust=trust)
            )

            legacy = make_attestation(
                self.SECRET, "observer-A", "peer:6883", successes=8
            ).to_dict()
            self.assertIsNone(
                verify_attestation(
                    legacy, self.SECRET, trust=trust, proof_checker=proof_checker
                )
            )
            loose = AttestationTrust(
                mode="pinned",
                trusted_observers=("observer-A",),
                pinned_observer_keys=(f"observer-A={key_pin}",),
            )
            self.assertIsNotNone(
                verify_attestation(
                    legacy, self.SECRET, trust=loose, proof_checker=proof_checker
                )
            )

            allowed = AttestationTrust(
                mode="pinned",
                trusted_observers=("observer-A",),
                pinned_observer_keys=(f"observer-A={key_pin}",),
                allowed_releases=(manifest.release_id,),
            )
            self.assertIsNotNone(
                verify_attestation(
                    scoped.to_dict(),
                    self.SECRET,
                    trust=allowed,
                    proof_checker=proof_checker,
                )
            )
            other = make_attestation(
                self.SECRET,
                "observer-A",
                "peer:6883",
                successes=8,
                release_id="other/model",
                layer_index=0,
                layer_sha256=digest,
            )
            self.assertIsNone(
                verify_attestation(
                    other.to_dict(),
                    self.SECRET,
                    trust=allowed,
                    proof_checker=proof_checker,
                )
            )
            self.assertIsNone(
                verify_attestation(
                    legacy, self.SECRET, trust=allowed, proof_checker=proof_checker
                )
            )

    def test_ledger_scoped_attestation_roundtrip(self) -> None:
        from torr_ai.trust.reputation import (
            AttestationTrust,
            ReputationLedger,
            make_attestation,
        )

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            ledger.set_trust(AttestationTrust(mode="secret", require_release=True))
            ledger.set_proof_checker(
                lambda release, index: (
                    "a" * 64 if release == "test/model-q4" and index == 0 else ""
                )
            )
            item = make_attestation(
                self.SECRET,
                "observer-A",
                "peer:6883",
                successes=100,
                release_id="test/model-q4",
                layer_index=0,
                layer_sha256="a" * 64,
            )
            self.assertTrue(ledger.import_attestation(item.to_dict(), self.SECRET))
            stored = ledger.attestations("peer:6883")
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0].release_id, "test/model-q4")
            self.assertEqual(stored[0].layer_index, 0)
            self.assertEqual(stored[0].layer_sha256, "a" * 64)
            self.assertGreater(ledger.reputation("peer:6883", self.SECRET), 3)

            ledger.set_trust(AttestationTrust(mode="secret"))
            legacy = make_attestation(
                self.SECRET, "observer-B", "peer:6883", successes=1
            )
            self.assertTrue(ledger.import_attestation(legacy.to_dict(), self.SECRET))
            self.assertEqual(len(ledger.attestations("peer:6883")), 2)
            store.close()

    def test_scoped_gossip_roundtrip_and_rejection(self) -> None:
        from torr_ai.inference.node import (
            LayerNodeServer,
            LayerSource,
            RemoteLayerClient,
            layer_sha256,
        )
        from torr_ai.trust.observer_key import ObserverKey
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "observer.key")
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            for layer in manifest.layers:
                layer.sha256 = layer_sha256(manifest.release_id, layer)
            sign_manifest(manifest, signer)
            settings = Settings(
                mesh_secret=self.SECRET,
                layer_node_tls=False,
                attestation_trust_mode="pinned",
                trusted_observers=["observer-A"],
                pinned_observer_keys=[f"observer-A={key.public_hex}"],
                attestation_require_release=True,
                attestation_allowed_releases=[manifest.release_id],
                attestation_require_dht_source=True,
            )
            source_store = StateStore(Path(tmp) / "source.db")
            target_store = StateStore(Path(tmp) / "target.db")
            source = ReputationLedger(source_store.conn)
            target = ReputationLedger(target_store.conn)
            target.set_proof_checker(
                lambda release, index: (
                    manifest.layers[index].sha256
                    if release == manifest.release_id
                    and 0 <= index < len(manifest.layers)
                    else ""
                )
            )
            target.set_source_checker(
                lambda node_id, release, index: (
                    node_id == "observer-A"
                    and release == manifest.release_id
                    and index == 0
                )
            )
            source.record_success(
                "peer:6883",
                node_id="peer-A",
                bytes_count=4 * 1024 * 1024,
                served=True,
                settings=settings,
            )
            node = LayerNodeServer(
                settings,
                "observer-A",
                {manifest.release_id: LayerSource(manifest)},
                ledger=source,
                observer_key=key,
            )
            node.start(port=0)
            try:
                client = RemoteLayerClient(
                    settings,
                    target,
                    node_id="client-B",
                    local_address="127.0.0.1:9996",
                )
                self.assertEqual(
                    client.fetch_attestations(
                        node.address, "peer:6883", manifest.release_id, 0
                    ),
                    1,
                )
                self.assertEqual(
                    target.attestations("peer:6883")[0].release_id,
                    manifest.release_id,
                )
                # Без запроса доказательства узел подписывает старый формат — он отклоняется.
                self.assertEqual(client.fetch_attestations(node.address, "peer:6883"), 0)
                target.set_source_checker(lambda *_: False)
                self.assertEqual(
                    client.fetch_attestations(
                        node.address, "peer:6883", manifest.release_id, 0
                    ),
                    0,
                )
            finally:
                node.stop()
                source_store.close()
                target_store.close()

    def test_service_release_proof_and_gossip_selection(self) -> None:
        from torr_ai.app.service import ApplicationService
        from torr_ai.inference.node import layer_sha256
        from torr_ai.swarm.discovery import LayerNodeInfo

        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            try:
                manifest = small_manifest(service.signer)
                for layer in manifest.layers:
                    layer.sha256 = layer_sha256(manifest.release_id, layer)
                sign_manifest(manifest, service.signer)
                entry = service.add_torrent(manifest)
                self.assertTrue(entry.verification.ok)
                self.assertEqual(
                    service._release_layer_hash(manifest.release_id, 0),
                    manifest.layers[0].sha256,
                )
                self.assertEqual(service._release_layer_hash(manifest.release_id, 99), "")
                self.assertEqual(service._release_layer_hash("unknown/release", 0), "")

                service.settings.attestation_require_release = True
                service.discovery._nodes["observer-A"] = LayerNodeInfo(
                    node_id="observer-A",
                    address="127.0.0.1:6883",
                    release_id=manifest.release_id,
                    layers={1},
                )
                self.assertTrue(
                    service._known_dht_source("observer-A", manifest.release_id, 1)
                )
                self.assertFalse(
                    service._known_dht_source("observer-A", manifest.release_id, 0)
                )
                self.assertFalse(
                    service._known_dht_source("observer-B", manifest.release_id, 1)
                )
                calls: list[tuple] = []
                service.remote_layers.fetch_attestations = (
                    lambda address, target, release_id="", layer_index=-1: calls.append(
                        (address, target, release_id, layer_index)
                    )
                    or 0
                )
                service.gossip_reputation(max_nodes=1, max_targets=1)
                self.assertTrue(calls)
                self.assertEqual(calls[0][2], manifest.release_id)
                self.assertEqual(calls[0][3], 1)
            finally:
                service.store.close()

    def test_node_info_publishes_observer_pubkey(self) -> None:
        from torr_ai.inference.node import LayerNodeServer, RemoteLayerClient
        from torr_ai.trust.observer_key import ObserverKey

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "observer.key")
            settings = Settings(mesh_secret=self.SECRET, layer_node_tls=False)
            node = LayerNodeServer(settings, "observer-A", observer_key=key)
            node.start(port=0)
            try:
                meta = RemoteLayerClient(
                    settings, node_id="client-B", local_address="127.0.0.1:9997"
                ).probe(node.address)
                self.assertEqual(meta["observer_pubkey"], key.public_hex)
                self.assertEqual(meta["version"], "4")
                self.assertIn("latency_ms", meta)
                self.assertIn("queue_depth", meta)
            finally:
                node.stop()

    def test_gossip_roundtrip_with_independent_key(self) -> None:
        from torr_ai.inference.node import LayerNodeServer, RemoteLayerClient
        from torr_ai.trust.observer_key import ObserverKey
        from torr_ai.trust.reputation import AttestationTrust, ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "observer.key")
            settings = Settings(
                mesh_secret=self.SECRET,
                layer_node_tls=False,
                credit_per_mb=1.0,
                attestation_trust_mode="pinned",
                trusted_observers=["observer-A"],
                pinned_observer_keys=[f"observer-A={key.public_hex}"],
            )
            source_store = StateStore(Path(tmp) / "source.db")
            target_store = StateStore(Path(tmp) / "target.db")
            source = ReputationLedger(source_store.conn)
            target = ReputationLedger(target_store.conn)
            source.record_success(
                "peer:6883",
                node_id="peer-A",
                bytes_count=4 * 1024 * 1024,
                served=True,
                settings=settings,
            )
            node = LayerNodeServer(settings, "observer-A", ledger=source, observer_key=key)
            node.start(port=0)
            try:
                client = RemoteLayerClient(
                    settings,
                    target,
                    node_id="client-B",
                    local_address="127.0.0.1:9996",
                )
                self.assertEqual(client.fetch_attestations(node.address, "peer:6883"), 1)
                self.assertEqual(
                    target.attestations("peer:6883")[0].pubkey, key.public_hex
                )
            finally:
                node.stop()
                source_store.close()
                target_store.close()

    def test_challenge_marks_voter_and_rejects_untrusted(self) -> None:
        from torr_ai.inference.node import LayerNodeServer, RemoteLayerClient
        from torr_ai.trust.observer_key import ObserverKey
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "observer.key")
            settings = Settings(
                mesh_secret=self.SECRET,
                layer_node_tls=False,
                attestation_trust_mode="pinned",
                trusted_observers=["observer-A"],
                pinned_observer_keys=[f"observer-A={key.public_hex}"],
            )
            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            node = LayerNodeServer(settings, "observer-A", observer_key=key)
            node.start(port=0)
            try:
                client = RemoteLayerClient(
                    settings,
                    ledger,
                    node_id="client-B",
                    local_address="127.0.0.1:9995",
                )
                self.assertTrue(client.verify_observer(node.address))
                self.assertEqual(
                    ledger.verified_voters().get("observer-A"), key.public_hex
                )

                untrusted = RemoteLayerClient(
                    Settings(
                        mesh_secret=self.SECRET,
                        layer_node_tls=False,
                        attestation_trust_mode="pinned",
                    ),
                    ledger,
                    node_id="client-C",
                    local_address="127.0.0.1:9994",
                )
                self.assertFalse(untrusted.verify_observer(node.address))
            finally:
                node.stop()
                store.close()

    def test_observer_pow_challenge(self) -> None:
        from unittest.mock import patch

        from torr_ai.inference.node import (
            OBSERVER_CHALLENGE_PATH,
            LayerNodeServer,
            RemoteLayerClient,
            _base_url,
            _signed_get,
            verify_observer_pow,
        )
        from torr_ai.trust.observer_key import ObserverKey
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "observer.key")
            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            settings = Settings(
                mesh_secret=self.SECRET,
                layer_node_tls=False,
                attestation_trust_mode="pinned",
                trusted_observers=["observer-A"],
                pinned_observer_keys=[f"observer-A={key.public_hex}"],
                sybil_pow_bits=6,
            )
            node = LayerNodeServer(settings, "observer-A", observer_key=key)
            node.start(port=0)
            try:
                with _signed_get(
                    _base_url(node.address, False),
                    self.SECRET,
                    OBSERVER_CHALLENGE_PATH,
                    {"challenge": "challenge-1", "bits": "6"},
                    timeout=2.0,
                ) as response:
                    data = json.loads(response.read())
                self.assertEqual(data["pow_bits"], 6)
                self.assertTrue(
                    verify_observer_pow(
                        data["pubkey"], "challenge-1", data["pow_nonce"], 6
                    )
                )
                # Один изменённый nonce всё ещё может случайно пройти 6-битный
                # фильтр (вероятность 1/64), поэтому ищем доказуемо чужой nonce.
                tampered_nonce = data["pow_nonce"] + "x"
                for _ in range(64):
                    if not verify_observer_pow(
                        data["pubkey"], "challenge-1", tampered_nonce, 6
                    ):
                        break
                    tampered_nonce += "x"
                self.assertFalse(
                    verify_observer_pow(
                        data["pubkey"], "challenge-1", tampered_nonce, 6
                    )
                )
                client = RemoteLayerClient(
                    settings,
                    ledger,
                    node_id="client-B",
                    local_address="127.0.0.1:9993",
                )
                self.assertTrue(client.verify_observer(node.address))
                self.assertEqual(
                    ledger.verified_voters().get("observer-A"), key.public_hex
                )
                # Подмена доказательства не проходит даже при верной подписи.
                with patch(
                    "torr_ai.inference.node.verify_observer_pow",
                    return_value=False,
                ):
                    self.assertFalse(client.verify_observer(node.address))
            finally:
                node.stop()
                store.close()

    def test_observer_pow_disabled_is_compatible(self) -> None:
        from torr_ai.inference.node import LayerNodeServer, RemoteLayerClient
        from torr_ai.trust.observer_key import ObserverKey
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "observer.key")
            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            settings = Settings(
                mesh_secret=self.SECRET,
                layer_node_tls=False,
                attestation_trust_mode="pinned",
                trusted_observers=["observer-A"],
                pinned_observer_keys=[f"observer-A={key.public_hex}"],
                sybil_pow_bits=0,
            )
            node = LayerNodeServer(settings, "observer-A", observer_key=key)
            node.start(port=0)
            try:
                client = RemoteLayerClient(
                    settings,
                    ledger,
                    node_id="client-B",
                    local_address="127.0.0.1:9992",
                )
                self.assertTrue(client.verify_observer(node.address))
            finally:
                node.stop()
                store.close()

    def test_voter_proof_must_match_attestation(self) -> None:
        from torr_ai.trust.reputation import (
            AttestationTrust,
            attestation_adjustment,
            attestation_public_hex,
            make_attestation,
        )

        key_pin = attestation_public_hex(self.SECRET, "observer-A")
        item = make_attestation(
            self.SECRET,
            "observer-A",
            "peer:6883",
            node_id="target",
            successes=10,
            release_id="rel",
            layer_index=0,
            layer_sha256="a" * 64,
        )
        base = AttestationTrust(
            mode="pinned",
            trusted_observers=("observer-A",),
            pinned_observer_keys=(f"observer-A={key_pin}",),
            require_voter=True,
        )
        strict = AttestationTrust(
            mode="pinned",
            trusted_observers=("observer-A",),
            pinned_observer_keys=(f"observer-A={key_pin}",),
            require_voter=True,
            min_release_service_mb=0.001,
        )
        voters = {"observer-A": "abc"}
        adjust = lambda proof: attestation_adjustment(
            "peer:6883", [item], strict, self.SECRET, voters, None, proof
        )
        self.assertGreater(adjust({"observer-A": ("rel", 0)}), 0)
        self.assertGreater(adjust({"observer-A": ("rel", -1)}), 0)
        self.assertEqual(adjust({"observer-A": ("other", 0)}), 0)
        self.assertEqual(adjust(None), 0)
        self.assertGreater(
            attestation_adjustment(
                "peer:6883", [item], base, self.SECRET, voters
            ),
            0,
        )

    def test_r23_scoped_service_flows_into_gossip(self) -> None:
        from torr_ai.inference.node import (
            LayerNodeServer,
            LayerSource,
            RemoteLayerClient,
            layer_sha256,
        )
        from torr_ai.trust.observer_key import ObserverKey
        from torr_ai.trust.reputation import (
            AttestationTrust,
            ReputationLedger,
            attestation_adjustment,
        )

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "observer.key")
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            for layer in manifest.layers:
                layer.sha256 = layer_sha256(manifest.release_id, layer)
            sign_manifest(manifest, signer)
            settings = Settings(
                mesh_secret=self.SECRET,
                layer_node_tls=False,
                attestation_trust_mode="pinned",
                trusted_observers=["observer-A"],
                pinned_observer_keys=[f"observer-A={key.public_hex}"],
                attestation_require_release=True,
                attestation_allowed_releases=[manifest.release_id],
                attestation_min_release_service_mb=0.0005,
            )
            source_store = StateStore(Path(tmp) / "source.db")
            target_store = StateStore(Path(tmp) / "target.db")
            source = ReputationLedger(source_store.conn)
            target = ReputationLedger(target_store.conn)
            trust = AttestationTrust.from_settings(settings)
            target.set_trust(trust)
            target.set_proof_checker(
                lambda release, index: (
                    manifest.layers[index].sha256
                    if release == manifest.release_id
                    and 0 <= index < len(manifest.layers)
                    else ""
                )
            )
            target.set_source_checker(
                lambda observer, release, index: (
                    observer == "observer-A" and release == manifest.release_id
                )
            )
            source.record_success(
                "peer:6883",
                node_id="peer-A",
                bytes_count=4 * 1024 * 1024,
                served=True,
                release_id=manifest.release_id,
                layer_index=0,
                settings=settings,
            )
            node = LayerNodeServer(
                settings,
                "observer-A",
                {manifest.release_id: LayerSource(manifest)},
                ledger=source,
                observer_key=key,
            )
            node.start(port=0)
            try:
                # Клиент действительно получил байты этого релиза от наблюдателя.
                target.record_success(
                    node.address,
                    bytes_count=2048,
                    release_id=manifest.release_id,
                    layer_index=-1,
                    settings=settings,
                )
                client = RemoteLayerClient(
                    settings,
                    target,
                    node_id="client-B",
                    local_address="127.0.0.1:9997",
                )
                self.assertEqual(
                    client.fetch_attestations(
                        node.address, "peer:6883", manifest.release_id, 0
                    ),
                    1,
                )
                self.assertEqual(
                    target.verified_voter_proofs().get("observer-A"),
                    (manifest.release_id, 0),
                )
                self.assertGreater(target.reputation("peer:6883", self.SECRET), 0)
                # Подмена доказательства другим релизом обнуляет поправку.
                target.record_success(
                    node.address,
                    bytes_count=2048,
                    release_id="other",
                    layer_index=0,
                    settings=settings,
                )
                target.mark_voter(
                    "observer-A",
                    key.public_hex,
                    node.address,
                    release_id="other",
                    layer_index=0,
                )
                self.assertEqual(
                    attestation_adjustment(
                        "peer:6883",
                        target.attestations("peer:6883"),
                        trust,
                        self.SECRET,
                        target.verified_voters(),
                        target.source_checker,
                        target.verified_voter_proofs(),
                    ),
                    0,
                )
            finally:
                node.stop()
                source_store.close()
                target_store.close()

    def test_r29_transferable_receipt_replaces_local_proof(self) -> None:
        from torr_ai.trust.observer_key import ObserverKey
        from torr_ai.trust.reputation import (
            AttestationTrust,
            ReputationLedger,
            attestation_adjustment,
            make_attestation,
            make_service_receipt,
            verify_attestation,
            verify_service_receipt,
        )

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "observer.key")
            sha = "b" * 64
            trust = AttestationTrust(
                mode="pinned",
                trusted_observers=("observer-A",),
                pinned_observer_keys=(f"observer-A={key.public_hex}",),
                require_voter=False,
                require_release=True,
                require_service_receipt=True,
                min_release_service_mb=0.0005,
            )
            checker = lambda release, index: (
                sha if release == "rel" and index == 0 else ""
            )
            receipt = make_service_receipt(
                self.SECRET,
                "observer-A",
                "peer:6883",
                bytes_served=2048,
                release_id="rel",
                layer_index=0,
                layer_sha256=sha,
                signing_key=key.signing_key,
                pubkey=key.public_hex,
            )
            self.assertIsNotNone(
                verify_service_receipt(receipt, self.SECRET, trust=trust, proof_checker=checker)
            )
            item = make_attestation(
                self.SECRET,
                "observer-A",
                "peer:6883",
                successes=10,
                bytes_served=2048,
                release_id="rel",
                layer_index=0,
                layer_sha256=sha,
                signing_key=key.signing_key,
                pubkey=key.public_hex,
                service_receipt=receipt,
            )
            checked = verify_attestation(
                item.to_dict(), self.SECRET, trust=trust, proof_checker=checker
            )
            self.assertIsNotNone(checked)
            self.assertEqual(checked.receipt_bytes, 2048)
            self.assertEqual(
                attestation_adjustment(
                    "peer:6883", [checked], trust, self.SECRET
                ),
                2,
            )

            # Подмена байтов в квитанции ломает подпись голоса.
            forged = item.to_dict()
            data = json.loads(forged["service_receipt"])
            data["bytes_served"] = 99 * 1024 * 1024
            forged["service_receipt"] = json.dumps(
                data, sort_keys=True, separators=(",", ":")
            )
            self.assertIsNone(
                verify_attestation(forged, self.SECRET, trust=trust, proof_checker=checker)
            )
            # Голос без квитанции при включённом R29 не принимается.
            bare = make_attestation(
                self.SECRET,
                "observer-A",
                "peer:6883",
                successes=10,
                bytes_served=2048,
                release_id="rel",
                layer_index=0,
                layer_sha256=sha,
                signing_key=key.signing_key,
                pubkey=key.public_hex,
            )
            self.assertIsNone(
                verify_attestation(
                    bare.to_dict(), self.SECRET, trust=trust, proof_checker=checker
                )
            )

            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            ledger.set_trust(trust)
            ledger.set_proof_checker(checker)
            self.assertTrue(ledger.import_attestation(item.to_dict(), self.SECRET))
            self.assertEqual(ledger.attestations("peer:6883")[0].receipt_bytes, 2048)
            self.assertGreater(ledger.reputation("peer:6883", self.SECRET), 3)
            store.close()

    def test_r29_gossip_roundtrip_without_local_service_proof(self) -> None:
        from torr_ai.inference.node import (
            LayerNodeServer,
            LayerSource,
            RemoteLayerClient,
            layer_sha256,
        )
        from torr_ai.trust.observer_key import ObserverKey
        from torr_ai.trust.reputation import AttestationTrust, ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            for layer in manifest.layers:
                layer.sha256 = layer_sha256(manifest.release_id, layer)
            sign_manifest(manifest, signer)
            observer_key = ObserverKey(Path(tmp) / "observer.key")
            settings = Settings(
                mesh_secret=self.SECRET,
                layer_node_tls=False,
                attestation_trust_mode="pinned",
                trusted_observers=["observer-A"],
                pinned_observer_keys=[f"observer-A={observer_key.public_hex}"],
                attestation_require_service_receipt=True,
                attestation_min_release_service_mb=0.0005,
                sybil_guard_enabled=False,
                enable_credits=False,
            )
            observer_store = StateStore(Path(tmp) / "observer.db")
            verifier_store = StateStore(Path(tmp) / "verifier.db")
            observer_ledger = ReputationLedger(observer_store.conn)
            verifier_ledger = ReputationLedger(verifier_store.conn)
            verifier_ledger.set_trust(AttestationTrust.from_settings(settings))
            verifier_ledger.set_proof_checker(
                lambda release, index: (
                    manifest.layers[index].sha256
                    if release == manifest.release_id
                    and 0 <= index < len(manifest.layers)
                    else ""
                )
            )
            provider = LayerNodeServer(
                settings, "provider-node", {manifest.release_id: LayerSource(manifest)}
            )
            provider.start(port=0)
            try:
                downloader = RemoteLayerClient(
                    settings,
                    observer_ledger,
                    node_id="observer-A",
                    observer_key=observer_key,
                )
                data = downloader.fetch_layer(
                    provider.address, manifest.release_id, 0, manifest.layers[0].sha256
                )
                self.assertEqual(hashlib.sha256(data).hexdigest(), manifest.layers[0].sha256)
                target = provider.address
                self.assertTrue(
                    observer_ledger.service_receipt_for(
                        "observer-A", target, manifest.release_id, 0
                    )
                )
                gossip_node = LayerNodeServer(
                    settings,
                    "observer-A",
                    ledger=observer_ledger,
                    observer_key=observer_key,
                )
                gossip_node.start(port=0)
                try:
                    client = RemoteLayerClient(settings, verifier_ledger, node_id="verifier-B")
                    self.assertEqual(
                        client.fetch_attestations(
                            gossip_node.address, target, manifest.release_id, 0
                        ),
                        1,
                    )
                    items = verifier_ledger.attestations(target)
                    self.assertEqual(len(items), 1)
                    self.assertEqual(items[0].observer, "observer-A")
                    self.assertTrue(items[0].service_receipt)
                    self.assertGreater(items[0].receipt_bytes, 0)
                    # У проверяющего нет локального учёта этого релиза/слоя.
                    self.assertEqual(
                        verifier_ledger.release_service(target, manifest.release_id, 0)[0],
                        0,
                    )
                    self.assertGreater(verifier_ledger.reputation(target, self.SECRET), 3)
                finally:
                    gossip_node.stop()
            finally:
                provider.stop()
                observer_store.close()
                verifier_store.close()

    def test_r30_self_certified_observer_needs_no_hex_pin(self) -> None:
        from torr_ai.trust.observer_key import ObserverKey, node_id_for_pubkey
        from torr_ai.trust.reputation import (
            AttestationTrust,
            ReputationLedger,
            make_attestation,
            make_service_receipt,
            verify_attestation,
            verify_service_receipt,
        )

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "observer.key")
            observer = node_id_for_pubkey(key.public_hex)
            self.assertTrue(observer.startswith("n-"))
            sha = "c" * 64
            checker = lambda release, index: (
                sha if release == "rel" and index == 0 else ""
            )
            settings = Settings(
                require_self_certified_node_ids=True,
                attestation_require_service_receipt=True,
                attestation_trust_mode="pinned",
                sybil_guard_enabled=False,
                trusted_observers=[observer],
            )
            trust = AttestationTrust.from_settings(settings)
            self.assertTrue(trust.require_self_certified)
            self.assertFalse(trust.pinned_observer_keys)

            receipt = make_service_receipt(
                self.SECRET,
                observer,
                "peer:6883",
                bytes_served=4096,
                release_id="rel",
                layer_index=0,
                layer_sha256=sha,
                signing_key=key.signing_key,
                pubkey=key.public_hex,
            )
            self.assertIsNotNone(
                verify_service_receipt(receipt, self.SECRET, trust=trust, proof_checker=checker)
            )
            item = make_attestation(
                self.SECRET,
                observer,
                "peer:6883",
                successes=10,
                bytes_served=4096,
                release_id="rel",
                layer_index=0,
                layer_sha256=sha,
                signing_key=key.signing_key,
                pubkey=key.public_hex,
                service_receipt=receipt,
            )
            checked = verify_attestation(
                item.to_dict(), self.SECRET, trust=trust, proof_checker=checker
            )
            self.assertIsNotNone(checked)

            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            ledger.set_trust(trust)
            ledger.set_proof_checker(checker)
            self.assertTrue(ledger.import_attestation(item.to_dict(), self.SECRET))
            reputation = ledger.reputation("peer:6883", self.SECRET)
            store.close()
            self.assertGreater(reputation, 3)

            # Без R26/R30 тот же ключ без HEX-пина не принимается.
            pinned_only = AttestationTrust(
                mode="pinned",
                trusted_observers=(observer,),
                require_service_receipt=True,
            )
            self.assertIsNone(
                verify_attestation(
                    item.to_dict(), self.SECRET, trust=pinned_only, proof_checker=checker
                )
            )
            # Подмена самосертифицированного ID не проходит.
            forged_receipt = make_service_receipt(
                self.SECRET,
                "n-" + "0" * 16,
                "peer:6883",
                bytes_served=4096,
                release_id="rel",
                layer_index=0,
                layer_sha256=sha,
                signing_key=key.signing_key,
                pubkey=key.public_hex,
            )
            self.assertIsNone(
                verify_service_receipt(
                    forged_receipt, self.SECRET, trust=trust, proof_checker=checker
                )
            )

    def test_r31_credit_voucher_signature_replay_and_sequence(self) -> None:
        from torr_ai.trust.credits import make_credit_voucher, verify_credit_voucher
        from torr_ai.trust.observer_key import ObserverKey, node_id_for_pubkey
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "payer.key")
            payer = node_id_for_pubkey(key.public_hex)
            payee = "provider:6883"
            voucher = make_credit_voucher(
                self.SECRET,
                payer,
                payee,
                5.0,
                200.0,
                1,
                release_id="rel",
                layer_index=0,
                signing_key=key.signing_key,
                pubkey=key.public_hex,
            )
            checked = verify_credit_voucher(
                voucher.to_dict(),
                self.SECRET,
                payee_identities=(f"https://{payee}",),
            )
            self.assertIsNotNone(checked)
            self.assertTrue(checked.payer.startswith("n-"))

            tampered = voucher.to_dict()
            tampered["amount_cap"] = 99.0
            self.assertIsNone(
                verify_credit_voucher(
                    tampered, self.SECRET, payee_identities=(payee,)
                )
            )
            self.assertIsNone(
                verify_credit_voucher(
                    voucher.to_dict(), "other-network", payee_identities=(payee,)
                )
            )
            self.assertIsNone(
                verify_credit_voucher(
                    voucher.to_dict(), self.SECRET, payee_identities=("other:6883",)
                )
            )

            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            self.assertTrue(ledger.store_credit_voucher(voucher, "issued"))
            self.assertEqual(ledger.next_credit_voucher_seq(payer, "issued"), 2)
            self.assertTrue(
                ledger.accept_credit_voucher(
                    voucher.to_dict(), self.SECRET, payee_identities=(payee,)
                )
            )
            self.assertFalse(
                ledger.accept_credit_voucher(
                    voucher.to_dict(), self.SECRET, payee_identities=(payee,)
                )
            )
            stale = make_credit_voucher(
                self.SECRET,
                payer,
                payee,
                1.0,
                200.0,
                1,
                signing_key=key.signing_key,
                pubkey=key.public_hex,
                nonce="fresh-but-old-seq",
            )
            self.assertFalse(
                ledger.accept_credit_voucher(
                    stale.to_dict(), self.SECRET, payee_identities=(payee,)
                )
            )
            nxt = make_credit_voucher(
                self.SECRET,
                payer,
                payee,
                1.0,
                200.0,
                2,
                signing_key=key.signing_key,
                pubkey=key.public_hex,
            )
            self.assertTrue(
                ledger.accept_credit_voucher(
                    nxt.to_dict(), self.SECRET, payee_identities=(payee,)
                )
            )
            self.assertEqual(len(ledger.credit_vouchers(payer, "accepted")), 2)
            store.close()

    def test_r31_layer_transfer_requires_signed_credit_voucher(self) -> None:
        from torr_ai.inference.node import (
            LayerNodeServer,
            LayerSource,
            NodeUnavailable,
            RemoteLayerClient,
            layer_sha256,
        )
        from torr_ai.trust.observer_key import ObserverKey, node_id_for_pubkey
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            for layer in manifest.layers:
                layer.sha256 = layer_sha256(manifest.release_id, layer)
            sign_manifest(manifest, signer)
            key = ObserverKey(Path(tmp) / "payer.key")
            payer = node_id_for_pubkey(key.public_hex)
            settings = Settings(
                mesh_secret=self.SECRET,
                layer_node_tls=False,
                enable_credits=True,
                credit_vouchers_enabled=True,
                sybil_guard_enabled=False,
            )
            provider_store = StateStore(Path(tmp) / "provider.db")
            consumer_store = StateStore(Path(tmp) / "consumer.db")
            provider_ledger = ReputationLedger(provider_store.conn)
            consumer_ledger = ReputationLedger(consumer_store.conn)
            provider = LayerNodeServer(
                settings,
                "provider-node",
                {manifest.release_id: LayerSource(manifest)},
                ledger=provider_ledger,
            )
            provider.start(port=0)
            try:
                client = RemoteLayerClient(
                    settings, consumer_ledger, node_id=payer, observer_key=key
                )
                data = client.fetch_layer(
                    provider.address,
                    manifest.release_id,
                    0,
                    manifest.layers[0].sha256,
                )
                self.assertEqual(hashlib.sha256(data).hexdigest(), manifest.layers[0].sha256)
                accepted = provider_ledger.credit_vouchers(payer, "accepted")
                issued = consumer_ledger.credit_vouchers(payer, "issued")
                self.assertEqual(len(accepted), 1)
                self.assertEqual(len(issued), 1)
                self.assertEqual(accepted[0].seq, issued[0].seq)
                self.assertFalse(
                    provider_ledger.accept_credit_voucher(
                        issued[0].to_dict(),
                        self.SECRET,
                        payee_identities=(provider.node_id, provider.address),
                    )
                )
                anonymous = RemoteLayerClient(settings, consumer_ledger, node_id=payer)
                with self.assertRaises(NodeUnavailable):
                    anonymous.fetch_layer(
                        provider.address, manifest.release_id, 0, manifest.layers[0].sha256
                    )
            finally:
                provider.stop()
                provider_store.close()
                consumer_store.close()

    def test_r32_credit_checkpoint_publish_and_verify(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.swarm.dht import (
            DhtKeys,
            DhtLayerDiscovery,
            FakeDhtSession,
            SignedDhtItem,
            canonical_json,
            credit_checkpoint_salt,
            verify_credit_checkpoint,
        )
        from torr_ai.swarm.discovery import LayerDiscovery
        from torr_ai.trust.credits import make_credit_voucher
        from torr_ai.trust.observer_key import ObserverKey, node_id_for_pubkey

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "payer.key")
            payer = node_id_for_pubkey(key.public_hex)
            settings = Settings(mesh_secret="r32-secret", credit_checkpoints_enabled=True)
            bus = EventBus()
            session = FakeDhtSession()
            sender_dht = DhtLayerDiscovery(
                settings,
                LayerDiscovery(settings, node_id=payer, observer_key=key),
                bus,
                session=session,
            )
            voucher = make_credit_voucher(
                settings.mesh_secret,
                payer,
                "provider:6883",
                5.0,
                200.0,
                1,
                release_id="rel",
                layer_index=0,
                signing_key=key.signing_key,
                pubkey=key.public_hex,
            )
            self.assertTrue(
                sender_dht.publish_credit_checkpoint(voucher.to_dict(), 195.0)
            )
            reader_dht = DhtLayerDiscovery(
                settings, LayerDiscovery(settings, node_id="reader"), bus, session=session
            )
            checkpoint = reader_dht.get_credit_checkpoint(key.public_hex)
            self.assertIsNotNone(checkpoint)
            self.assertEqual(checkpoint["seq"], 1)
            self.assertEqual(
                checkpoint["last_voucher_sha256"],
                hashlib.sha256(voucher.sig.encode("utf-8")).hexdigest(),
            )
            self.assertEqual(checkpoint["payer"], payer)

            salt = credit_checkpoint_salt(key.public_hex)
            keys = DhtKeys(b"", bytes.fromhex(key.public_hex), b"")
            item = session.get(keys, salt)
            self.assertIsNotNone(item)
            forged_payload = json.loads(item.value)
            forged_payload["seq"] = 99
            forged = SignedDhtItem(
                canonical_json(forged_payload), item.seq, item.signature
            )
            self.assertIsNone(
                verify_credit_checkpoint(settings.mesh_secret, key.public_hex, forged)
            )

    def test_r32_stale_voucher_rejected_by_uninformed_provider(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.inference.node import LayerNodeServer, LayerSource, RemoteLayerClient, layer_sha256
        from torr_ai.swarm.dht import DhtLayerDiscovery, FakeDhtSession
        from torr_ai.swarm.discovery import LayerDiscovery
        from torr_ai.trust.credits import make_credit_voucher
        from torr_ai.trust.observer_key import ObserverKey, node_id_for_pubkey
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            for layer in manifest.layers:
                layer.sha256 = layer_sha256(manifest.release_id, layer)
            sign_manifest(manifest, signer)
            key = ObserverKey(Path(tmp) / "payer.key")
            payer = node_id_for_pubkey(key.public_hex)
            settings = Settings(
                mesh_secret="r32-secret",
                layer_node_tls=False,
                enable_credits=True,
                credit_checkpoints_enabled=True,
                sybil_guard_enabled=False,
            )
            bus = EventBus()
            session = FakeDhtSession()
            payer_dht = DhtLayerDiscovery(
                settings,
                LayerDiscovery(settings, node_id=payer, observer_key=key),
                bus,
                session=session,
            )
            reader_dht = DhtLayerDiscovery(
                settings, LayerDiscovery(settings, node_id="provider"), bus, session=session
            )
            lookup = lambda public_hex, timeout=2.0: reader_dht.get_credit_checkpoint(
                public_hex, timeout
            )
            stores = [StateStore(Path(tmp) / f"provider{i}.db") for i in range(3)]
            consumer_store = StateStore(Path(tmp) / "consumer.db")
            ledgers = [ReputationLedger(store.conn) for store in stores]
            consumer_ledger = ReputationLedger(consumer_store.conn)
            source = {manifest.release_id: LayerSource(manifest)}
            providers = [
                LayerNodeServer(
                    settings,
                    f"provider-{i}",
                    source,
                    ledger=ledger,
                    credit_checkpoint_lookup=lookup,
                )
                for i, ledger in enumerate(ledgers)
            ]
            for provider in providers:
                provider.start(port=0)
            try:
                client = RemoteLayerClient(
                    settings,
                    consumer_ledger,
                    node_id=payer,
                    observer_key=key,
                    credit_checkpoint_publisher=payer_dht.publish_credit_checkpoint,
                )
                first = client.fetch_layer(
                    providers[0].address,
                    manifest.release_id,
                    0,
                    manifest.layers[0].sha256,
                )
                self.assertEqual(hashlib.sha256(first).hexdigest(), manifest.layers[0].sha256)
                issued = consumer_ledger.credit_vouchers(payer, "issued")
                self.assertEqual(len(issued), 1)
                old_voucher = issued[0].to_dict()

                second = client.fetch_layer(
                    providers[1].address,
                    manifest.release_id,
                    1,
                    manifest.layers[1].sha256,
                )
                self.assertEqual(hashlib.sha256(second).hexdigest(), manifest.layers[1].sha256)
                issued = consumer_ledger.credit_vouchers(payer, "issued")
                self.assertEqual(len(issued), 2)
                self.assertEqual(issued[-1].seq, 2)

                # Третий узел не видел этот ваучер локально, но чекпоинт уже
                # указывает на seq=2, поэтому старый ваучер не проходит.
                stale = make_credit_voucher(
                    settings.mesh_secret,
                    payer,
                    providers[2].address,
                    1.0,
                    200.0,
                    1,
                    release_id=manifest.release_id,
                    layer_index=0,
                    signing_key=key.signing_key,
                    pubkey=key.public_hex,
                    nonce="stale-for-third",
                )
                self.assertFalse(
                    providers[2]._voucher_allowed(
                        stale.to_dict(), manifest.release_id, 0
                    )
                )
                fresh = make_credit_voucher(
                    settings.mesh_secret,
                    payer,
                    providers[2].address,
                    1.0,
                    200.0,
                    3,
                    release_id=manifest.release_id,
                    layer_index=1,
                    signing_key=key.signing_key,
                    pubkey=key.public_hex,
                )
                self.assertTrue(
                    payer_dht.publish_credit_checkpoint(fresh.to_dict(), 199.0)
                )
                self.assertTrue(
                    providers[2]._voucher_allowed(
                        fresh.to_dict(), manifest.release_id, 1
                    )
                )
            finally:
                for provider in providers:
                    provider.stop()
                for store in stores:
                    store.close()
                consumer_store.close()

    def test_r33_provider_spend_receipt_and_conflict(self) -> None:
        from torr_ai.trust.credits import (
            make_credit_spend_receipt,
            make_credit_voucher,
            verify_credit_spend_receipt,
        )
        from torr_ai.trust.observer_key import ObserverKey, node_id_for_pubkey
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            payer_key = ObserverKey(Path(tmp) / "payer.key")
            provider_a = ObserverKey(Path(tmp) / "provider-a.key")
            provider_b = ObserverKey(Path(tmp) / "provider-b.key")
            payer = node_id_for_pubkey(payer_key.public_hex)
            voucher = make_credit_voucher(
                self.SECRET,
                payer,
                "provider:6883",
                5.0,
                200.0,
                1,
                release_id="rel",
                layer_index=0,
                signing_key=payer_key.signing_key,
                pubkey=payer_key.public_hex,
            )
            receipt = make_credit_spend_receipt(
                self.SECRET, voucher, provider_a.signing_key
            )
            checked = verify_credit_spend_receipt(
                receipt.to_dict(),
                self.SECRET,
                expected_payer=payer,
                expected_voucher_sig=voucher.sig,
            )
            self.assertIsNotNone(checked)
            self.assertEqual(checked.provider, node_id_for_pubkey(provider_a.public_hex))
            self.assertEqual(
                checked.voucher_sha256,
                hashlib.sha256(voucher.sig.encode("utf-8")).hexdigest(),
            )
            tampered = receipt.to_dict()
            tampered["amount_cap"] = 99.0
            self.assertIsNone(
                verify_credit_spend_receipt(
                    tampered,
                    self.SECRET,
                    expected_payer=payer,
                    expected_voucher_sig=voucher.sig,
                )
            )

            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            self.assertIsNotNone(
                ledger.record_credit_spend_receipt(
                    receipt,
                    self.SECRET,
                    expected_payer=payer,
                    expected_voucher_sig=voucher.sig,
                )
            )
            self.assertFalse(ledger.credit_receipt_conflict(payer, 1))
            rival = make_credit_spend_receipt(
                self.SECRET, voucher, provider_b.signing_key
            )
            self.assertIsNotNone(
                ledger.record_credit_spend_receipt(
                    rival,
                    self.SECRET,
                    expected_payer=payer,
                    expected_voucher_sig=voucher.sig,
                )
            )
            self.assertTrue(ledger.credit_receipt_conflict(payer, 1))
            self.assertFalse(
                ledger.accept_credit_voucher(
                    voucher.to_dict(),
                    self.SECRET,
                    payee_identities=("provider:6883",),
                )
            )
            self.assertEqual(len(ledger.credit_spend_receipts(payer, 1)), 2)
            store.close()

    def test_r33_layer_transfer_returns_signed_spend_receipt(self) -> None:
        from torr_ai.inference.node import LayerNodeServer, LayerSource, RemoteLayerClient, layer_sha256
        from torr_ai.trust.observer_key import ObserverKey, node_id_for_pubkey
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            manifest = small_manifest(signer)
            for layer in manifest.layers:
                layer.sha256 = layer_sha256(manifest.release_id, layer)
            sign_manifest(manifest, signer)
            provider_key = ObserverKey(Path(tmp) / "provider.key")
            provider_id = node_id_for_pubkey(provider_key.public_hex)
            payer_key = ObserverKey(Path(tmp) / "payer.key")
            payer = node_id_for_pubkey(payer_key.public_hex)
            settings = Settings(
                mesh_secret=self.SECRET,
                layer_node_tls=False,
                enable_credits=True,
                credit_spend_receipts_enabled=True,
                sybil_guard_enabled=False,
            )
            provider_store = StateStore(Path(tmp) / "provider.db")
            consumer_store = StateStore(Path(tmp) / "consumer.db")
            provider_ledger = ReputationLedger(provider_store.conn)
            consumer_ledger = ReputationLedger(consumer_store.conn)
            provider = LayerNodeServer(
                settings,
                provider_id,
                {manifest.release_id: LayerSource(manifest)},
                ledger=provider_ledger,
                observer_key=provider_key,
            )
            provider.start(port=0)
            try:
                client = RemoteLayerClient(
                    settings, consumer_ledger, node_id=payer, observer_key=payer_key
                )
                data = client.fetch_layer(
                    provider.address,
                    manifest.release_id,
                    0,
                    manifest.layers[0].sha256,
                )
                self.assertEqual(hashlib.sha256(data).hexdigest(), manifest.layers[0].sha256)
                issued = consumer_ledger.credit_vouchers(payer, "issued")
                self.assertEqual(len(issued), 1)
                client_receipts = consumer_ledger.credit_spend_receipts(payer)
                provider_receipts = provider_ledger.credit_spend_receipts(payer)
                self.assertEqual(len(client_receipts), 1)
                self.assertEqual(len(provider_receipts), 1)
                self.assertEqual(client_receipts[0].sig, provider_receipts[0].sig)
                self.assertEqual(client_receipts[0].provider, provider_id)
                self.assertEqual(client_receipts[0].payer_seq, issued[0].seq)
                self.assertEqual(
                    client_receipts[0].voucher_sha256,
                    hashlib.sha256(issued[0].sig.encode("utf-8")).hexdigest(),
                )
            finally:
                provider.stop()
                provider_store.close()
                consumer_store.close()

    def test_voter_requirement_and_minimum_service(self) -> None:
        from torr_ai.trust.reputation import (
            AttestationTrust,
            ReputationLedger,
            make_attestation,
        )

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            ledger.set_trust(AttestationTrust(mode="secret", require_voter=True))
            item = make_attestation(
                self.SECRET, "obs-1", "peer:6883", successes=1000
            ).to_dict()
            ledger.import_attestation(item, self.SECRET)
            self.assertEqual(ledger.reputation("peer:6883", self.SECRET), 3)

            self.assertFalse(
                ledger.mark_voter(
                    "obs-1", "abc", "peer:6883", min_service_mb=1.0
                )
            )
            ledger.record_success(
                "peer:6883",
                bytes_count=2 * 1024 * 1024,
                settings=Settings(credit_per_mb=1.0),
            )
            self.assertTrue(
                ledger.mark_voter(
                    "obs-1", "abc", "peer:6883", min_service_mb=1.0
                )
            )
            self.assertGreater(ledger.reputation("peer:6883", self.SECRET), 3)
            self.assertIsNone(
                ledger.verified_voters(now=time.time() + 7200).get("obs-1")
            )
            store.close()

    def test_quorum_requires_agreeing_majority(self) -> None:
        from torr_ai.trust.reputation import (
            AttestationTrust,
            ReputationLedger,
            make_attestation,
        )

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            ledger.set_trust(AttestationTrust(mode="secret", quorum=2))
            ledger.import_attestation(
                make_attestation(
                    self.SECRET, "obs-1", "peer:6883", successes=1000
                ).to_dict(),
                self.SECRET,
            )
            self.assertEqual(ledger.reputation("peer:6883", self.SECRET), 3)

            ledger.import_attestation(
                make_attestation(
                    self.SECRET, "obs-2", "peer:6883", successes=1000
                ).to_dict(),
                self.SECRET,
            )
            self.assertGreater(ledger.reputation("peer:6883", self.SECRET), 3)

            ledger.set_trust(AttestationTrust(mode="secret", quorum=3))
            self.assertEqual(ledger.reputation("peer:6883", self.SECRET), 3)

            ledger.import_attestation(
                make_attestation(
                    self.SECRET, "obs-3", "peer:6883", failures=1000
                ).to_dict(),
                self.SECRET,
            )
            ledger.set_trust(AttestationTrust(mode="secret", quorum=2))
            self.assertGreater(ledger.reputation("peer:6883", self.SECRET), 3)
            store.close()

    def test_ledger_honours_trust_policy(self) -> None:
        from torr_ai.trust.reputation import AttestationTrust, ReputationLedger, make_attestation

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            ledger = ReputationLedger(store.conn)
            item = make_attestation(
                self.SECRET, "observer-A", "peer:6883", successes=1000
            ).to_dict()

            ledger.set_trust(AttestationTrust(mode="pinned"))
            self.assertFalse(ledger.import_attestation(item, self.SECRET))
            self.assertEqual(ledger.reputation("peer:6883", self.SECRET), 3)

            ledger.set_trust(AttestationTrust(mode="pinned", trusted_observers=("observer-A",)))
            self.assertTrue(ledger.import_attestation(item, self.SECRET))
            self.assertGreater(ledger.reputation("peer:6883", self.SECRET), 3)

            ledger.set_trust(AttestationTrust(mode="secret", blocked_observers=("observer-A",)))
            self.assertEqual(ledger.reputation("peer:6883", self.SECRET), 3)
            store.close()

    def test_ledger_imports_latest_but_bounds_influence(self) -> None:
        from torr_ai.trust.reputation import ReputationLedger, make_attestation

        with tempfile.TemporaryDirectory() as tmp:
            source_store = StateStore(Path(tmp) / "source.db")
            target_store = StateStore(Path(tmp) / "target.db")
            source = ReputationLedger(source_store.conn)
            target = ReputationLedger(target_store.conn)
            settings = Settings(credit_per_mb=1.0)
            source.record_success(
                "peer:6883",
                node_id="peer-A",
                bytes_count=20 * 1024 * 1024,
                served=True,
                settings=settings,
            )
            attestation = source.attestation_for("peer:6883", self.SECRET, "observer-A")
            self.assertIsNotNone(attestation)
            self.assertTrue(
                target.import_attestation(attestation.to_dict(), self.SECRET)
            )
            self.assertEqual(len(target.attestations("peer:6883")), 1)
            self.assertGreater(
                target.reputation("peer:6883", self.SECRET),
                target.reputation("peer:6883"),
            )

            forged = attestation.to_dict()
            forged["sig"] = ""
            self.assertFalse(target.import_attestation(forged, self.SECRET))
            older = make_attestation(
                self.SECRET,
                "observer-A",
                "peer:6883",
                successes=1,
                ts=attestation.ts - 10,
            )
            self.assertFalse(target.import_attestation(older.to_dict(), self.SECRET))

            for observer in ("obs-1", "obs-2", "obs-3", "obs-4"):
                target.import_attestation(
                    make_attestation(
                        self.SECRET, observer, "peer:6883", successes=1000
                    ).to_dict(),
                    self.SECRET,
                )
            self.assertLessEqual(target.reputation("peer:6883", self.SECRET), 6)
            source_store.close()
            target_store.close()

    def test_gossip_endpoint_roundtrip(self) -> None:
        from torr_ai.inference.node import LayerNodeServer, RemoteLayerClient
        from torr_ai.trust.reputation import ReputationLedger

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                mesh_secret=self.SECRET,
                layer_node_tls=False,
                credit_per_mb=1.0,
                attestation_trust_mode="pinned",
                trusted_observers=["observer-A"],
            )
            source_store = StateStore(Path(tmp) / "source.db")
            target_store = StateStore(Path(tmp) / "target.db")
            source = ReputationLedger(source_store.conn)
            target = ReputationLedger(target_store.conn)
            source.record_success(
                "peer:6883",
                node_id="peer-A",
                bytes_count=4 * 1024 * 1024,
                served=True,
                settings=settings,
            )
            node = LayerNodeServer(settings, "observer-A", ledger=source)
            node.start(port=0)
            try:
                client = RemoteLayerClient(
                    settings,
                    target,
                    node_id="client-B",
                    local_address="127.0.0.1:9999",
                )
                accepted = client.fetch_attestations(node.address, "peer:6883")
                self.assertEqual(accepted, 1)
                self.assertGreater(
                    target.reputation("peer:6883", self.SECRET),
                    target.reputation("peer:6883"),
                )

                untrusted = RemoteLayerClient(
                    Settings(mesh_secret=self.SECRET, layer_node_tls=False),
                    target,
                    node_id="client-C",
                    local_address="127.0.0.1:9998",
                )
                self.assertEqual(
                    untrusted.fetch_attestations(node.address, "peer:6883"), 0
                )
            finally:
                node.stop()
                source_store.close()
                target_store.close()


class DiscoveryTests(unittest.TestCase):
    def test_signed_advertisement_and_forgery(self) -> None:
        from torr_ai.swarm.discovery import LayerDiscovery
        from torr_ai.inference.node import hmac_hex

        settings = Settings(mesh_secret="lan-secret")
        sender = LayerDiscovery(settings, node_id="sender")
        receiver = LayerDiscovery(settings, node_id="receiver")
        payload = sender._advertisement("hf/model", [0, 1, 2], 6883)
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        info = receiver.announce(raw)
        self.assertIsNotNone(info)
        self.assertEqual(info.layers, {0, 1, 2})
        self.assertTrue(receiver.is_alive(info.address))
        self.assertEqual(len(receiver.peers("hf/model")), 1)
        payload["sig"] = hmac_hex("wrong-secret", json.dumps({k: v for k, v in payload.items() if k != "sig"}, sort_keys=True, separators=(",", ":")).encode())
        forged = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertIsNone(receiver.announce(forged))

    def test_telemetry_is_scoped_to_exact_address(self) -> None:
        from torr_ai.swarm.discovery import LayerDiscovery, LayerNodeInfo

        settings = Settings(mesh_secret="lan-secret")
        discovery = LayerDiscovery(settings, node_id="receiver")
        discovery._nodes["a"] = LayerNodeInfo(
            node_id="a",
            address="http://10.0.0.5:6883",
            release_id="model",
            layers={0},
            alive=True,
        )
        discovery._nodes["b"] = LayerNodeInfo(
            node_id="b",
            address="http://10.0.0.5:6884",
            release_id="model",
            layers={0},
            alive=True,
        )
        self.assertTrue(
            discovery.update_telemetry(
                "10.0.0.5:6883", queue_depth=3, latency_ms=7
            )
        )
        self.assertEqual(discovery._nodes["a"].queue_depth, 3)
        self.assertEqual(discovery._nodes["a"].latency_ms, 7)
        self.assertEqual(discovery._nodes["b"].queue_depth, 0)
        self.assertTrue(discovery.is_alive("https://10.0.0.5:6883"))
        self.assertFalse(discovery.is_alive("10.0.0.5:6885"))
        discovery.update_telemetry("10.0.0.5:6883", alive=False)
        self.assertFalse(discovery.is_alive("10.0.0.5:6883"))
        self.assertTrue(discovery.is_alive("10.0.0.5:6884"))

    def test_ed25519_signed_advertisement_and_tampering(self) -> None:
        from torr_ai.inference.node import hmac_hex
        from torr_ai.swarm.discovery import LayerDiscovery, _canonical
        from torr_ai.trust.observer_key import ObserverKey

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "node.key")
            settings = Settings(mesh_secret="lan-secret")
            sender = LayerDiscovery(settings, node_id="sender", observer_key=key)
            receiver = LayerDiscovery(settings, node_id="receiver")
            payload = sender._advertisement("hf/model", [0, 1], 6883)
            self.assertTrue(payload.get("node_sig"))
            self.assertEqual(payload["pubkey"], key.public_hex)
            info = receiver.announce(_canonical(payload))
            self.assertIsNotNone(info)
            self.assertEqual(info.pubkey, key.public_hex)
            self.assertEqual(info.layers, {0, 1})

            # Подмена независимой подписи при корректном HMAC не проходит.
            payload["node_sig"] = "A" * 88
            unsigned = {k: v for k, v in payload.items() if k != "sig"}
            payload["sig"] = hmac_hex(settings.mesh_secret, _canonical(unsigned))
            self.assertIsNone(receiver.announce(_canonical(payload)))

    def test_signed_ads_policy_and_pinned_keys(self) -> None:
        from torr_ai.inference.node import hmac_hex
        from torr_ai.swarm.discovery import LayerDiscovery, _canonical
        from torr_ai.trust.observer_key import ObserverKey

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "node.key")
            settings = Settings(mesh_secret="lan-secret", require_signed_node_ads=True)
            sender = LayerDiscovery(settings, node_id="sender", observer_key=key)
            legacy = LayerDiscovery(settings, node_id="legacy")
            signed = sender._advertisement("hf/model", [0], 6883)
            unsigned = legacy._advertisement("hf/model", [0], 6883)

            # Без независимой подписи объявление отвергается при включённом R25.
            legacy_receiver = LayerDiscovery(settings, node_id="receiver")
            self.assertIsNone(legacy_receiver.announce(_canonical(unsigned)))

            # Подпись без политики закрепления тоже не принимается (fail-closed).
            bare_receiver = LayerDiscovery(settings, node_id="receiver")
            self.assertIsNone(bare_receiver.announce(_canonical(signed)))

            pinned = LayerDiscovery(settings, node_id="receiver")
            pinned.set_pubkey_checker(
                lambda node_id, pubkey: node_id == "sender" and pubkey == key.public_hex
            )
            info = pinned.announce(_canonical(signed))
            self.assertIsNotNone(info)
            self.assertEqual(info.pubkey, key.public_hex)

            unpinned = LayerDiscovery(settings, node_id="receiver")
            unpinned.set_pubkey_checker(lambda node_id, pubkey: False)
            self.assertIsNone(unpinned.announce(_canonical(signed)))

            # При выключенном R25 старые HMAC-объявления остаются совместимыми.
            loose = LayerDiscovery(
                Settings(mesh_secret="lan-secret"), node_id="receiver"
            )
            self.assertIsNotNone(loose.announce(_canonical(unsigned)))

    def test_self_certified_node_id(self) -> None:
        from torr_ai.inference.node import hmac_hex
        from torr_ai.swarm.discovery import LayerDiscovery, _canonical
        from torr_ai.trust.observer_key import ObserverKey, node_id_for_pubkey

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "node.key")
            expected = node_id_for_pubkey(key.public_hex)
            self.assertTrue(expected.startswith("n-"))
            settings = Settings(
                mesh_secret="lan-secret", require_self_certified_node_ids=True
            )
            sender = LayerDiscovery(settings, observer_key=key)
            self.assertEqual(sender.node_id, expected)
            receiver = LayerDiscovery(settings, node_id="receiver")
            signed = sender._advertisement("hf/model", [0], 6883)
            info = receiver.announce(_canonical(signed))
            self.assertIsNotNone(info)
            self.assertEqual(info.node_id, expected)
            self.assertEqual(info.pubkey, key.public_hex)

            # Подпись корректна, но node_id не выводится из ключа — отказ R26.
            forged = {
                k: v
                for k, v in signed.items()
                if k not in ("sig", "node_sig")
            }
            forged["node_id"] = "spoofed-node"
            forged["node_sig"] = key.sign(_canonical(forged))
            forged["sig"] = hmac_hex(settings.mesh_secret, _canonical(forged))
            self.assertIsNone(receiver.announce(_canonical(forged)))

            # Старое HMAC-объявление без Ed25519-подписи тоже не проходит.
            legacy = LayerDiscovery(settings, node_id="legacy")._advertisement(
                "hf/model", [0], 6883
            )
            self.assertIsNone(receiver.announce(_canonical(legacy)))

            # При включённом R25 пин checker сохраняет приоритет над R26.
            strict = LayerDiscovery(
                Settings(
                    mesh_secret="lan-secret",
                    require_signed_node_ads=True,
                    require_self_certified_node_ids=True,
                ),
                node_id="receiver",
            )
            strict.set_pubkey_checker(lambda node_id, pubkey: False)
            self.assertIsNone(strict.announce(_canonical(signed)))

    def test_dht_directory_binds_node_id_to_pubkey(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.swarm.dht import (
            DhtLayerDiscovery,
            FakeDhtSession,
            build_directory,
            derive_dht_keys,
            directory_salt,
            verify_directory,
        )
        from torr_ai.swarm.discovery import LayerDiscovery
        from torr_ai.trust.observer_key import ObserverKey, node_id_for_pubkey

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "node.key")
            settings = Settings(
                mesh_secret="dht-id-secret", require_self_certified_node_ids=True
            )
            bus = EventBus()
            session = FakeDhtSession()
            release = "hf/id-model"
            sender = DhtLayerDiscovery(
                settings,
                LayerDiscovery(settings, observer_key=key, external_host="198.51.100.31"),
                bus,
                session=session,
            )
            sender.publish(release, [0], 6883, tls=False, immediate=True)

            group_keys = derive_dht_keys(settings.mesh_secret)
            salt = directory_salt(release)
            item = session.get(group_keys, salt)
            self.assertIsNotNone(item)
            entries = verify_directory(
                settings.mesh_secret,
                group_keys,
                salt,
                item,
                require_self_certified=True,
            )
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["node_id"], node_id_for_pubkey(key.public_hex))
            self.assertEqual(entries[0]["pubkey"], key.public_hex)

            reader = DhtLayerDiscovery(
                settings, LayerDiscovery(settings, node_id="reader"), bus, session=session
            )
            self.assertEqual(len(reader.lookup(release)), 1)

            # Даже со знанием mesh_secret подмена ключа в каталоге не проходит.
            other = ObserverKey(Path(tmp) / "evil.key")
            forged = build_directory(
                settings.mesh_secret,
                release,
                [
                    {
                        "node_id": node_id_for_pubkey(key.public_hex),
                        "layers": [0],
                        "ts": int(time.time()),
                        "ver": 10**12,
                        "pubkey": other.public_hex,
                    }
                ],
                version=10**12 + 1,
                require_self_certified=False,
            )
            session.put(group_keys, salt, forged)
            # Читатель без локального кэша не видит подменённый каталог.
            fresh_reader = DhtLayerDiscovery(
                settings,
                LayerDiscovery(settings, node_id="fresh-reader"),
                bus,
                session=session,
            )
            self.assertEqual(fresh_reader.lookup(release), [])
            # Кэшированный узел восстанавливается из шарда, но не с подменённым ключом.
            recovered = reader.lookup(release)
            self.assertEqual(len(recovered), 1)
            self.assertEqual(recovered[0].pubkey, key.public_hex)

    def test_directory_merge_rejects_conflicting_key(self) -> None:
        from torr_ai.swarm.dht import merge_directory_entries
        from torr_ai.trust.observer_key import ObserverKey, node_id_for_pubkey

        with tempfile.TemporaryDirectory() as tmp:
            key = ObserverKey(Path(tmp) / "node.key")
            other = ObserverKey(Path(tmp) / "other.key")
            now = int(time.time())
            node_id = node_id_for_pubkey(key.public_hex)
            good = {
                "node_id": node_id,
                "layers": [0],
                "ts": now,
                "ver": 1,
                "pubkey": key.public_hex,
            }
            bad = {
                "node_id": node_id,
                "layers": [1],
                "ts": now,
                "ver": 2,
                "pubkey": other.public_hex,
            }
            self.assertEqual(
                merge_directory_entries([good], [bad], require_self_certified=True),
                [good],
            )
            # Без R26 остаётся старое поведение: побеждает свежая версия.
            self.assertEqual(merge_directory_entries([good], [bad]), [bad])

    def test_directory_slots_survive_root_overwrite(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.swarm.dht import (
            DhtLayerDiscovery,
            FakeDhtSession,
            build_directory,
            derive_dht_keys,
            directory_slot_for,
            directory_salt,
        )
        from torr_ai.swarm.discovery import LayerDiscovery

        settings = Settings(
            mesh_secret="slots-secret", directory_slots_enabled=True
        )
        bus = EventBus()
        session = FakeDhtSession()
        release = "hf/slots-model"
        ids = ["alice", "bob"]
        while directory_slot_for(ids[1]) == directory_slot_for(ids[0]):
            ids[1] += "-x"
        for position, node_id in enumerate(ids):
            publisher = DhtLayerDiscovery(
                settings,
                LayerDiscovery(
                    settings,
                    node_id=node_id,
                    external_host=f"198.51.100.{position + 1}",
                ),
                bus,
                session=session,
            )
            publisher.publish(
                release, [position], 6880 + position, tls=False, immediate=True
            )

        group_keys = derive_dht_keys(settings.mesh_secret)
        empty_index = build_directory(
            settings.mesh_secret, release, [], version=10**12
        )
        session.put(group_keys, directory_salt(release), empty_index)

        reader = DhtLayerDiscovery(
            settings,
            LayerDiscovery(settings, node_id="reader"),
            bus,
            session=session,
        )
        nodes = reader.lookup(release)
        self.assertEqual({node.node_id for node in nodes}, set(ids))

        # Без R28 тот же перетёртый индекс не восстанавливается.
        legacy_settings = Settings(
            mesh_secret="slots-secret", directory_slots_enabled=False
        )
        legacy_reader = DhtLayerDiscovery(
            legacy_settings,
            LayerDiscovery(legacy_settings, node_id="legacy-reader"),
            bus,
            session=session,
        )
        self.assertEqual(legacy_reader.lookup(release), [])

    def test_dht_publish_and_lookup(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.swarm.dht import (
            DhtLayerDiscovery,
            FakeDhtSession,
            dht_salt,
        )
        from torr_ai.swarm.discovery import LayerDiscovery

        settings = Settings(mesh_secret="dht-secret", layer_node_host="203.0.113.7")
        discovery = LayerDiscovery(settings, node_id="sender", external_host="203.0.113.7")
        receiver = LayerDiscovery(settings, node_id="receiver")
        bus = EventBus()
        session = FakeDhtSession()
        sender = DhtLayerDiscovery(settings, discovery, bus, session=session)
        reader = DhtLayerDiscovery(settings, receiver, bus, session=session)
        sender.publish("hf/dht-model", [3, 5], 6883, immediate=True)

        item = session.get(sender.keys, dht_salt("hf/dht-model"))
        self.assertIsNotNone(item)
        nodes = reader.lookup("hf/dht-model")
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].source, "dht")
        self.assertEqual(nodes[0].ttl, 300.0)
        self.assertEqual(nodes[0].layers, {3, 5})
        self.assertIn("203.0.113.7", nodes[0].address)
        self.assertTrue(nodes[0].address.startswith("https://"))

    def test_dht_rejects_forged_and_wrong_secret(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.swarm.dht import (
            DhtLayerDiscovery,
            FakeDhtSession,
            SignedDhtItem,
            derive_dht_keys,
            dht_salt,
            verify_signed_item,
        )
        from torr_ai.swarm.discovery import LayerDiscovery

        settings = Settings(mesh_secret="dht-secret", layer_node_host="203.0.113.9")
        discovery = LayerDiscovery(settings, node_id="sender", external_host="203.0.113.9")
        receiver = LayerDiscovery(settings, node_id="receiver")
        bus = EventBus()
        session = FakeDhtSession()
        sender = DhtLayerDiscovery(settings, discovery, bus, session=session)
        sender.publish("hf/forged", [1], 6883, immediate=True)
        salt = dht_salt("hf/forged")
        good = session.get(sender.keys, salt)
        self.assertIsNotNone(good)
        self.assertTrue(verify_signed_item(sender.keys, salt, good))

        forged = SignedDhtItem(b"bad-value", good.seq, good.signature)
        self.assertFalse(verify_signed_item(sender.keys, salt, forged))
        reader = DhtLayerDiscovery(settings, receiver, bus, session=session)

        class ForgedSession(FakeDhtSession):
            def get(self, keys, salt_value, timeout=12.0):
                return forged

        forged_reader = DhtLayerDiscovery(
            settings, receiver, bus, session=ForgedSession()
        )
        self.assertEqual(forged_reader.lookup("hf/forged"), [])

        other = Settings(mesh_secret="another-secret")
        other_reader = DhtLayerDiscovery(
            other,
            LayerDiscovery(other, node_id="other"),
            bus,
            session=session,
        )
        self.assertEqual(other_reader.lookup("hf/forged"), [])
        self.assertIsNotNone(reader.lookup("hf/forged"))

    def test_dht_directory_supports_multiple_nodes_and_layers(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.swarm.dht import (
            DhtLayerDiscovery,
            FakeDhtSession,
            build_directory,
            derive_dht_keys,
            dht_salt,
            directory_salt,
            verify_signed_item,
        )
        from torr_ai.swarm.discovery import LayerDiscovery

        settings = Settings(mesh_secret="dht-dir-secret")
        bus = EventBus()
        session = FakeDhtSession()
        alice = DhtLayerDiscovery(
            settings,
            LayerDiscovery(settings, node_id="alice", external_host="198.51.100.1"),
            bus,
            session=session,
        )
        bob = DhtLayerDiscovery(
            settings,
            LayerDiscovery(settings, node_id="bob", external_host="198.51.100.2"),
            bus,
            session=session,
        )
        alice.publish("hf/dir-model", [0, 1], 6883, immediate=True)
        bob.publish("hf/dir-model", [1, 2], 6884, immediate=True)
        reader = DhtLayerDiscovery(
            settings,
            LayerDiscovery(settings, node_id="reader"),
            bus,
            session=session,
        )

        all_nodes = reader.lookup("hf/dir-model")
        self.assertEqual(len(all_nodes), 2)
        self.assertEqual(
            {tuple(sorted(node.layers)) for node in all_nodes},
            {(0, 1), (1, 2)},
        )
        self.assertEqual(len(reader.lookup("hf/dir-model", 0)), 1)
        self.assertEqual(len(reader.lookup("hf/dir-model", 2)), 1)
        self.assertEqual(reader.lookup("hf/dir-model", 9), [])

        group_keys = derive_dht_keys(settings.mesh_secret)
        catalog_salt = directory_salt("hf/dir-model")
        self.assertNotEqual(catalog_salt, dht_salt("hf/dir-model"))
        directory = session.get(group_keys, catalog_salt)
        self.assertIsNotNone(directory)
        self.assertTrue(verify_signed_item(group_keys, catalog_salt, directory))
        payload = json.loads(directory.value)
        self.assertEqual(payload["v"], 2)
        self.assertGreater(payload["ver"], 0)
        self.assertIsNotNone(session.get(bob.node_keys, catalog_salt))
        self.assertIsNotNone(session.get(group_keys, dht_salt("hf/dir-model")))

        forged = build_directory(
            "wrong-secret",
            "hf/dir-model",
            [{"node_id": "evil", "layers": [0], "ts": int(time.time())}],
        )
        session.put(group_keys, catalog_salt, forged)
        self.assertEqual(reader.lookup("hf/dir-model"), [])

    def test_directory_merge_prefers_newer_version(self) -> None:
        from torr_ai.swarm.dht import merge_directory_entries

        now = int(time.time())
        old = {"node_id": "x", "layers": [0], "ts": now - 10, "ver": 1}
        new = {"node_id": "x", "layers": [1], "ts": now, "ver": 2}
        stale = {"node_id": "y", "layers": [2], "ts": now - 400, "ver": 99}
        self.assertEqual(merge_directory_entries([old, stale], [new]), [new])

    def test_dht_directory_recovers_node_from_shard(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.swarm.dht import (
            DhtLayerDiscovery,
            FakeDhtSession,
            derive_dht_keys,
            directory_salt,
        )
        from torr_ai.swarm.discovery import LayerDiscovery

        settings = Settings(mesh_secret="shard-secret")
        bus = EventBus()
        session = FakeDhtSession()
        release = "hf/shard-model"

        alice = DhtLayerDiscovery(
            settings,
            LayerDiscovery(settings, node_id="alice", external_host="198.51.100.21"),
            bus,
            session=session,
        )
        bob = DhtLayerDiscovery(
            settings,
            LayerDiscovery(settings, node_id="bob", external_host="198.51.100.22"),
            bus,
            session=session,
        )
        alice.publish(release, [0], 6883, immediate=True)
        stale_index = session.get(
            derive_dht_keys(settings.mesh_secret), directory_salt(release)
        )
        bob.publish(release, [1], 6884, immediate=True)
        # Проигравшая параллельная запись вернула индекс к состоянию «только alice».
        self.assertIsNotNone(stale_index)
        session.put(
            derive_dht_keys(settings.mesh_secret),
            directory_salt(release),
            stale_index.value,
        )

        reader_discovery = LayerDiscovery(settings, node_id="reader")
        reader_discovery.announce(bob.discovery.advertisement_bytes(release, [1], 6884))
        reader = DhtLayerDiscovery(settings, reader_discovery, bus, session=session)
        self.assertEqual(
            {node.node_id for node in reader.lookup(release)}, {"alice", "bob"}
        )

    def test_dht_fallback_when_session_unavailable(self) -> None:
        from unittest import mock

        from torr_ai.core.events import EventBus
        from torr_ai.swarm import dht as dht_module
        from torr_ai.swarm.dht import DhtLayerDiscovery
        from torr_ai.swarm.discovery import LayerDiscovery

        settings = Settings(mesh_secret="offline")
        bus = EventBus()
        discovery = LayerDiscovery(settings, node_id="offline-node")
        service = DhtLayerDiscovery(settings, discovery, bus)
        with mock.patch.object(
            dht_module, "LibtorrentDhtSession", side_effect=RuntimeError("нет сети")
        ):
            self.assertIsNone(service._ensure_session())
            service.publish("hf/offline", [0], 6883)
            self.assertEqual(service.lookup("hf/offline"), [])
        service.stop()


def bep19_torrent_bytes(urls: list[str], path: str = "tiny.gguf", size: int = 256, piece_size: int = 64) -> bytes:
    """Детерминированный .torrent с BEP19 url-list для тестов."""
    from torr_ai.swarm.bep19 import encode_bencode

    piece_count = max(1, (size + piece_size - 1) // piece_size)
    digest = hashlib.sha1(b"TorrAi BEP19 fixture").digest()
    info = {
        b"name": b"bep19",
        b"piece length": piece_size,
        b"pieces": digest * piece_count,
        b"length": size,
    }
    if path:
        info[b"files"] = [{b"length": size, b"path": [part.encode("utf-8") for part in path.split("/")]}]
        info.pop(b"length")
    root = {
        b"info": info,
        b"url-list": [url.encode("utf-8") for url in urls],
        b"comment": b"TorrAi BEP19 test",
    }
    return encode_bencode(root)


class Bep19Tests(unittest.TestCase):
    def test_torrent_summary_reads_bep19_url_list(self) -> None:
        from torr_ai.swarm.bep19 import decode_bencode, encode_bencode, torrent_summary

        data = bep19_torrent_bytes(
            ["http://example/tiny.gguf", "http://mirror/base"], size=256, piece_size=64
        )
        summary = torrent_summary(data)
        self.assertEqual(summary.total_size, 256)
        self.assertEqual(summary.piece_size, 64)
        self.assertEqual(summary.files[0].path, "tiny.gguf")
        self.assertEqual(
            summary.webseeds, ["http://example/tiny.gguf", "http://mirror/base"]
        )
        root = decode_bencode(data)
        self.assertEqual(
            summary.infohash,
            hashlib.sha1(encode_bencode(root[b"info"])).hexdigest(),
        )

    def test_libtorrent_backend_exposes_bep19_and_manifest_seeds(self) -> None:
        from torr_ai.swarm.backend import LibtorrentSwarm

        with tempfile.TemporaryDirectory() as tmp:
            torrent_path = Path(tmp) / "bep19.torrent"
            torrent_path.write_bytes(
                bep19_torrent_bytes(["http://example/tiny.gguf"], size=256, piece_size=64)
            )
            manifest = Manifest(
                release_id="hf/bep19",
                name="BEP19",
                total_size=256,
                piece_size=64,
                files=[FileInfo("tiny.gguf", 256, 5, 0, 3)],
                webseeds=["http://example/extra.bin"],
            )
            entry = TorrentEntry(manifest=manifest, path=tmp)
            backend = LibtorrentSwarm(
                Settings(listen_port=0, max_peers=5, use_real_libtorrent=True)
            )
            try:
                backend.add(entry, str(torrent_path))
                backend.add_web_seeds(entry.id, ["http://example/extra.bin"])
                handle = backend._handles[entry.id]
                seeds = set(handle.url_seeds())
                self.assertIn("http://example/tiny.gguf", seeds)
                self.assertIn("http://example/extra.bin", seeds)
            finally:
                backend.shutdown()


class WebSeedTests(unittest.TestCase):
    RELEASE = "hf/webseed"

    @classmethod
    def _layer_bytes(cls, layer: LayerInfo) -> bytes:
        digest = hashlib.sha256(
            f"{cls.RELEASE}:{layer.index}:{layer.name}".encode("utf-8")
        ).digest()
        return (digest * ((layer.size // len(digest)) + 1))[: layer.size]

    @classmethod
    def _fixture(cls):
        from torr_ai.storage.cache import build_synthetic_layer_map

        piece_size = 64
        layers = build_synthetic_layer_map(4 * piece_size, piece_size, 4)
        parts = []
        for layer in layers:
            data = cls._layer_bytes(layer)
            layer.sha256 = hashlib.sha256(data).hexdigest()
            parts.append(data)
        payload = b"".join(parts)
        manifest = Manifest(
            release_id=cls.RELEASE,
            name="Web-seed тест",
            total_size=len(payload),
            piece_size=piece_size,
            files=[FileInfo("tiny.gguf", len(payload), 5, 0, len(layers) - 1)],
            layers=layers,
        )
        return manifest, payload

    @staticmethod
    def _start_server(payload: bytes, manifest: Manifest):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args) -> None:
                pass

            def do_GET(self) -> None:
                if self.path.startswith("/layers/"):
                    try:
                        index = int(self.path.rsplit("/", 1)[-1].split(".")[0])
                        body = WebSeedTests._layer_bytes(manifest.layers[index])
                    except (ValueError, IndexError):
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path != "/tiny.gguf":
                    self.send_error(404)
                    return
                range_header = self.headers.get("Range", "")
                if range_header.startswith("bytes="):
                    start_text, end_text = range_header[6:].split("-", 1)
                    start = int(start_text)
                    end = int(end_text) if end_text else len(payload) - 1
                    body = payload[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                else:
                    body = payload
                    self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread

    def test_webseed_candidate_range_uses_layer_offset(self) -> None:
        """TEST-03: Range кандидата = [offset, offset+size), не весь кусок."""
        from torr_ai.core.models import LayerInfo, Manifest, TorrentEntry
        from torr_ai.swarm.webseed import WebSeedClient

        manifest = Manifest(
            release_id="hf/offset",
            name="offset",
            total_size=2048,
            piece_size=1024 * 1024,
            files=[FileInfo("model/tiny.gguf", 2048)],
            layers=[
                LayerInfo(0, "tok_embeddings.weight", 976, 0, 0, offset=0),
                LayerInfo(1, "blk.0.attn_norm.weight", 416, 0, 0, offset=976),
            ],
        )
        entry = TorrentEntry(manifest=manifest)
        client = WebSeedClient(Settings(webseed_urls=["http://127.0.0.1:9/base"]))
        self.assertEqual(client.candidates(entry, 1)[0].byte_range, (976, 1391))
        self.assertEqual(client.candidates(entry, 0)[0].byte_range, (0, 975))

    def test_webseed_range_and_template_with_hash_check(self) -> None:
        from torr_ai.swarm.webseed import WebSeedClient

        manifest, payload = self._fixture()
        entry = TorrentEntry(manifest=manifest)
        server, thread = self._start_server(payload, manifest)
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            client = WebSeedClient(Settings(webseed_urls=[base]))
            self.assertEqual(
                client.fetch_layer(entry, 1, manifest.layers[1].sha256),
                self._layer_bytes(manifest.layers[1]),
            )
            self.assertIsNone(client.fetch_layer(entry, 1, "0" * 64))

            client = WebSeedClient(Settings(webseed_urls=[base + "/layers/{index}.bin"]))
            self.assertEqual(
                client.fetch_layer(entry, 2, manifest.layers[2].sha256),
                self._layer_bytes(manifest.layers[2]),
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_webseed_client_uses_bep19_file_url(self) -> None:
        from torr_ai.swarm.webseed import WebSeedClient

        manifest, payload = self._fixture()
        server, thread = self._start_server(payload, manifest)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                torrent_path = Path(tmp) / "webseed.torrent"
                torrent_path.write_bytes(
                    bep19_torrent_bytes(
                        [f"http://127.0.0.1:{server.server_address[1]}/tiny.gguf"],
                        size=len(payload),
                        piece_size=manifest.piece_size,
                    )
                )
                entry = TorrentEntry(manifest=manifest)
                client = WebSeedClient(
                    Settings(webseed_urls=[]),
                    torrent_path=lambda _release_id: torrent_path,
                )
                self.assertEqual(
                    client.urls(manifest, entry),
                    [f"http://127.0.0.1:{server.server_address[1]}/tiny.gguf"],
                )
                self.assertEqual(
                    client.fetch_layer(entry, 2, manifest.layers[2].sha256),
                    self._layer_bytes(manifest.layers[2]),
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_service_saves_bep19_torrent_and_downloads(self) -> None:
        from torr_ai.app.settings_store import SettingsStore

        manifest, payload = self._fixture()
        server, thread = self._start_server(payload, manifest)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                config = Settings(
                    data_dir=tmp,
                    use_real_libtorrent=False,
                    webseed_urls=[],
                    webseeds_enabled=True,
                )
                SettingsStore(Path(tmp) / "settings.json").save(config)
                service = ApplicationService(data_dir=tmp)
                try:
                    data = bep19_torrent_bytes(
                        [f"http://127.0.0.1:{server.server_address[1]}/tiny.gguf"],
                        size=len(payload),
                        piece_size=manifest.piece_size,
                    )
                    signed = sign_manifest(manifest, service.signer)
                    entry = service.add_torrent(signed, torrent_bytes=data)
                    self.assertTrue(service.storage.torrent_path(entry.id).exists())
                    self.assertIn(
                        f"http://127.0.0.1:{server.server_address[1]}/tiny.gguf",
                        service.webseeds.urls(signed, entry),
                    )
                    self.assertEqual(service.download_from_webseeds(entry, max_layers=1), [0])
                finally:
                    service.store.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_webseed_download_writes_to_cache(self) -> None:
        manifest, payload = self._fixture()
        server, thread = self._start_server(payload, manifest)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                service = ApplicationService(data_dir=tmp)
                service.settings.webseed_urls = [
                    f"http://127.0.0.1:{server.server_address[1]}"
                ]
                entry = service.add_torrent(sign_manifest(manifest, service.signer))
                try:
                    self.assertEqual(service.download_from_webseeds(entry, max_layers=1), [0])
                    self.assertEqual(entry.pieces[0], PieceStatus.VERIFIED)
                    target = Path(entry.path) / "tiny.gguf"
                    self.assertEqual(
                        target.read_bytes()[: manifest.piece_size],
                        self._layer_bytes(manifest.layers[0]),
                    )
                finally:
                    service.store.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


class DhtLayerLoadTests(unittest.TestCase):
    SECRET = "dht-load-secret"

    def _setup(self):
        from torr_ai.app.settings_store import SettingsStore
        from torr_ai.core.events import EventBus
        from torr_ai.inference.node import LayerNodeServer, LayerSource, layer_sha256
        from torr_ai.swarm.dht import DhtLayerDiscovery, FakeDhtSession
        from torr_ai.swarm.discovery import LayerDiscovery

        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        config = Settings(
            data_dir=tmp,
            mesh_secret=self.SECRET,
            layer_node_dht=True,
            layer_node_tls=False,
            layer_node_enabled=False,
            webseeds_enabled=False,
            use_real_libtorrent=False,
            discovery_enabled=False,
            reputation_gossip_enabled=False,
        )
        SettingsStore(Path(tmp) / "settings.json").save(config)
        service = ApplicationService(data_dir=tmp)
        self.addCleanup(service.store.close)

        manifest = small_manifest(service.signer)
        manifest.files[0].piece_end = manifest.total_size // manifest.piece_size - 1
        for layer in manifest.layers:
            layer.sha256 = layer_sha256(manifest.release_id, layer)
        sign_manifest(manifest, service.signer)

        server = LayerNodeServer(
            Settings(mesh_secret=self.SECRET, layer_node_tls=False, data_dir=tmp),
            "alice",
            {manifest.release_id: LayerSource(manifest)},
        )
        server.start(port=0)
        self.addCleanup(server.stop)

        session = FakeDhtSession()
        self.addCleanup(session.stop)
        publisher = DhtLayerDiscovery(
            Settings(mesh_secret=self.SECRET, layer_node_tls=False),
            LayerDiscovery(
                Settings(mesh_secret=self.SECRET, layer_node_tls=False),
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
        entry = service.add_torrent(manifest)
        return service, manifest, entry

    def test_verification_refreshed_after_full_dht_download(self) -> None:
        """TEST-02: после полной докачки verification.ok, а не stale Invalid."""
        service, _manifest, entry = self._setup()
        fetched = service.download_from_dht(entry, max_layers=99, refresh=True)
        self.assertEqual(sorted(fetched), [0, 1, 2, 3])
        self.assertTrue(
            all(piece == PieceStatus.VERIFIED for piece in entry.pieces),
            entry.pieces,
        )
        self.assertIsNotNone(entry.verification)
        self.assertTrue(entry.verification.ok, entry.verification)
        self.assertEqual(entry.status, ModelStatus.READY)

    def test_critical_layers_loaded_first_from_dht(self) -> None:
        from torr_ai.inference.node import synthetic_layer_bytes

        service, manifest, entry = self._setup()
        self.assertTrue(all(piece == PieceStatus.MISSING for piece in entry.pieces))
        fetched = service.download_from_dht(entry, max_layers=2, refresh=True)
        self.assertEqual(fetched, [0, 3])
        self.assertEqual(entry.layers_ready, 2)
        target = Path(entry.path) / "model.gguf"
        data = target.read_bytes()
        for index in fetched:
            layer = manifest.layers[index]
            offset = (layer.piece_start - manifest.files[0].piece_start) * manifest.piece_size
            self.assertEqual(
                data[offset : offset + len(synthetic_layer_bytes(manifest.release_id, layer))],
                synthetic_layer_bytes(manifest.release_id, layer),
            )

    def test_dht_download_rejects_wrong_sha256(self) -> None:
        service, manifest, entry = self._setup()
        for layer in manifest.layers:
            layer.sha256 = "0" * 64
        self.assertEqual(service.download_from_dht(entry, max_layers=2, refresh=True), [])
        self.assertEqual(entry.layers_ready, 0)


class ApiTests(unittest.TestCase):
    def test_openai_compatible_endpoint(self) -> None:
        import urllib.request

        from torr_ai.inference.api import ApiServer

        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            service.settings.api_port = 0
            service.settings.capability_mode = "all"
            service.start()
            entry = service.add_torrent(small_manifest(service.signer), defer_verify=True)
            service.settings.inference_mode = "openai"
            service.gateway.set_mode("openai")

            class MediaAdapter:
                """Тестовый адаптер: проверяет проводку медиа-эндпоинтов API."""

                def stream(self, prompt, params, settings, cancel, route, plan=None, attachments=None, task="chat", history=None):
                    from torr_ai.core.models import GenerationStats
                    from torr_ai.core.multimodal import ChatAttachment, MediaKind
                    from torr_ai.inference.adapters import GenerationChunk

                    if task == "image":
                        yield GenerationChunk(
                            text="",
                            done=True,
                            media=[
                                ChatAttachment(
                                    MediaKind.IMAGE,
                                    "image.png",
                                    "image/png",
                                    data=b"\x89PNG\r\n\x1a\n" + b"\0" * 8,
                                )
                            ],
                        )
                    elif task == "audio":
                        yield GenerationChunk(
                            text="",
                            done=True,
                            media=[
                                ChatAttachment(
                                    MediaKind.AUDIO,
                                    "speech.wav",
                                    "audio/wav",
                                    data=b"RIFF" + b"\0" * 16,
                                )
                            ],
                        )
                    else:
                        yield GenerationChunk(
                            text="ok", done=True, stats=GenerationStats(tokens=1)
                        )

            service.gateway.adapter = MediaAdapter()
            server = ApiServer(service.settings, service.gateway, lambda: service.entries)
            server.start()
            port = server.server.server_address[1]
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=5) as response:
                    payload = json.loads(response.read())
                self.assertTrue(payload["data"])
                self.assertTrue(payload["data"][0]["capabilities"]["text"])
                self.assertIn("image", payload["data"][0]["input_modalities"] + payload["data"][0]["output_modalities"])
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/status", timeout=5) as response:
                    status = json.loads(response.read())
                self.assertIn("credits", status)
                self.assertIn("require_signed_node_ads", status)
                self.assertIn("require_self_certified_node_ids", status)
                self.assertIn("directory_slots_enabled", status)
                self.assertIn("attestation_require_service_receipt", status)
                self.assertGreaterEqual(status["credits"], 0)
                self.assertIn("storage", status["orchestrator"])
                release_id = service.entries[0].id
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/v1/orchestrator/state?release_id={release_id}",
                    timeout=5,
                ) as response:
                    orchestration = json.loads(response.read())
                self.assertTrue(orchestration["enabled"])
                self.assertEqual(orchestration["release_id"], release_id)
                for key in ("layers", "peers", "routes", "node", "storage", "download_queue"):
                    self.assertIn(key, orchestration)
                body = json.dumps({"model": service.entries[0].id, "messages": [{"role": "user", "content": "тест"}], "stream": False}).encode()
                request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/chat/completions",
                    data=body,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    completion = json.loads(response.read())
                self.assertIn("choices", completion)
                self.assertTrue(completion["choices"][0]["message"]["content"])

                image_body = json.dumps({"model": service.entries[0].id, "prompt": "кот"}).encode()
                image_request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/images/generations",
                    data=image_body,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(image_request, timeout=10) as response:
                    image_payload = json.loads(response.read())
                self.assertTrue(image_payload["data"])
                self.assertTrue(base64.b64decode(image_payload["data"][0]["b64_json"]).startswith(b"\x89PNG"))

                speech_body = json.dumps({"model": service.entries[0].id, "input": "привет"}).encode()
                speech_request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/audio/speech",
                    data=speech_body,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(speech_request, timeout=10) as response:
                    audio_payload = response.read()
                self.assertTrue(audio_payload.startswith(b"RIFF"))
            finally:
                server.stop()
                service.shutdown()


class AutoConfigTests(unittest.TestCase):
    def test_auto_profile_applies_safe_defaults(self) -> None:
        from torr_ai.core.autoconfig import apply_auto_settings

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=tmp)
            summary = apply_auto_settings(
                settings,
                quota_gb=42,
                speed="moderate",
                resources="low",
                mode="distributed",
                remote=False,
                api=False,
            )
            self.assertEqual(settings.quota_gb, 42)
            self.assertEqual((settings.download_limit_kbps, settings.upload_limit_kbps), (2048, 1024))
            self.assertEqual(settings.llama_server_args, "-c 2048 -ngl 0")
            self.assertEqual(settings.unload_idle_minutes, 5)
            self.assertEqual(settings.capability_mode, "auto")
            self.assertFalse(settings.remote_nodes_allowed)
            self.assertFalse(settings.api_enabled)
            self.assertTrue(settings.simple_mode)
            self.assertIn("ОЗУ", summary)

    def test_settings_roundtrip_keeps_simple_mode(self) -> None:
        from torr_ai.app.settings_store import SettingsStore

        with tempfile.TemporaryDirectory() as tmp:
            store = SettingsStore(Path(tmp) / "settings.json")
            settings = store.load()
            self.assertTrue(settings.simple_mode)
            settings.speed_profile = "slow"
            settings.resource_profile = "high"
            settings.remote_nodes_allowed = False
            store.save(settings)
            loaded = store.load()
            self.assertEqual(loaded.speed_profile, "slow")
            self.assertEqual(loaded.resource_profile, "high")
            self.assertFalse(loaded.remote_nodes_allowed)


class ChatTests(unittest.TestCase):
    def test_gateway_blocks_unverified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            store = StateStore(service.storage.state_db)
            from torr_ai.inference.adapters import RuntimeManager
            from torr_ai.inference.gateway import ChatGateway

            gateway = ChatGateway(service.settings, store, RuntimeManager(service.settings))
            session = gateway.new_session("test")
            manifest = small_manifest(service.signer)
            entry = TorrentEntry(manifest=manifest, pieces=[PieceStatus.MISSING] * 8)
            output: list[str] = []
            handle = gateway.stream(session, "тест", entry, [], lambda c: output.append(c.text))
            deadline = time.time() + 2
            while time.time() < deadline and not output:
                time.sleep(0.02)
            self.assertTrue(handle.cancel_event.is_set())
            self.assertTrue(output)
            self.assertIn("R13", output[0])
            store.close()
            service.shutdown()

    def test_ready_model_streams_complete_answer(self) -> None:
        from torr_ai.inference.adapters import RuntimeManager
        from torr_ai.inference.gateway import ChatGateway

        helper = RealForwardTests("test_real_forward_local_layers_stream_tokens")
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            source = Path(tmp) / "real.gguf"
            layers = helper._write_real_gguf(source)
            size = source.stat().st_size
            manifest = sign_manifest(
                Manifest(
                    release_id="test/ready-real",
                    name="Готовая реальная модель",
                    total_size=size,
                    piece_size=size,
                    files=[FileInfo("model.gguf", size)],
                    layers=layers,
                ),
                service.signer,
            )
            entry = service.add_torrent(manifest, defer_verify=True)
            target = Path(entry.path) / manifest.files[0].path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
            service._verify_queue = [entry.id]
            service._background_verify_loop()
            self.assertTrue(entry.verification.ok, entry.verification.reasons)

            store = StateStore(service.storage.state_db)
            gateway = ChatGateway(
                service.settings, store, RuntimeManager(service.settings)
            )
            session = gateway.new_session(entry.id)
            session.params.max_tokens = 3
            session.params.system_prompt = ""
            chunks: list = []
            handle = gateway.stream(
                session, "hi", entry, [], chunks.append
            )
            deadline = time.time() + 5
            while time.time() < deadline and not any(c.done for c in chunks):
                time.sleep(0.02)
            answer = "".join(chunk.text for chunk in chunks if not chunk.done)
            self.assertEqual(answer, "hihihi")
            self.assertNotIn("запуск заблокирован", answer)
            self.assertFalse(handle.cancel_event.is_set())
            self.assertTrue(any(chunk.done for chunk in chunks))
            store.close()
            service.shutdown()

    def test_startup_verification_marks_downloaded_model_ready(self) -> None:
        """Полностью скачанная модель должна стать готовой после рестарта.

        ``progress`` и куски не хранятся в SQLite, поэтому при старте их нужно
        восстановить из файлов: иначе R13/R8 блокируют чат при 0% прогресса.
        """
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            manifest = small_manifest(service.signer)
            entry = service.add_torrent(manifest, defer_verify=True)
            self.assertEqual(entry.progress, 0.0)
            self.assertEqual(len(entry.pieces), 8)
            self.assertTrue(all(piece == PieceStatus.MISSING for piece in entry.pieces))

            service._verify_queue = [entry.id]
            service._background_verify_loop()

            self.assertTrue(entry.verification.ok, entry.verification.reasons)
            self.assertEqual(entry.status, ModelStatus.READY)
            self.assertGreaterEqual(entry.progress, 0.999)
            self.assertTrue(all(piece == PieceStatus.VERIFIED for piece in entry.pieces))
            plan = build_plan(entry, [], service.settings)
            self.assertTrue(plan.ready, plan.reason)
            service.shutdown()

    def test_startup_verification_keeps_partial_model_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            manifest = small_manifest(service.signer)
            entry = service.add_torrent(manifest, defer_verify=True)
            target = Path(entry.path) / manifest.files[0].path
            target.write_bytes(b"\0" * (manifest.total_size // 2))

            service._verify_queue = [entry.id]
            service._background_verify_loop()

            self.assertFalse(entry.verification.ok)
            self.assertEqual(entry.status, ModelStatus.PARTIAL)
            self.assertLess(entry.progress, 0.999)
            self.assertFalse(build_plan(entry, [], service.settings).ready)
            service.shutdown()

    def test_pending_url_import_is_visible_and_removable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            manifest = Manifest(
                release_id="local/pending-url",
                name="Загружаемая модель",
                total_size=0,
                files=[],
            )
            entry = TorrentEntry(
                manifest=manifest,
                status=ModelStatus.DOWNLOADING,
                progress=0.42,
            )
            service._pending_entries[entry.id] = entry
            self.assertIs(service.entry(entry.id), entry)
            self.assertEqual(service.entries[0].id, entry.id)
            service.remove_torrent(entry.id)
            self.assertIsNone(service.entry(entry.id))
            self.assertNotIn(entry.id, [item.id for item in service.entries])
            service.shutdown()

    def test_node_loss_cancels_generation(self) -> None:
        from torr_ai.app.state import StateStore
        from torr_ai.core.models import VerificationVerdict
        from torr_ai.inference.adapters import RuntimeManager
        from torr_ai.inference.gateway import ChatGateway

        class FakeDiscovery:
            def __init__(self) -> None:
                self.alive = True

            def is_alive(self, address: str) -> bool:
                return self.alive

        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            settings = service.settings
            store = StateStore(service.storage.state_db)
            gateway = ChatGateway(settings, store, RuntimeManager(settings))
            discovery = FakeDiscovery()
            gateway.set_discovery(discovery)

            class SlowAdapter:
                """Медленный адаптер: даёт watcher'у время заметить потерю узла."""

                def stream(self, prompt, params, settings, cancel, route, plan=None, attachments=None, task="chat", history=None):
                    from torr_ai.inference.adapters import GenerationChunk

                    for _ in range(40):
                        if cancel.is_set():
                            break
                        time.sleep(0.05)
                        yield GenerationChunk(text="t")
                    yield GenerationChunk(text="", done=True)

            gateway.adapter = SlowAdapter()
            signer = service.signer
            manifest = small_manifest(signer)
            entry = TorrentEntry(
                manifest=manifest,
                pieces=[PieceStatus.MISSING, PieceStatus.MISSING] + [PieceStatus.VERIFIED] * 6,
                verification=VerificationVerdict("Verified", signer.public_hex[:12], True, True),
            )
            session = gateway.new_session(entry.id)
            output: list[str] = []

            def disable() -> None:
                time.sleep(0.2)
                discovery.alive = False

            threading.Thread(target=disable, daemon=True).start()
            handle = gateway.stream(
                session,
                "тест",
                entry,
                [PeerInfo("10.0.0.5:6881", layers=[0, 1, 2, 3], latency_ms=1.0)],
                lambda chunk: output.append(chunk.text),
            )
            deadline = time.time() + 4
            while time.time() < deadline and not handle.cancel_event.is_set():
                time.sleep(0.05)
            self.assertTrue(handle.cancel_event.is_set())
            self.assertIn("R16", "".join(output))
            store.close()
            service.shutdown()

    def test_state_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.sqlite3")
            session = store.create_session("Сессия", "x")
            from torr_ai.core.models import ChatMessage

            store.append_message(session.id, ChatMessage("user", "привет"))
            store.append_message(session.id, ChatMessage("assistant", "здравствуй"))
            loaded = store.session(session.id) if hasattr(store, "session") else gateway_session(store, session.id)
            self.assertEqual(len(loaded.messages), 2)
            self.assertEqual(loaded.messages[1].content, "здравствуй")
            store.close()

    def test_delete_session_removes_history(self) -> None:
        from torr_ai.core.models import ChatMessage
        from torr_ai.inference.adapters import RuntimeManager
        from torr_ai.inference.gateway import ChatGateway

        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            store = StateStore(service.storage.state_db)
            gateway = ChatGateway(service.settings, store, RuntimeManager(service.settings))
            first = gateway.new_session("x")
            second = gateway.new_session("y")
            store.append_message(first.id, ChatMessage("user", "привет"))
            self.assertEqual(len(gateway.sessions()), 2)
            self.assertTrue(gateway.delete_session(first.id))
            self.assertEqual([item.id for item in gateway.sessions()], [second.id])
            self.assertEqual(store.load_messages(first.id), [])
            self.assertFalse(gateway.delete_session(first.id))
            store.close()
            service.shutdown()

    def test_delete_session_cancels_generation(self) -> None:
        from torr_ai.inference.adapters import RuntimeManager
        from torr_ai.inference.gateway import ChatGateway

        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            store = StateStore(service.storage.state_db)
            gateway = ChatGateway(service.settings, store, RuntimeManager(service.settings))

            class CancelAwareAdapter:
                def stream(self, prompt, params, settings, cancel, route, plan=None, attachments=None, task="chat", history=None):
                    cancel.wait(2)
                    return

            gateway.adapter = CancelAwareAdapter()
            session = gateway.new_session("x")
            handle = gateway.stream(session, "тест", None, [], lambda chunk: None)
            self.assertTrue(gateway.delete_session(session.id))
            self.assertTrue(handle.cancel_event.is_set())
            deadline = time.time() + 4
            while time.time() < deadline and session.id in gateway._active:
                time.sleep(0.05)
            self.assertNotIn(session.id, gateway._active)
            store.close()
            service.shutdown()

    def test_cancel_without_adapter_done_still_terminates(self) -> None:
        from torr_ai.inference.adapters import GenerationChunk, RuntimeManager
        from torr_ai.inference.gateway import ChatGateway

        class SilentCancelAdapter:
            def stream(self, prompt, params, settings, cancel, route, plan=None, attachments=None, task="chat", history=None):
                cancel.wait(2)
                return  # намеренно без финального chunk(done=True)

        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            store = StateStore(service.storage.state_db)
            gateway = ChatGateway(service.settings, store, RuntimeManager(service.settings))
            gateway.adapter = SilentCancelAdapter()
            session = gateway.new_session("x")
            chunks: list[GenerationChunk] = []
            handle = gateway.stream(session, "тест", None, [], chunks.append)
            handle.cancel()
            deadline = time.time() + 3
            while time.time() < deadline and not any(item.done for item in chunks):
                time.sleep(0.02)
            self.assertEqual(sum(1 for item in chunks if item.done), 1)
            store.close()
            service.shutdown()


def gateway_session(store: StateStore, session_id: str) -> ChatSession:
    for item in store.list_sessions():
        if item.id == session_id:
            item.messages = store.load_messages(session_id)
            return item
    raise AssertionError("сессия не найдена")


class MultimodalTests(unittest.TestCase):
    def test_capability_detection(self) -> None:
        from torr_ai.core.multimodal import detect_capabilities

        vision = detect_capabilities("llava-1.5")
        self.assertTrue(vision.vision)
        self.assertFalse(vision.image_output)
        image_gen = detect_capabilities("dall-e-3")
        self.assertTrue(image_gen.image_output)
        audio_in = detect_capabilities("whisper-large-v3")
        self.assertTrue(audio_in.audio_input)
        forced = detect_capabilities("llama3", override="multimodal")
        self.assertTrue(forced.vision and forced.audio_input)
        declared = detect_capabilities(
            "unknown",
            metadata={
                "input_modalities": ["text", "image"],
                "output_modalities": ["text", "audio"],
            },
        )
        self.assertTrue(declared.vision and declared.audio_output)
        self.assertEqual(declared.source, "metadata")

    def test_fetch_openai_capabilities(self) -> None:
        from torr_ai.core import multimodal

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(
                    {
                        "data": [
                            {
                                "id": "gpt-4o",
                                "input_modalities": ["text", "image"],
                                "output_modalities": ["text"],
                            }
                        ]
                    }
                ).encode("utf-8")

        original = multimodal.urllib.request.urlopen
        multimodal.urllib.request.urlopen = lambda url, timeout=None: FakeResponse()
        try:
            caps = multimodal.fetch_openai_capabilities("http://127.0.0.1:1/v1", "gpt-4o")
        finally:
            multimodal.urllib.request.urlopen = original
        self.assertIsNotNone(caps)
        self.assertTrue(caps.vision)
        self.assertEqual(caps.source, "metadata")

    def test_attachment_content_parts_and_parsing(self) -> None:
        from torr_ai.core.multimodal import (
            ChatAttachment,
            MediaKind,
            attachment_to_content_part,
            parse_content_parts,
        )

        image = ChatAttachment(MediaKind.IMAGE, "cat.png", "image/png", data=b"png-bytes")
        audio = ChatAttachment(MediaKind.AUDIO, "voice.wav", "audio/wav", data=b"wav-bytes")
        image_part = attachment_to_content_part(image)
        self.assertEqual(image_part["type"], "image_url")
        self.assertTrue(image_part["image_url"]["url"].startswith("data:image/png;base64,"))
        audio_part = attachment_to_content_part(audio)
        self.assertEqual(audio_part["type"], "input_audio")
        self.assertNotIn("data:", audio_part["input_audio"]["data"])

        with tempfile.TemporaryDirectory() as tmp:
            content = [
                {"type": "text", "text": "опиши"},
                image_part,
                {
                    "type": "input_audio",
                    "input_audio": {"data": base64.b64encode(b"wav-bytes").decode(), "format": "wav"},
                },
            ]
            text, parts = parse_content_parts(content, tmp)
            self.assertEqual(text, "опиши")
            self.assertEqual(len(parts), 2)
            self.assertTrue(all(Path(item.path).exists() for item in parts))

    def test_distributed_adapter_rejects_media_tasks(self) -> None:
        from torr_ai.inference.adapters import DistributedAdapter

        chunks = list(
            DistributedAdapter(None).stream(
                "картинка", ChatParams(), Settings(), threading.Event(), [], task="image"
            )
        )
        self.assertEqual(len(chunks), 1)
        self.assertTrue(chunks[0].done)
        self.assertTrue(chunks[0].error)
        self.assertEqual(chunks[0].error_code, "unsupported_task")

    def test_state_roundtrip_with_media(self) -> None:
        from torr_ai.core.models import ChatMessage
        from torr_ai.core.multimodal import ChatAttachment, MediaKind

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.sqlite3")
            session = store.create_session("Мультимода", "x")
            attachment = ChatAttachment(
                MediaKind.IMAGE, "photo.png", "image/png", data=b"png", size=3
            ).ensure_saved(Path(tmp) / "media")
            media = ChatAttachment(
                MediaKind.AUDIO, "answer.wav", "audio/wav", data=b"wav", size=3
            ).ensure_saved(Path(tmp) / "media")
            store.append_message(session.id, ChatMessage("user", "что это", attachments=[attachment]))
            store.append_message(session.id, ChatMessage("assistant", "готово", media=[media]))
            loaded = store.load_messages(session.id)
            self.assertEqual(loaded[0].attachments[0].name, "photo.png")
            self.assertEqual(loaded[1].media[0].name, "answer.wav")
            self.assertEqual(loaded[0].attachments[0].read_bytes(), b"png")
            store.close()

    def test_gateway_persists_attachments_and_media(self) -> None:
        from torr_ai.core.models import ChatMessage
        from torr_ai.core.multimodal import ChatAttachment, MediaKind
        from torr_ai.inference.adapters import RuntimeManager
        from torr_ai.inference.gateway import ChatGateway, GenerationHandle

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=tmp)
            store = StateStore(Path(tmp) / "state.sqlite3")
            gateway = ChatGateway(settings, store, RuntimeManager(settings))
            session = gateway.new_session("x")
            attachment = ChatAttachment(MediaKind.IMAGE, "in.png", "image/png", data=b"in")
            handle = GenerationHandle()
            handle.media.append(ChatAttachment(MediaKind.AUDIO, "out.wav", "audio/wav", data=b"out"))
            gateway.save_exchange(session, "посмотри", "ок", handle, [attachment])
            loaded = store.load_messages(session.id)
            self.assertEqual(len(loaded), 2)
            self.assertEqual(loaded[0].attachments[0].name, "in.png")
            self.assertEqual(loaded[1].media[0].name, "out.wav")
            self.assertTrue(Path(loaded[0].attachments[0].path).exists())
            self.assertTrue(Path(loaded[1].media[0].path).exists())
            store.close()

    def test_openai_request_includes_multimodal_parts(self) -> None:
        from torr_ai.core.models import ChatMessage
        from torr_ai.core.multimodal import ChatAttachment, MediaKind
        from torr_ai.inference.adapters import OpenAICompatAdapter

        captured: list[urllib.request.Request] = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                return iter(
                    [
                        b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n',
                        b"data: [DONE]\n\n",
                    ]
                )

        def fake_urlopen(request, timeout=None):
            captured.append(request)
            return FakeResponse()

        original = adapters_module.urllib.request.urlopen
        adapters_module.urllib.request.urlopen = fake_urlopen
        try:
            adapter = OpenAICompatAdapter("http://127.0.0.1:11434/v1", "test-vl")
            attachment = ChatAttachment(MediaKind.IMAGE, "cat.png", "image/png", data=b"png")
            chunks = list(
                adapter.stream(
                    "что видно",
                    ChatParams(),
                    Settings(remote_layer_timeout_ms=100),
                    threading.Event(),
                    [],
                    attachments=[attachment],
                    history=[ChatMessage("user", "привет")],
                )
            )
        finally:
            adapters_module.urllib.request.urlopen = original
        self.assertEqual(chunks[0].text, "ok")
        body = json.loads(captured[0].data)
        self.assertEqual(body["messages"][1]["content"], "привет")
        last = body["messages"][-1]["content"]
        self.assertIsInstance(last, list)
        self.assertEqual(last[1]["type"], "image_url")


class RuntimeTimeoutTests(unittest.TestCase):
    def test_http_timeout_is_independent_from_layer_timeout(self) -> None:
        from torr_ai.inference.adapters import OpenAICompatAdapter

        adapter = OpenAICompatAdapter("http://127.0.0.1:11434/v1", "llama3")
        self.assertEqual(adapter._timeout(Settings(runtime_request_timeout_ms=120_000)), 120.0)
        legacy = Settings()
        legacy.runtime_request_timeout_ms = 0
        self.assertEqual(adapter._timeout(legacy), 33.0)

    def test_self_api_loop_is_rejected_before_request(self) -> None:
        from torr_ai.inference.adapters import OpenAICompatAdapter

        settings = Settings(api_enabled=True, api_port=8080)
        adapter = OpenAICompatAdapter("http://127.0.0.1:8080/v1", "llama3")
        chunks = list(adapter.stream("привет", ChatParams(), settings, threading.Event(), []))
        self.assertEqual(len(chunks), 1)
        self.assertIn("зациклился", chunks[0].text)
        self.assertTrue(chunks[0].done)
        self.assertFalse(
            OpenAICompatAdapter("http://127.0.0.1:11434/v1", "llama3")._is_own_api(settings)
        )

    def test_timeout_error_has_actionable_hint(self) -> None:
        import torr_ai.inference.adapters as adapters_module
        from torr_ai.inference.adapters import OpenAICompatAdapter

        original = adapters_module.urllib.request.urlopen

        def fake_urlopen(*args, **kwargs):
            raise TimeoutError("timed out")

        adapters_module.urllib.request.urlopen = fake_urlopen
        try:
            adapter = OpenAICompatAdapter("http://127.0.0.1:11434/v1", "llama3")
            chunks = list(
                adapter.stream(
                    "привет",
                    ChatParams(),
                    Settings(runtime_request_timeout_ms=300_000),
                    threading.Event(),
                    [],
                )
            )
        finally:
            adapters_module.urllib.request.urlopen = original
        self.assertIn("Таймаут рантайма", chunks[0].text)
        self.assertIn("http://127.0.0.1:11434/v1/chat/completions", chunks[0].text)
        self.assertIn("300 с", chunks[0].text)


class DhtKeyRefreshTests(unittest.TestCase):
    def test_refresh_keys_recomputes_dht_identity(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.swarm.dht import (
            DhtLayerDiscovery,
            derive_dht_keys,
            derive_node_dht_keys,
        )
        from torr_ai.swarm.discovery import LayerDiscovery

        settings = Settings(mesh_secret="before", layer_node_dht=False)
        discovery = LayerDiscovery(settings, node_id="node-a", external_host="127.0.0.1")
        dht = DhtLayerDiscovery(settings, discovery, EventBus())
        original_keys = dht.keys
        original_node_keys = dht.node_keys

        settings.mesh_secret = "after"
        discovery.node_id = "node-b"
        dht.refresh_keys()

        self.assertEqual(dht.keys, derive_dht_keys("after"))
        self.assertEqual(dht.node_keys, derive_node_dht_keys("after", "node-b"))
        self.assertNotEqual(dht.keys, original_keys)
        self.assertNotEqual(dht.node_keys, original_node_keys)


class BundlePackTests(unittest.TestCase):
    """Пакер бандла «модель + код агента»."""

    @staticmethod
    def _service(tmp: str, **overrides):
        from torr_ai.app.settings_store import SettingsStore

        params = dict(
            data_dir=tmp,
            use_real_libtorrent=False,
            layer_node_enabled=False,
            layer_node_dht=False,
            discovery_enabled=False,
            reputation_gossip_enabled=False,
            api_enabled=False,
            webseeds_enabled=False,
        )
        params.update(overrides)
        SettingsStore(Path(tmp) / "settings.json").save(Settings(**params))
        return ApplicationService(data_dir=tmp)

    def _sources(self, tmp: str) -> tuple[Path, Path]:
        source = Path(tmp) / "bundle-src"
        model = source / "model.gguf"
        model.parent.mkdir(parents=True)
        model.write_bytes(bytes(range(256)) * 10240)
        agent = source / "agent-code"
        agent.mkdir()
        (agent / "agent.py").write_text("print('agent')\n", encoding="utf-8")
        (agent / "config.json").write_text('{"name": "local"}\n', encoding="utf-8")
        (agent / ".env").write_text("SECRET=1\n", encoding="utf-8")
        cache = agent / "__pycache__"
        cache.mkdir()
        (cache / "agent.cpython-311.pyc").write_bytes(b"junk")
        return model, agent

    def test_bundle_pack_signs_verifies_and_publishes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            model, agent = self._sources(tmp)
            service = self._service(tmp)
            try:
                entry = service.pack_bundle(
                    release_id="local/bundle-test",
                    name="Bundle Test",
                    model_path=model,
                    agent_path=agent,
                    piece_mb=1,
                    layers=4,
                )
                manifest = entry.manifest
                self.assertEqual(manifest.kind, "bundle")
                self.assertEqual([item.kind for item in manifest.components], ["model", "agent"])
                paths = {info.path for info in manifest.files}
                self.assertIn("model/model.gguf", paths)
                self.assertIn("agent/agent.py", paths)
                self.assertIn("agent/config.json", paths)
                self.assertNotIn("agent/.env", paths)
                self.assertNotIn("agent/__pycache__/agent.cpython-311.pyc", paths)
                self.assertTrue(manifest.piece_hashes)
                self.assertTrue(all(layer.sha256 for layer in manifest.layers))
                self.assertTrue(entry.verification.ok, entry.verification.reasons)
                ok, errors = service.verify_pieces(entry.id)
                self.assertTrue(ok, errors)
                torrent_file = service.storage.torrent_path(entry.id)
                self.assertTrue(torrent_file.exists(), torrent_file)
                from torr_ai.swarm.bep19 import torrent_summary

                summary = torrent_summary(torrent_file.read_bytes())
                self.assertEqual(summary.name, Path(entry.path).name)
                self.assertEqual(summary.infohash, manifest.infohash)
                self.assertEqual(summary.total_size, manifest.total_size)
                self.assertEqual(summary.piece_size, manifest.piece_size)
                self.assertEqual(
                    [item.path for item in summary.files],
                    [item.path for item in manifest.files],
                )
                self.assertEqual(
                    len(summary.piece_hashes), len(manifest.piece_hashes)
                )
                self.assertTrue(service.seed_from_cache(entry.id))
                published = service.publish_release(entry.id, consent=True)
                self.assertEqual(published.kind, "bundle")
                self.assertEqual(
                    published.components[0].sha256, manifest.components[0].sha256
                )
                self.assertTrue(service.verify(published).ok)
                roundtrip = Manifest.from_dict(published.to_dict())
                self.assertEqual(roundtrip.components[1].kind, "agent")
                self.assertTrue(service.signer.verify(roundtrip, roundtrip.signature))
            finally:
                service.store.close()

    def test_tampered_bundle_component_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            model, agent = self._sources(tmp)
            service = self._service(tmp)
            try:
                entry = service.pack_bundle(
                    release_id="local/bundle-tamper",
                    name="Bundle Tamper",
                    model_path=model,
                    agent_path=agent,
                    piece_mb=1,
                    layers=4,
                )
                tampered = Manifest.from_dict(entry.manifest.to_dict())
                tampered.components[1].sha256 = "0" * 64
                sign_manifest(tampered, service.signer)
                verdict = service.verify(tampered)
                self.assertFalse(verdict.ok)
                self.assertTrue(
                    any("компонента" in reason for reason in verdict.reasons),
                    verdict.reasons,
                )
            finally:
                service.store.close()

    def test_plain_model_manifest_stays_backwards_compatible(self) -> None:
        manifest = Manifest(release_id="legacy/model", name="legacy")
        data = manifest.to_dict(with_signature=False)
        self.assertNotIn("kind", data)
        self.assertNotIn("components", data)


class UrlImportTests(unittest.TestCase):
    """Импорт модели по ссылке: подпись, раскладка торрента и частичная загрузка."""

    @staticmethod
    def _service(tmp: str, **overrides):
        from torr_ai.app.settings_store import SettingsStore

        params = dict(
            data_dir=tmp,
            use_real_libtorrent=False,
            layer_node_enabled=False,
            layer_node_dht=False,
            discovery_enabled=False,
            reputation_gossip_enabled=False,
            api_enabled=False,
            webseeds_enabled=False,
        )
        params.update(overrides)
        SettingsStore(Path(tmp) / "settings.json").save(Settings(**params))
        return ApplicationService(data_dir=tmp)

    def test_local_import_marks_pieces_verified_and_publish_hashes_layers(self) -> None:
        """TEST-01: swarm.add не должен затирать VERIFIED куски локального импорта."""
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(source)
            service = self._service(tmp)
            try:
                entry = service.import_model(str(source), name="Tiny", piece_mb=1, layers=3)
                self.assertTrue(entry.pieces)
                self.assertTrue(
                    all(piece == PieceStatus.VERIFIED for piece in entry.pieces),
                    entry.pieces,
                )
                published = service.publish_release(entry.id, consent=True)
                self.assertTrue(all(layer.sha256 for layer in published.layers))
            finally:
                service.store.close()

    def test_url_partial_import_keeps_tensor_ranges_sparse(self) -> None:
        """TEST-09: частичный импорт — sparse-файл с диапазонами тензоров."""
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(source)
            original = source.read_bytes()
            payload = original + b"\xab" * (3 * 1024 * 1024)
            server, thread = _serve_payload(payload, path="/tiny.gguf")
            url = f"http://127.0.0.1:{server.server_address[1]}/tiny.gguf"
            service = self._service(tmp)
            try:
                entry = service.import_model_from_url(
                    url,
                    name="Sparse",
                    release_id="local/url/sparse",
                    piece_mb=1,
                    layers=3,
                    max_size_gb=0.002,
                    allow_partial=True,
                )
                self.assertEqual(entry.status, ModelStatus.PARTIAL)
                target = Path(entry.path) / entry.manifest.files[0].path
                data = target.read_bytes()
                self.assertEqual(len(data), len(payload))
                self.assertEqual(data[: len(original)], original)
                self.assertEqual(set(data[len(original) + 1000 : len(original) + 1010]), {0})
            finally:
                _stop_payload_server(server, thread)
                service.store.close()

    def test_local_partial_import_keeps_tensor_ranges_sparse(self) -> None:
        """TEST-11: лимит для локального файла даёт sparse-кусочек, не полный файл."""
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(source)
            original = source.read_bytes()
            source.write_bytes(original + b"\xab" * (3 * 1024 * 1024))
            total = source.stat().st_size
            service = self._service(tmp)
            try:
                entry = service.import_model(
                    str(source), name="SparseLocal", piece_mb=1, layers=3, max_size_gb=0.002
                )
                self.assertEqual(entry.status, ModelStatus.PARTIAL)
                target = Path(entry.path) / entry.manifest.files[0].path
                data = target.read_bytes()
                self.assertEqual(len(data), total)
                self.assertEqual(data[: len(original)], original)
                self.assertEqual(set(data[len(original) + 1000 : len(original) + 1010]), {0})
            finally:
                service.store.close()

    def test_url_import_cancel_cleans_part_file(self) -> None:
        """ERR-01: отменённый URL-импорт не оставляет .part/.probe файлов."""
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(source)
            server, thread = _serve_payload(source.read_bytes(), path="/tiny.gguf")
            url = f"http://127.0.0.1:{server.server_address[1]}/tiny.gguf"
            service = self._service(tmp)
            try:
                with self.assertRaises(RuntimeError):
                    service.import_model_from_url(
                        url,
                        name="Cancel",
                        release_id="local/url/cancel",
                        piece_mb=1,
                        layers=3,
                        cancel_cb=lambda: True,
                    )
                leftovers = [
                    p for p in Path(tmp).rglob("*") if p.is_file() and p.suffix in (".part", ".probe")
                ]
                self.assertEqual(leftovers, [])
            finally:
                _stop_payload_server(server, thread)
                service.store.close()

    def test_partial_entry_survives_restart_as_partial(self) -> None:
        """ERR-01: sparse-partial после перезапуска — PARTIAL с частью VERIFIED."""
        from tests.simulate_process import wait_until

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(source)
            original = source.read_bytes()
            payload = original + b"\xab" * (1024 * 1024) + b"\x00" * (2 * 1024 * 1024)
            server, thread = _serve_payload(payload, path="/tiny.gguf")
            url = f"http://127.0.0.1:{server.server_address[1]}/tiny.gguf"
            service = self._service(tmp)
            try:
                entry = service.import_model_from_url(
                    url,
                    name="SparseRestart",
                    release_id="local/url/sparse-restart",
                    piece_mb=1,
                    layers=3,
                    max_size_gb=0.002,
                    allow_partial=True,
                )
                self.assertEqual(entry.status, ModelStatus.PARTIAL)
            finally:
                _stop_payload_server(server, thread)
                service.store.close()
            restarted = self._service(tmp)
            try:
                restarted.start()
                wait_until(
                    lambda: (e := restarted.entry("local/url/sparse-restart")) is not None
                    and e.status == ModelStatus.PARTIAL,
                    timeout=20,
                    label="partial after restart",
                )
                entry2 = restarted.entry("local/url/sparse-restart")
                self.assertTrue(any(p == PieceStatus.VERIFIED for p in entry2.pieces), entry2.pieces)
                self.assertTrue(any(p != PieceStatus.VERIFIED for p in entry2.pieces), entry2.pieces)
            finally:
                restarted.shutdown()
                restarted.store.close()

    def test_failed_background_url_import_not_persisted(self) -> None:
        """ERR-02: placeholder фонового импорта не пишется в БД при ошибке."""
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp)
            try:
                rid = service.start_url_import_background(
                    "http://127.0.0.1:1/model.gguf", name="GhostFail"
                )
                deadline = time.time() + 15
                while time.time() < deadline:
                    pending = service.entry(rid)
                    if pending is not None and pending.status == ModelStatus.ERROR:
                        break
                    time.sleep(0.1)
                else:
                    self.fail("background import did not reach ERROR state")
                ids = [m.release_id for m in service.store.load_torrents()]
                self.assertNotIn(rid, ids)
            finally:
                service.store.close()

    def test_startup_purges_ghost_placeholder_and_loads_over_quota(self) -> None:
        """ERR-02: старт вычищает пустые placeholder-записи и грузит релизы без квотного гейта."""
        from tests.simulate_process import wait_until

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(source)
            service = self._service(tmp)
            try:
                entry = service.import_model(str(source), name="Tiny", piece_mb=1, layers=3)
                real_id = entry.id
                ghost = TorrentEntry(
                    manifest=Manifest(
                        release_id="local/url/ghost",
                        name="ghost",
                        total_size=0,
                        files=[],
                        layers=[],
                    ),
                    path="",
                    status=ModelStatus.DOWNLOADING,
                )
                service.store.save_torrent(ghost)
            finally:
                service.store.close()
            restarted = self._service(tmp, quota_gb=0.0000001)
            try:
                restarted.start()
                wait_until(
                    lambda: restarted.entry(real_id) is not None,
                    timeout=20,
                    label="entry loaded over quota",
                )
                self.assertIsNone(restarted.entry("local/url/ghost"))
                ids = [m.release_id for m in restarted.store.load_torrents()]
                self.assertNotIn("local/url/ghost", ids)
                self.assertIn(real_id, ids)
            finally:
                restarted.shutdown()
                restarted.store.close()

    def test_reserve_repeated_does_not_double_count(self) -> None:
        """ERR-02: повторный reserve полной копии не считает свои байты дважды."""
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=tmp, quota_gb=(15 * 1024 * 1024) / 1024**3)
            storage = StorageManager(settings)
            manifest = Manifest(
                release_id="test/reserve-model",
                name="Reserve",
                total_size=10 * 1024 * 1024,
                piece_size=1024 * 1024,
                files=[FileInfo("model/model.gguf", 10 * 1024 * 1024)],
                layers=[],
            )
            storage.reserve(manifest)
            self.assertEqual(storage.missing_bytes(manifest), 0)
            storage.reserve(manifest)  # раньше: required(10МиБ)+used(10МиБ) > квоты 15МиБ

    def test_url_import_builds_signed_multi_file_torrent(self) -> None:
        from torr_ai.swarm.bep19 import torrent_summary

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(source)
            payload = source.read_bytes()
            server, thread = _serve_payload(payload, "/tiny.gguf")
            url = f"http://127.0.0.1:{server.server_address[1]}/tiny.gguf"
            service = self._service(tmp)
            try:
                entry = service.import_model_from_url(
                    url,
                    name="Tiny",
                    release_id="local/url/tiny",
                    piece_mb=1,
                    layers=4,
                    allow_partial=False,
                )
                manifest = entry.manifest
                self.assertEqual(entry.status, ModelStatus.READY)
                self.assertTrue(entry.verification.ok, entry.verification.reasons)
                self.assertTrue(manifest.infohash)
                # infohash обязан попасть в подпись (FIX-03).
                self.assertTrue(service.signer.verify(manifest, manifest.signature))
                self.assertTrue(service.verify(manifest).ok)
                # Настоящая карта слоёв GGUF, а не синтетическая заглушка (FIX-06).
                self.assertTrue(
                    any("blk." in layer.name or "embed" in layer.name for layer in manifest.layers),
                    [layer.name for layer in manifest.layers],
                )
                # Файл лежит в раскладке релиза, торрент описывает ту же раскладку.
                self.assertEqual(Path(entry.path).name, "snapshots")
                self.assertEqual(
                    (Path(entry.path) / "model" / "tiny.gguf").read_bytes(), payload
                )
                torrent = service.storage.torrent_path(entry.id)
                summary = torrent_summary(torrent.read_bytes())
                self.assertEqual(summary.name, "snapshots")
                self.assertEqual(summary.infohash, manifest.infohash)
                self.assertEqual(summary.total_size, len(payload))
                self.assertEqual(
                    [item.path for item in summary.files], ["model/tiny.gguf"]
                )
                self.assertEqual(len(summary.piece_hashes), len(manifest.piece_hashes))
            finally:
                service.store.close()
                _stop_payload_server(server, thread)

    def test_partial_url_import_keeps_full_manifest(self) -> None:
        from torr_ai.swarm.bep19 import torrent_summary

        payload = bytes(range(256)) * 16
        server, thread = _serve_payload(payload, "/big.gguf")
        url = f"http://127.0.0.1:{server.server_address[1]}/big.gguf"
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp)
            try:
                entry = service.import_model_from_url(
                    url,
                    name="Big",
                    release_id="local/url/big",
                    max_size_gb=2048 / (1024**3),
                    piece_mb=1,
                    layers=4,
                    allow_partial=True,
                )
                manifest = entry.manifest
                self.assertEqual(entry.status, ModelStatus.PARTIAL)
                self.assertEqual(manifest.total_size, len(payload))
                self.assertEqual(manifest.files[0].size, len(payload))
                self.assertTrue(manifest.piece_hashes)
                self.assertTrue(manifest.infohash)
                self.assertTrue(service.signer.verify(manifest, manifest.signature))
                # На диске только выделенный префикс, но манифест и торрент полные.
                on_disk = Path(entry.path) / manifest.files[0].path
                self.assertEqual(on_disk.stat().st_size, 2048)
                summary = torrent_summary(
                    service.storage.torrent_path(entry.id).read_bytes()
                )
                self.assertEqual(summary.total_size, len(payload))
                self.assertEqual(summary.name, "snapshots")
                self.assertEqual(summary.infohash, manifest.infohash)
                self.assertEqual(entry.downloaded, 2048)
                self.assertAlmostEqual(entry.progress, 2048 / len(payload))
            finally:
                service.store.close()
                _stop_payload_server(server, thread)

    def test_simulated_swarm_sets_enum_status(self) -> None:
        manifest = Manifest(
            release_id="sim/status",
            name="Sim",
            total_size=1000,
            piece_size=100,
        )
        entry = TorrentEntry(
            manifest=manifest,
            status=ModelStatus.DOWNLOADING,
            downloaded=990,
            progress=0.99,
            pieces=[PieceStatus.MISSING] * 10,
        )
        with tempfile.TemporaryDirectory() as tmp:
            swarm = SimulatedSwarm(Settings(data_dir=tmp, use_real_libtorrent=False))
            swarm.add(entry)
            swarm._items[entry.id]["peers"] = [
                PeerInfo(address="10.0.0.1", ul_speed=1_000_000)
            ]
            swarm._items[entry.id]["last"] = time.time() - 0.2
            swarm.tick()
        self.assertEqual(entry.status, ModelStatus.READY)
        self.assertNotIn("?" * 5, entry.status.value)

    def test_runtime_manager_uses_pathlib_for_model(self) -> None:
        from torr_ai.inference.adapters import RuntimeManager

        class FakeProcess:
            def __init__(self, *args, **kwargs) -> None:
                self.args = args
                self._alive = True

            def poll(self):
                return None if self._alive else 0

            def terminate(self) -> None:
                self._alive = False

            def wait(self, timeout=None):
                return 0

            def kill(self) -> None:
                self._alive = False

        with tempfile.TemporaryDirectory() as tmp:
            # INFER-01: фейковый процесс дополнен реальным /health на порту из настроек.
            class HealthHandler(BaseHTTPRequestHandler):
                def do_GET(self):  # noqa: N802
                    body = b'{"status":"ok"}'
                    self.send_response(200 if self.path == "/health" else 404)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args):
                    pass

            health_server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
            health_thread = threading.Thread(target=health_server.serve_forever, daemon=True)
            health_thread.start()
            try:
                settings = Settings(
                    data_dir=tmp,
                    inference_mode="llama-server",
                    llama_server_path=str(Path(tmp) / "fake-llama-server.exe"),
                    llama_port=health_server.server_address[1],
                    llama_health_timeout_s=5.0,
                )
                manager = RuntimeManager(settings)
                missing = Path(tmp) / "absent.gguf"
                self.assertFalse(manager.ensure(str(missing)))
                self.assertIn("не найден", manager.last_error)

                model = Path(tmp) / "model.gguf"
                model.write_bytes(b"GGUF")
                with mock.patch.object(adapters_module.subprocess, "Popen", FakeProcess):
                    self.assertTrue(manager.ensure(str(model)), manager.last_error)
                    self.assertTrue(manager.active)
                    manager.stop()
                self.assertFalse(manager.active)

                # Реальный запуск с несуществующим бинарником не должен падать трейсбеком.
                manager2 = RuntimeManager(settings)
                self.assertFalse(manager2.ensure(str(model)))
                self.assertTrue(manager2.last_error)
                self.assertNotIn("Path", manager2.last_error)
            finally:
                health_server.shutdown()
                health_server.server_close()

class IntegrityFixesTests(unittest.TestCase):
    """Фиксы R1/R5/R6 перед упаковкой модели и кода агента."""

    @staticmethod
    def _service(tmp: str, **overrides):
        from torr_ai.app.settings_store import SettingsStore

        params = dict(
            data_dir=tmp,
            use_real_libtorrent=False,
            layer_node_enabled=False,
            layer_node_dht=False,
            discovery_enabled=False,
            reputation_gossip_enabled=False,
            api_enabled=False,
            webseeds_enabled=False,
        )
        params.update(overrides)
        config = Settings(**params)
        SettingsStore(Path(tmp) / "settings.json").save(config)
        return ApplicationService(data_dir=tmp)

    def test_piece_ranges_are_inclusive_and_clamped(self) -> None:
        self.assertEqual(list(piece_indices(2, 5, 4)), [2, 3])
        self.assertEqual(list(piece_indices(0, 3, 8)), [0, 1, 2, 3])
        layers = build_synthetic_layer_map(10, 4, 3)
        self.assertEqual([layer.size for layer in layers], [4, 4, 2])

    def test_gguf_layer_does_not_capture_next_piece(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny.gguf"
            header = bytearray(b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", 2, 0))
            for name, offset in (("tok_embeddings.weight", 0), ("blk.0.attn.weight", 64)):
                encoded = name.encode()
                header += (
                    struct.pack("<Q", len(encoded))
                    + encoded
                    + struct.pack("<I", 1)
                    + struct.pack("<Q", 4)
                    + struct.pack("<I", 2)
                    + struct.pack("<Q", offset)
                )
            data_offset = (len(header) + 31) & ~31
            payload = bytearray(data_offset + 128)
            payload[: len(header)] = header
            path.write_bytes(payload)
            layers = parse_gguf_layers(path, 32)
            self.assertEqual((layers[0].piece_start, layers[0].piece_end), (4, 5))
            self.assertEqual((layers[1].piece_start, layers[1].piece_end), (6, 7))

    def test_manifest_paths_cannot_escape_release_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for value in ("../outside", "/etc/passwd", "C:\\Windows\\x", "a/../../b"):
                self.assertFalse(is_safe_relative(value))
                with self.assertRaises(UnsafePathError):
                    safe_relative_path(tmp, value)
            target = safe_relative_path(tmp, "sub/model.gguf")
            self.assertEqual(target.parent.name, "sub")

    def test_file_sha256_from_manifest_is_verified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model.gguf"
            path.write_bytes(b"weights")
            expected = hash_file(path)
            manifest = Manifest(
                release_id="integrity/file-sha",
                name="test",
                total_size=7,
                files=[FileInfo("model.gguf", 7, sha256=expected)],
            )
            verdict = VerificationVerdict("Verified", origin=True)
            self.assertTrue(verify_release(tmp, manifest, verdict).ok)
            wrong = Manifest(
                release_id="integrity/file-sha",
                name="test",
                total_size=7,
                files=[FileInfo("model.gguf", 7, sha256="0" * 64)],
            )
            self.assertFalse(verify_release(tmp, wrong, VerificationVerdict("Verified", origin=True)).ok)

    def test_verify_pieces_detects_corruption_but_allows_missing_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first, second = b"abcd", b"EFGH"
            path = Path(tmp) / "model.bin"
            manifest = Manifest(
                release_id="integrity/pieces",
                name="test",
                total_size=8,
                piece_size=4,
                files=[FileInfo("model.bin", 8, 5, 0, 1)],
                piece_hashes=[hashlib.sha256(first).hexdigest(), hashlib.sha256(second).hexdigest()],
            )
            path.write_bytes(first)
            ok, errors = verify_pieces(tmp, manifest)
            self.assertTrue(ok, errors)  # второй кусок ещё не докачан
            path.write_bytes(first + b"XXXX")
            ok, errors = verify_pieces(tmp, manifest)
            self.assertFalse(ok)
            self.assertIn("кусок 1", errors[0])

    def test_seeding_and_publication_are_gated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp)
            try:
                manifest = small_manifest(service.signer)
                entry = service.add_torrent(manifest)
                with self.assertRaises(RuntimeError) as partial:
                    service.seed_from_cache(entry.id)
                self.assertIn("R6", str(partial.exception))
                entry.progress = 1.0
                for i in range(len(entry.pieces)):
                    entry.pieces[i] = PieceStatus.VERIFIED
                self.assertTrue(service.seed_from_cache(entry.id))
                published = service.publish_release(entry.id, consent=True)
                self.assertTrue(published.files[0].sha256)
                self.assertTrue(all(layer.sha256 for layer in published.layers))
                self.assertTrue(service.verify(published).ok)
                gated = small_manifest(service.signer)
                gated.license = "NC-1.0"
                sign_manifest(gated, service.signer)
                gated_entry = service.add_torrent(gated)
                gated_entry.progress = 1.0
                with self.assertRaises(RuntimeError) as denied:
                    service.publish_release(gated_entry.id, consent=True)
                self.assertIn("R12", str(denied.exception))
            finally:
                service.store.close()

    def test_network_layer_download_requires_signed_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, webseeds_enabled=True)
            try:
                service.settings.webseed_urls = ["http://127.0.0.1:1"]
                entry = service.add_torrent(small_manifest(service.signer))
                self.assertTrue(all(not layer.sha256 for layer in entry.manifest.layers))
                self.assertEqual(service.download_from_webseeds(entry, max_layers=1), [])
                with self.assertRaises(RuntimeError):
                    service.fetch_layer(entry, 0)
            finally:
                service.store.close()


class StorageQuotaTests(unittest.TestCase):
    """Квоты HDD/SSD, лимит на релиз и учёт уже занятого места."""

    def test_hdd_ssd_quotas_select_storage_root(self) -> None:
        from torr_ai.storage.cache import storage_root

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            hdd = Path(tmp) / "hdd"
            ssd = Path(tmp) / "ssd"
            settings = Settings(
                data_dir=str(base),
                storage_tier="hdd",
                data_dir_hdd=str(hdd),
                quota_hdd_gb=1.0,
                data_dir_ssd=str(ssd),
                quota_ssd_gb=2.0,
                quota_gb=100.0,
            )

            self.assertEqual(storage_root(settings), hdd)
            self.assertTrue(quota_ok(settings, 1024**3, 10**12)[0])
            self.assertFalse(quota_ok(settings, 1024**3 + 1, 10**12)[0])

            settings.storage_tier = "ssd"
            self.assertEqual(storage_root(settings), ssd)
            self.assertTrue(quota_ok(settings, 2 * 1024**3, 10**12)[0])
            self.assertFalse(quota_ok(settings, 2 * 1024**3 + 1, 10**12)[0])

            # 0 у выбранного tier = общая квота quota_gb.
            settings.quota_ssd_gb = 0.0
            self.assertTrue(quota_ok(settings, 50 * 1024**3, 10**12)[0])

            settings.storage_tier = "auto"
            self.assertEqual(storage_root(settings), base)

    def test_per_model_limit_and_used_space(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                data_dir=tmp,
                quota_gb=200 / 1024**3,  # ровно 200 байт для проверки used_bytes
                per_model_quota_gb=1.0,
            )
            manager = StorageManager(settings)
            other = manager.release_dir("other")
            other.mkdir(parents=True)
            (other / "model.bin").write_bytes(b"x" * 100)
            current = manager.release_dir("current")
            current.mkdir(parents=True)
            (current / "model.bin").write_bytes(b"y" * 25)

            self.assertEqual(manager.used_bytes(), 125)
            self.assertEqual(manager.used_bytes("current"), 100)

            ok, reason = quota_ok(settings, 2 * 1024**3, 10**12)
            self.assertFalse(ok)
            self.assertIn("одну модель", reason)

            settings.per_model_quota_gb = 0.0
            self.assertTrue(quota_ok(settings, 100, 10**12, used_bytes=100)[0])
            self.assertFalse(quota_ok(settings, 101, 10**12, used_bytes=100)[0])

            self.assertTrue(manager.quota_ok(75)[0])
            ok, reason = manager.quota_ok(76)
            self.assertFalse(ok)
            self.assertIn("исчерпана", reason)


class GpuArgumentTests(unittest.TestCase):
    """GPU/VRAM: авто-подбор слоёв и замена управляемых аргументов."""

    def test_explicit_gpu_override_replaces_managed_flags(self) -> None:
        from torr_ai.core.autoconfig import llama_server_args

        settings = Settings(
            gpu_device=1,
            gpu_layers=40,
            tensor_split="0.5,0.5",
            vram_budget_gb=12.0,
        )
        args = llama_server_args(
            settings, context=8192, ngl=99, base="-c 4096 -ngl 99 --threads 8"
        )
        self.assertIn("-c 8192", args)
        self.assertIn("-ngl 40", args)
        self.assertIn("--main-gpu 1", args)
        self.assertIn("--tensor-split 0.5,0.5", args)
        self.assertIn("--threads 8", args)
        self.assertNotIn("4096", args)
        self.assertEqual(args.count("-ngl"), 1)

    def test_existing_values_are_kept_without_explicit_override(self) -> None:
        from torr_ai.core.autoconfig import llama_server_args

        settings = Settings(gpu_device=-1, gpu_layers=-1)
        args = llama_server_args(settings, base="-c 4096 -ngl 12 --threads 8")
        self.assertIn("-c 4096", args)
        self.assertIn("-ngl 12", args)
        self.assertIn("--threads 8", args)
        self.assertNotIn("--main-gpu", args)

    def test_recommended_uses_detected_vram_and_budget(self) -> None:
        from torr_ai.core.autoconfig import recommended

        fake_gpu = [{"index": 0, "name": "Fake GPU", "vram_gb": 7.0}]
        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "torr_ai.core.autoconfig.detect_gpus", return_value=fake_gpu
        ), mock.patch(
            "torr_ai.core.autoconfig.system_ram_gb", return_value=32.0
        ), mock.patch(
            "torr_ai.core.autoconfig.free_disk_gb", return_value=100.0
        ):
            profile = recommended(Settings(data_dir=tmp))
            self.assertEqual(profile["gpu_name"], "Fake GPU")
            self.assertEqual(profile["ngl"], 24)  # 7 ГБ VRAM → 24 слоя

            budget = recommended(Settings(data_dir=tmp, vram_budget_gb=5.0))
            self.assertEqual(budget["ngl"], 16)  # явный бюджет 5 ГБ


def _agent_zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _serve_payload(payload: bytes, path: str = "/agent.zip"):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args) -> None:
            pass

        def do_GET(self) -> None:
            if self.path.split("?", 1)[0] != path:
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
    return server, thread


def _stop_payload_server(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2.0)


class AgentFetchTests(unittest.TestCase):
    """Агент по URL: http(s), обязательный SHA-256 и безопасная распаковка."""

    @staticmethod
    def _service(tmp: str):
        from torr_ai.app.settings_store import SettingsStore

        params = dict(
            data_dir=tmp,
            use_real_libtorrent=False,
            layer_node_enabled=False,
            layer_node_dht=False,
            discovery_enabled=False,
            reputation_gossip_enabled=False,
            api_enabled=False,
            webseeds_enabled=False,
        )
        SettingsStore(Path(tmp) / "settings.json").save(Settings(**params))
        return ApplicationService(data_dir=tmp)

    def test_fetch_verified_archive(self) -> None:
        from torr_ai.pack.fetch import fetch_agent_archive

        payload = _agent_zip(
            {
                "agent/agent.py": b"print('remote agent')\n",
                "agent/config.json": b'{"name": "remote"}\n',
            }
        )
        digest = hashlib.sha256(payload).hexdigest()
        server, thread = _serve_payload(payload)
        url = f"http://127.0.0.1:{server.server_address[1]}/agent.zip"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "agent-cache"
                result = fetch_agent_archive(url, digest, dest)
                self.assertEqual(result.sha256, digest)
                self.assertEqual(result.url, url)
                self.assertTrue((result.path / "agent.py").is_file())
                self.assertEqual(
                    (result.path / "agent.py").read_bytes(),
                    b"print('remote agent')\n",
                )
        finally:
            _stop_payload_server(server, thread)

    def test_wrong_sha_and_unsafe_paths_are_rejected(self) -> None:
        from torr_ai.pack.fetch import download_file, fetch_agent_archive

        payload = _agent_zip({"agent/agent.py": b"print('x')\n"})
        digest = hashlib.sha256(payload).hexdigest()
        server, thread = _serve_payload(payload)
        url = f"http://127.0.0.1:{server.server_address[1]}/agent.zip"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "agent-cache"
                with self.assertRaises(ValueError):
                    fetch_agent_archive(url, "0" * 64, dest)
                self.assertFalse(dest.exists())

                with self.assertRaises(ValueError):
                    download_file("file:///etc/passwd", Path(tmp) / "x")

            evil = _agent_zip({"../evil.txt": b"pwned"})
            evil_digest = hashlib.sha256(evil).hexdigest()
            evil_server, evil_thread = _serve_payload(evil, path="/evil.zip")
            evil_url = (
                f"http://127.0.0.1:{evil_server.server_address[1]}/evil.zip"
            )
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(ValueError):
                        fetch_agent_archive(evil_url, evil_digest, Path(tmp) / "evil")
                    self.assertFalse((Path(tmp) / "evil.txt").exists())
                    self.assertFalse((Path(tmp) / "evil").exists())
            finally:
                _stop_payload_server(evil_server, evil_thread)
        finally:
            _stop_payload_server(server, thread)

    def test_bundle_records_agent_url_provenance(self) -> None:
        payload = _agent_zip(
            {
                "agent/agent.py": b"print('bundled remote agent')\n",
                "agent/config.json": b"{}\n",
            }
        )
        digest = hashlib.sha256(payload).hexdigest()
        server, thread = _serve_payload(payload)
        url = f"http://127.0.0.1:{server.server_address[1]}/agent.zip"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                model = Path(tmp) / "model.gguf"
                model.write_bytes(bytes(range(256)) * 4096)
                service = self._service(tmp)
                try:
                    entry = service.pack_bundle(
                        release_id="local/bundle-agent-url",
                        name="Bundle Agent URL",
                        model_path=model,
                        agent_path="",
                        agent_url=url,
                        agent_sha256=digest,
                        piece_mb=1,
                        layers=4,
                    )
                    manifest = entry.manifest
                    agent = manifest.components[1]
                    self.assertEqual(agent.kind, "agent")
                    self.assertEqual(agent.source_url, url)
                    self.assertEqual(agent.archive_sha256, digest)
                    paths = {info.path for info in manifest.files}
                    self.assertTrue(
                        any(path.endswith("agent/agent.py") for path in paths), paths
                    )
                    self.assertTrue(entry.verification.ok, entry.verification.reasons)
                    cache = (
                        Path(service.storage.root)
                        / "state"
                        / "agent_cache"
                        / digest[:16]
                    )
                    self.assertTrue(cache.is_dir(), cache)
                finally:
                    service.store.close()
        finally:
            _stop_payload_server(server, thread)


class DownloadQueueTests(unittest.TestCase):
    """Очередь загрузок: лимит активных, приоритет и раздельная пауза."""

    @staticmethod
    def _entry(release_id: str, priority: int, added_at: float) -> TorrentEntry:
        manifest = Manifest(
            release_id=release_id,
            name=release_id,
            total_size=1024 * 1024,
            piece_size=1024 * 1024,
            files=[FileInfo("model.gguf", 1024 * 1024)],
        )
        return TorrentEntry(
            manifest=manifest, priority=priority, added_at=added_at
        )

    def test_queue_limits_and_manual_priority(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.swarm.service import SwarmService

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                data_dir=tmp,
                use_real_libtorrent=False,
                max_active_downloads=1,
                download_queue_enabled=True,
            )
            swarm = SwarmService(settings, StorageManager(settings), EventBus())
            try:
                low = self._entry("queue/low", priority=1, added_at=1.0)
                high = self._entry("queue/high", priority=9, added_at=2.0)
                swarm.add(low)
                self.assertNotEqual(low.status, ModelStatus.QUEUED)
                swarm.add(high)
                self.assertEqual(low.status, ModelStatus.QUEUED)
                self.assertNotEqual(high.status, ModelStatus.QUEUED)

                # Ручной приоритет сразу перестраивает очередь.
                swarm.set_entry_priority(low.id, 9)
                self.assertNotEqual(low.status, ModelStatus.QUEUED)
                self.assertEqual(high.status, ModelStatus.QUEUED)

                # При равном приоритете работает FIFO (low добавлен раньше).
                swarm.set_entry_priority(high.id, 9)
                self.assertNotEqual(low.status, ModelStatus.QUEUED)
                self.assertEqual(high.status, ModelStatus.QUEUED)

                swarm.set_entry_priority(low.id, 1)
                self.assertEqual(low.status, ModelStatus.QUEUED)
                self.assertNotEqual(high.status, ModelStatus.QUEUED)

                # Пауза пользователя не снимается фоновым rebalance.
                swarm.pause(high.id)
                self.assertEqual(high.status, ModelStatus.PAUSED)
                swarm.set_entry_priority(high.id, 9)
                self.assertEqual(high.status, ModelStatus.PAUSED)
            finally:
                swarm.shutdown()

    def test_queue_can_be_disabled_or_unlimited(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.swarm.service import SwarmService

        for overrides in (
            {"download_queue_enabled": False},
            {"max_active_downloads": 0},
        ):
            with tempfile.TemporaryDirectory() as tmp:
                settings = Settings(
                    data_dir=tmp,
                    use_real_libtorrent=False,
                    **overrides,
                )
                swarm = SwarmService(settings, StorageManager(settings), EventBus())
                try:
                    first = self._entry("queue/a", priority=1, added_at=1.0)
                    second = self._entry("queue/b", priority=9, added_at=2.0)
                    swarm.add(first)
                    swarm.add(second)
                    self.assertNotEqual(first.status, ModelStatus.QUEUED)
                    self.assertNotEqual(second.status, ModelStatus.QUEUED)
                finally:
                    swarm.shutdown()

    def test_priority_is_saved_and_loaded(self) -> None:
        from torr_ai.app.state import StateStore

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.sqlite3")
            try:
                entry = self._entry("queue/persisted", priority=5, added_at=1.0)
                store.save_torrent(entry)
                store.set_torrent_priority(entry.id, 9)
                self.assertEqual(
                    store.load_torrent_priorities(), {entry.id: 9}
                )
            finally:
                store.close()


class IncompleteHelpTests(unittest.TestCase):
    """Окно помощи докачке: список незавершённых релизов и догрузка слоёв."""

    @staticmethod
    def _manifest(service: ApplicationService, release_id: str = "local/incomplete") -> Manifest:
        manifest = Manifest(
            release_id=release_id,
            name="Недокачанная модель",
            total_size=4 * 1024 * 1024,
            piece_size=1024 * 1024,
            files=[FileInfo("model.gguf", 4 * 1024 * 1024, piece_end=3)],
            layers=build_synthetic_layer_map(4 * 1024 * 1024, 1024 * 1024, 4),
        )
        return sign_manifest(manifest, service.signer)

    def test_incomplete_entries_and_heal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            try:
                low = service.add_torrent(
                    self._manifest(service, "local/incomplete-low"), priority=1
                )
                high = service.add_torrent(
                    self._manifest(service, "local/incomplete-high"), priority=9
                )
                self.assertEqual(
                    [entry.id for entry in service.incomplete_entries()],
                    [high.id, low.id],
                )

                fetched_calls: list[tuple[str, int]] = []

                def fake_web(entry, max_layers=4):
                    fetched_calls.append(("web", max_layers))
                    entry.pieces[0] = PieceStatus.VERIFIED
                    entry.downloaded = entry.manifest.piece_size
                    entry.progress = 0.25
                    return [0]

                def fake_dht(entry, max_layers=8, *, refresh=False):
                    fetched_calls.append(("dht", max_layers))
                    entry.pieces[1] = PieceStatus.VERIFIED
                    entry.downloaded = 2 * entry.manifest.piece_size
                    entry.progress = 0.5
                    return [1]

                service.download_from_webseeds = fake_web
                service.download_from_dht = fake_dht
                result = service.heal_incomplete(high.id, max_layers=2)

                self.assertEqual(result["release_id"], high.id)
                self.assertEqual(result["webseed_layers"], [0])
                self.assertEqual(result["dht_layers"], [1])
                self.assertEqual(result["missing_pieces"], 2)
                self.assertAlmostEqual(result["progress"], 0.5)
                self.assertEqual(fetched_calls, [("web", 2), ("dht", 2)])
                self.assertEqual(high.pieces[0], PieceStatus.VERIFIED)
                self.assertEqual(high.pieces[1], PieceStatus.VERIFIED)
                # Докачка второй модели не должна сама запускаться.
                self.assertEqual(low.progress, 0.0)
                self.assertTrue(service.incomplete_entries())
            finally:
                service.store.close()

    def test_heal_unknown_release_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            try:
                with self.assertRaises(RuntimeError):
                    service.heal_incomplete("local/missing")
            finally:
                service.store.close()


class GenerationSchedulerTests(unittest.TestCase):
    """Очередь генерации: приоритет, FIFO, лимит сессии и отмена."""

    @staticmethod
    def _wait_for(predicate, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        raise AssertionError("timeout waiting for scheduler state")

    def test_priority_then_fifo(self) -> None:
        from torr_ai.inference.scheduler import GenerationScheduler

        scheduler = GenerationScheduler(max_concurrent=1, max_per_session=1)
        self.assertTrue(scheduler.acquire("main", 5))
        order: list[str] = []

        def worker(session_id: str, priority: int) -> None:
            acquired = scheduler.acquire(session_id, priority)
            try:
                if acquired:
                    order.append(session_id)
                    time.sleep(0.02)
            finally:
                if acquired:
                    scheduler.release(session_id)

        threads: list[threading.Thread] = []
        try:
            for position, (session_id, priority) in enumerate(
                (("first", 5), ("second", 5), ("urgent", 9)), start=1
            ):
                thread = threading.Thread(
                    target=worker, args=(session_id, priority)
                )
                thread.start()
                threads.append(thread)
                self._wait_for(lambda: scheduler.waiting() >= position)
        finally:
            scheduler.release("main")

        for thread in threads:
            thread.join(5.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(order, ["urgent", "first", "second"])

    def test_per_session_limit_is_fair(self) -> None:
        from torr_ai.inference.scheduler import GenerationScheduler

        scheduler = GenerationScheduler(max_concurrent=4, max_per_session=1)
        self.assertTrue(scheduler.acquire("a", 5))
        second_a: list[bool] = []
        thread = threading.Thread(
            target=lambda: second_a.append(scheduler.acquire("a", 5))
        )
        thread.start()
        try:
            self._wait_for(lambda: scheduler.waiting() == 1)
            # Другая сессия не должна ждать за второй запрос той же сессии.
            self.assertTrue(scheduler.acquire("b", 5))
            self.assertEqual(scheduler.running, 2)
            scheduler.release("b")
            self.assertEqual(second_a, [])
            scheduler.release("a")
            thread.join(5.0)
            self.assertFalse(thread.is_alive())
            self.assertEqual(second_a, [True])
        finally:
            if thread.is_alive():
                scheduler.release("a")
                thread.join(1.0)

    def test_waiting_request_can_be_cancelled(self) -> None:
        from torr_ai.inference.scheduler import GenerationScheduler

        scheduler = GenerationScheduler(max_concurrent=1, max_per_session=1)
        self.assertTrue(scheduler.acquire("main", 5))
        cancel = threading.Event()
        result: list[bool] = []
        thread = threading.Thread(
            target=lambda: result.append(scheduler.acquire("waiting", 5, cancel))
        )
        thread.start()
        try:
            self._wait_for(lambda: scheduler.waiting() == 1)
            cancel.set()
            thread.join(5.0)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result, [False])
            self.assertEqual(scheduler.waiting(), 0)
        finally:
            scheduler.release("main")

    def test_disabled_queue_starts_everything(self) -> None:
        from torr_ai.inference.scheduler import GenerationScheduler

        scheduler = GenerationScheduler(
            max_concurrent=1, max_per_session=1, enabled=False
        )
        self.assertTrue(scheduler.acquire("same", 5))
        self.assertTrue(scheduler.acquire("same", 5))
        self.assertEqual(scheduler.running, 2)
        scheduler.release("same")
        scheduler.release("same")
        self.assertEqual(scheduler.running, 0)


class OrchestratorTests(unittest.TestCase):
    def _entry(
        self,
        signer: Signer,
        *,
        piece_count: int = 4,
        layers: int = 4,
        release_id: str = "orch/test",
    ):
        manifest = Manifest(
            release_id=release_id,
            name="Orch",
            total_size=piece_count * 1024 * 1024,
            piece_size=1024 * 1024,
            files=[
                FileInfo(
                    path="model.bin",
                    size=piece_count * 1024 * 1024,
                    piece_start=0,
                    piece_end=piece_count - 1,
                )
            ],
            layers=[
                LayerInfo(i, f"blk.{i}", 1024 * 1024, i, i) for i in range(layers)
            ],
        )
        manifest = sign_manifest(manifest, signer)
        entry = TorrentEntry(
            manifest=manifest,
            pieces=[PieceStatus.MISSING] * piece_count,
            verification=VerificationVerdict("Verified", signer.public_hex[:12], True, True),
        )
        return entry

    def test_completeness_prefers_local_and_nearest_clone(self) -> None:
        from torr_ai.inference.orchestrator import LayerOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            entry = self._entry(signer)
            entry.pieces[0] = PieceStatus.VERIFIED
            entry.pieces[1] = PieceStatus.VERIFIED
            entry.progress = 0.5
            settings = Settings(mesh_secret="s")
            orch = LayerOrchestrator(settings)
            peers = [
                PeerInfo("near:1", layers=[2, 3], latency_ms=2.0, queue_depth=0, load=0.1),
                PeerInfo("far:1", layers=[2, 3], latency_ms=40.0, queue_depth=1, load=0.2),
            ]
            plan = orch.plan_route(entry, peers)
            self.assertTrue(plan.ready)
            self.assertEqual(plan.local_layers, [0, 1])
            self.assertEqual(plan.remote_layers, [2, 3])
            self.assertTrue(all(hop.node == "near:1" for hop in plan.route if hop.remote))

    def test_reroute_on_failed_clone(self) -> None:
        from torr_ai.inference.orchestrator import LayerOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            entry = self._entry(signer)
            settings = Settings(mesh_secret="s")
            orch = LayerOrchestrator(settings)
            peers = [
                PeerInfo("a:1", layers=[0, 1, 2, 3], latency_ms=2.0),
                PeerInfo("b:1", layers=[0, 1, 2, 3], latency_ms=5.0),
            ]
            plan = orch.plan_route(entry, peers)
            self.assertEqual(plan.remote_node(0), "a:1")
            orch.mark_failure("a:1", "timeout")
            rebuilt = orch.reroute(entry, peers, plan, failed_nodes={"a:1"})
            self.assertTrue(rebuilt.ready)
            self.assertTrue(all(hop.node != "a:1" for hop in rebuilt.route if hop.remote))

    def test_replication_equalizes_rare_layers(self) -> None:
        from torr_ai.inference.orchestrator import LayerOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            entry = self._entry(signer, layers=4)
            settings = Settings(mesh_secret="s", layer_replication_target=2)
            orch = LayerOrchestrator(settings)
            peers = [
                PeerInfo("p1:1", layers=[0, 1, 2], latency_ms=1.0),
                PeerInfo("p2:1", layers=[0, 1, 2], latency_ms=2.0),
                PeerInfo("rare:1", layers=[3], latency_ms=3.0),
            ]
            states = orch.clone_states(entry, peers)
            deficit = {state.index: state.deficit for state in states}
            self.assertGreater(deficit[3], deficit[0])
            fetched: list[int] = []

            def fetcher(entry, index, peer):
                fetched.append(index)
                entry.pieces[index] = PieceStatus.VERIFIED
                return True

            result = orch.auto_replicate(entry, peers, fetcher=fetcher, max_layers=2, force=True)
            self.assertIn(3, result["fetched"])

    def test_overloaded_layer_gets_replication_target(self) -> None:
        from torr_ai.inference.orchestrator import LayerOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            entry = self._entry(signer, layers=2)
            settings = Settings(
                mesh_secret="s",
                layer_replication_target=2,
                hot_layer_load_threshold=0.75,
            )
            orch = LayerOrchestrator(settings)
            peers = [
                PeerInfo("busy1:1", layers=[0, 1], latency_ms=1.0, load=0.9),
                PeerInfo("busy2:1", layers=[0, 1], latency_ms=2.0, load=0.8),
            ]
            states = orch.clone_states(entry, peers)
            self.assertTrue(all(state.overloaded for state in states))
            self.assertTrue(all(state.deficit > 0 for state in states))
            candidates = orch.replication_candidates(entry, peers)
            self.assertTrue(candidates)

    def test_replication_throttle_is_per_release(self) -> None:
        from torr_ai.inference.orchestrator import LayerOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            first = self._entry(signer, release_id="orch/first")
            second = self._entry(signer, release_id="orch/second")
            settings = Settings(
                mesh_secret="s",
                replication_interval_s=3600.0,
            )
            orch = LayerOrchestrator(settings)
            peers = [PeerInfo("p1:1", layers=[0, 1, 2, 3], latency_ms=1.0)]

            def fetcher(_entry, _index, _peer):
                return True

            one = orch.auto_replicate(first, peers, fetcher=fetcher, max_layers=1)
            two = orch.auto_replicate(second, peers, fetcher=fetcher, max_layers=1)
            again = orch.auto_replicate(first, peers, fetcher=fetcher, max_layers=1)
            self.assertTrue(one["fetched"])
            self.assertFalse(one.get("throttled", False))
            self.assertTrue(two["fetched"])
            self.assertFalse(two.get("throttled", False))
            self.assertTrue(again.get("throttled", False))

    def test_replication_peer_cooldown_after_failure(self) -> None:
        """ERR-03: пир, отказавший по слою, уходит в cooldown — следующий
        цикл репликации берёт слой у здорового пира, а не долбит плохого."""
        from torr_ai.inference.orchestrator import LayerOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            entry = self._entry(signer)
            settings = Settings(
                mesh_secret="s",
                replication_retry_s=3600.0,
                replication_interval_s=3600.0,
            )
            orch = LayerOrchestrator(settings)
            bad = PeerInfo("bad:1", layers=[0, 1, 2, 3], latency_ms=1.0)
            good = PeerInfo("good:1", layers=[0, 1, 2, 3], latency_ms=50.0)
            calls: list[tuple[int, str]] = []

            def fetcher(_entry, index, peer):
                calls.append((index, peer.address))
                return peer.address != "bad:1"

            first = orch.auto_replicate(entry, [bad, good], fetcher=fetcher, max_layers=1)
            self.assertTrue(calls)
            self.assertTrue(all(address == "bad:1" for _, address in calls))
            self.assertFalse(first["fetched"])
            # Общий троттлинг истёк, персональный cooldown пира — нет.
            orch._last_replication.pop(entry.id, None)
            orch._retry_after.clear()
            before = len(calls)
            second = orch.auto_replicate(entry, [bad, good], fetcher=fetcher, max_layers=1)
            new_calls = calls[before:]
            self.assertTrue(new_calls)
            self.assertTrue(all(address == "good:1" for _, address in new_calls))
            self.assertTrue(second["fetched"])

    def test_replication_only_bad_peer_is_skipped_without_fetch(self) -> None:
        """ERR-03: только отказавший пир — слой пропускается без повторного обращения."""
        from torr_ai.inference.orchestrator import LayerOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            entry = self._entry(signer)
            settings = Settings(
                mesh_secret="s",
                replication_retry_s=3600.0,
                replication_interval_s=3600.0,
            )
            orch = LayerOrchestrator(settings)
            bad = PeerInfo("bad:1", layers=[0, 1, 2, 3], latency_ms=1.0)
            calls: list[tuple[int, str]] = []

            def fetcher(_entry, index, peer):
                calls.append((index, peer.address))
                return False

            orch.auto_replicate(entry, [bad], fetcher=fetcher, max_layers=1)
            self.assertTrue(calls)
            orch._last_replication.pop(entry.id, None)
            orch._retry_after.clear()
            before = len(calls)
            again = orch.auto_replicate(entry, [bad], fetcher=fetcher, max_layers=1)
            self.assertEqual(len(calls), before)
            self.assertFalse(again["fetched"])

    def test_probe_layers_replace_stale_telemetry(self) -> None:
        """ERR-05: probe-снимок без слоя убирает его; DHT-объявление — нет."""
        from torr_ai.inference.orchestrator import LayerOrchestrator

        orch = LayerOrchestrator(Settings(mesh_secret="s"))
        orch.observe(PeerInfo("peer:1", layers=[0, 1, 2], latency_ms=1.0))
        probed = orch.observe(
            PeerInfo("peer:1", layers=[0, 1], source="probe", latency_ms=1.0)
        )
        self.assertTrue(probed.has_layer(1))
        self.assertFalse(probed.has_layer(2))
        # DHT-объявление по одному релизу не затирает слои других релизов.
        advertised = orch.observe(
            PeerInfo("peer:1", layers=[5], source="dht", latency_ms=1.0)
        )
        self.assertTrue(advertised.has_layer(1))
        self.assertTrue(advertised.has_layer(5))

    def test_missing_layer_blocks_ready(self) -> None:
        from torr_ai.inference.orchestrator import LayerOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            entry = self._entry(signer)
            entry.pieces[0] = PieceStatus.VERIFIED
            entry.pieces[1] = PieceStatus.VERIFIED
            orch = LayerOrchestrator(Settings(mesh_secret="s"))
            plan = orch.plan_route(
                entry,
                [PeerInfo("near:1", layers=[2], latency_ms=2.0)],
            )
            self.assertFalse(plan.ready)
            self.assertEqual(plan.missing_layers, [3])
            self.assertFalse(plan.completeness["complete"])

    def test_dead_clone_is_not_counted_or_seeded(self) -> None:
        from torr_ai.inference.orchestrator import LayerOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            entry = self._entry(signer)
            orch = LayerOrchestrator(Settings(mesh_secret="s"))
            dead = PeerInfo(
                "dead:1",
                layers=[0, 1, 2, 3],
                latency_ms=1.0,
                alive=False,
            )
            states = orch.clone_states(entry, [dead])
            self.assertTrue(all(state.clones == 0 for state in states))
            self.assertTrue(all(not state.holders for state in states))
            self.assertIsNone(orch.select_seed(entry, 0, [dead]))
            self.assertEqual(orch.replication_candidates(entry, [dead]), [])
            plan = orch.plan_route(entry, [dead])
            self.assertFalse(plan.ready)
            self.assertEqual(plan.missing_layers, [0, 1, 2, 3])

    def test_seed_selection_uses_ping_and_queue(self) -> None:
        from torr_ai.inference.orchestrator import LayerOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            entry = self._entry(signer, layers=2)
            settings = Settings(mesh_secret="s")
            orch = LayerOrchestrator(settings)
            peers = [
                PeerInfo("busy:1", layers=[0], latency_ms=1.0, queue_depth=20, load=0.9),
                PeerInfo("free:1", layers=[0], latency_ms=3.0, queue_depth=0, load=0.1),
            ]
            choice = orch.select_seed(entry, 0, peers)
            self.assertIsNotNone(choice)
            assert choice is not None
            self.assertEqual(choice.peer.address, "free:1")

    def test_observe_resets_failures_and_ema_latency(self) -> None:
        from torr_ai.inference.orchestrator import LayerOrchestrator

        orch = LayerOrchestrator(Settings(mesh_secret="s"))
        orch.observe(PeerInfo("peer:1", alive=False, failures=3, latency_ms=10.0))
        orch.observe(PeerInfo("peer:1", alive=True, failures=0, latency_ms=20.0))
        peer = orch.peer("peer:1")
        assert peer is not None
        self.assertEqual(peer.failures, 0)
        self.assertAlmostEqual(peer.latency_ms, 15.0, places=2)

    def test_publish_telemetry_uses_already_collected_memory_layers(self) -> None:
        from torr_ai.inference.orchestrator import LayerOrchestrator

        class Discovery:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict]] = []

            def update_telemetry(self, address: str, **kwargs) -> None:
                self.calls.append((address, kwargs))

        orch = LayerOrchestrator(Settings(mesh_secret="s"))
        discovery = Discovery()
        orch.discovery = discovery
        orch._publish_telemetry(
            "peer:1",
            {"_memory_layers": [9], "queue_depth": 1, "load": 0.5},
            4.0,
            memory_layers=[1, 2, 3],
        )
        self.assertEqual(discovery.calls[0][1]["layers_memory"], [1, 2, 3])

    def test_layer_cost_accounts_for_model_share_and_bandwidth(self) -> None:
        settings = Settings(mesh_secret="s")
        full = PeerInfo(
            "full:1",
            layers=[0],
            latency_ms=10.0,
            release_shares={"release": 1.0},
            bandwidth_mbps=100.0,
        )
        partial = PeerInfo(
            "partial:1",
            layers=[0],
            latency_ms=10.0,
            release_shares={"release": 0.25},
            bandwidth_mbps=0.0,
        )
        self.assertGreater(
            partial.layer_cost_ms(0, settings, "release"),
            full.layer_cost_ms(0, settings, "release"),
        )
        slow = PeerInfo("slow:1", layers=[0], latency_ms=10.0, bandwidth_mbps=1.0)
        self.assertGreater(
            slow.layer_cost_ms(0, settings, "release"),
            full.layer_cost_ms(0, settings, "release"),
        )


class LayerNodeConcurrencyTests(unittest.TestCase):
    """Одновременные RPC на узел слоёв ограничены семафором."""

    def test_rpc_slots_are_limited(self) -> None:
        from torr_ai.inference.node import LayerNodeServer

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                data_dir=tmp,
                max_remote_layer_concurrency=1,
                remote_layer_timeout_ms=10,
            )
            node = LayerNodeServer(settings, "node", {})
            with node._slot() as first:
                self.assertTrue(first)
                started = time.monotonic()
                with node._slot() as second:
                    self.assertFalse(second)
                self.assertGreaterEqual(time.monotonic() - started, 0.9)
            with node._slot() as third:
                self.assertTrue(third)


class ModelLayoutTests(unittest.TestCase):
    """MODEL-04: единый источник истины раскладки релиза/торрента/save_path."""

    def test_model_relative_path_sanitizes_traversal(self) -> None:
        from torr_ai.core.paths import model_relative_path, torrent_path_parts

        self.assertEqual(model_relative_path("tiny.gguf"), "model/tiny.gguf")
        self.assertEqual(model_relative_path("../../evil.gguf"), "model/evil.gguf")
        self.assertEqual(model_relative_path("a/b\\c.gguf"), "model/c.gguf")
        self.assertEqual(torrent_path_parts("model/tiny.gguf"), ["model", "tiny.gguf"])

    def test_torrent_layout_matches_manifest_and_save_path(self) -> None:
        from torr_ai.core.paths import (
            model_relative_path,
            torrent_root_name,
            torrent_save_path,
        )
        from torr_ai.swarm.bep19 import build_torrent_bytes, torrent_summary

        with tempfile.TemporaryDirectory() as tmp:
            entry_path = Path(tmp) / "models--local-x" / "snapshots"
            files = [FileInfo(model_relative_path("tiny.gguf"), 256, 5, 0, 3)]
            sha1s = [hashlib.sha1(b"piece%d" % i).hexdigest() for i in range(4)]
            infohash, data = build_torrent_bytes(
                root_name=torrent_root_name(entry_path),
                piece_size=64,
                files=files,
                sha1_piece_hashes=sha1s,
            )
            summary = torrent_summary(data)
            self.assertEqual(summary.infohash, infohash)
            self.assertEqual(summary.name, "snapshots")
            self.assertEqual([f.path for f in summary.files], [f.path for f in files])
            # libtorrent пишет в save_path/<root_name>/<path манифеста>:
            landed = (
                Path(torrent_save_path(entry_path, tmp))
                / torrent_root_name(entry_path)
                / files[0].path
            )
            self.assertEqual(landed, entry_path / files[0].path)

    def test_url_import_torrent_matches_manifest_layout(self) -> None:
        from torr_ai.swarm.bep19 import torrent_summary

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(source)
            payload = source.read_bytes()
            server, thread = _serve_payload(payload, "/tiny.gguf")
            url = f"http://127.0.0.1:{server.server_address[1]}/tiny.gguf"
            service = UrlImportTests._service(tmp)
            try:
                entry = service.import_model_from_url(
                    url,
                    name="Tiny",
                    release_id="local/url/layout",
                    piece_mb=1,
                    layers=4,
                    allow_partial=False,
                )
                manifest = entry.manifest
                torrent_path = service.storage.torrent_path(manifest.release_id)
                summary = torrent_summary(torrent_path.read_bytes())
                self.assertEqual(summary.name, Path(entry.path).name)
                self.assertEqual(
                    [f.path for f in summary.files],
                    [f.path for f in manifest.files],
                )
                self.assertTrue(manifest.files[0].path.startswith("model/"))
                self.assertTrue((Path(entry.path) / manifest.files[0].path).is_file())
            finally:
                service.store.close()
                _stop_payload_server(server, thread)


class ImportSourceTests(unittest.TestCase):
    """MODEL-01: единая валидация источника и диспетчер импорта."""

    def test_validate_import_source_detects_kinds(self) -> None:
        from torr_ai.app.service import validate_import_source

        self.assertEqual(
            validate_import_source("https://example.com/m.gguf"), ("url", "https://example.com/m.gguf")
        )
        magnet = "magnet:?xt=urn:btih:" + "ab" * 20
        self.assertEqual(validate_import_source(magnet), ("magnet", magnet))
        self.assertEqual(validate_import_source(magnet, "magnet"), ("magnet", magnet))
        with tempfile.TemporaryDirectory() as tmp:
            gguf = Path(tmp) / "m.gguf"
            gguf.write_bytes(b"GGUF")
            torrent = Path(tmp) / "m.torrent"
            torrent.write_bytes(b"d4:infoee")
            self.assertEqual(validate_import_source(str(gguf))[0], "file")
            self.assertEqual(validate_import_source(str(torrent))[0], "torrent")
            self.assertEqual(validate_import_source(str(gguf), "file")[0], "file")

    def test_validate_import_source_rejects_bad_inputs(self) -> None:
        from torr_ai.app.service import validate_import_source

        for bad in ["", "magnet:?xt=urn:btih:zz", "https://", "magnet:?dn=x"]:
            with self.assertRaises(ValueError, msg=bad):
                validate_import_source(bad)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                validate_import_source(str(Path(tmp) / "missing.gguf"))
            archive = Path(tmp) / "m.zip"
            archive.write_bytes(b"PK")
            with self.assertRaises(ValueError):
                validate_import_source(str(archive))
            gguf = Path(tmp) / "m.gguf"
            gguf.write_bytes(b"GGUF")
            with self.assertRaises(ValueError):  # явный kind не совпал с файлом
                validate_import_source(str(gguf), "url")

    def test_huggingface_url_normalisation(self) -> None:
        from torr_ai.pack.fetch import huggingface_file_name, normalise_huggingface_url

        self.assertEqual(
            normalise_huggingface_url(
                "https://huggingface.co/org/repo/blob/main/model-Q4_K_M.gguf"
            ),
            "https://huggingface.co/org/repo/resolve/main/model-Q4_K_M.gguf",
        )
        self.assertEqual(
            normalise_huggingface_url("https://hf.co/org/repo/raw/main/sub/m.gguf"),
            "https://huggingface.co/org/repo/resolve/main/sub/m.gguf",
        )
        resolve_url = "https://huggingface.co/org/repo/resolve/main/model.gguf?download=true"
        self.assertEqual(normalise_huggingface_url(resolve_url), resolve_url)
        other = "https://example.com/blob/main/x.gguf"
        self.assertEqual(normalise_huggingface_url(other), other)
        self.assertEqual(huggingface_file_name(resolve_url), "model.gguf")
        self.assertEqual(huggingface_file_name("https://huggingface.co/org/repo"), "")

    def test_huggingface_repo_page_is_rejected_by_validation(self) -> None:
        from torr_ai.app.service import validate_import_source

        with self.assertRaises(ValueError):
            validate_import_source("https://huggingface.co/org/repo")
        kind, value = validate_import_source(
            "https://huggingface.co/org/repo/blob/main/model.gguf"
        )
        self.assertEqual(kind, "url")
        self.assertIn("/resolve/main/model.gguf", value)

    def test_parse_magnet_infohash_base32(self) -> None:
        import base64

        from torr_ai.swarm.bep19 import parse_magnet_infohash

        raw = bytes(range(20))
        uri = "magnet:?xt=urn:btih:" + base64.b32encode(raw).decode().lower()
        self.assertEqual(parse_magnet_infohash(uri), raw.hex())

    def test_url_import_pause_cb_blocks_then_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(source)
            payload = source.read_bytes()
            server, thread = _serve_payload(payload, "/tiny.gguf")
            service = UrlImportTests._service(tmp)
            calls = {"n": 0}

            def pause_cb() -> bool:
                calls["n"] += 1
                return calls["n"] <= 2

            try:
                entry = service.import_model_from_url(
                    f"http://127.0.0.1:{server.server_address[1]}/tiny.gguf",
                    name="TinyPause",
                    release_id="local/url/pause",
                    piece_mb=1,
                    layers=4,
                    pause_cb=pause_cb,
                )
                self.assertEqual(entry.status, ModelStatus.READY)
                self.assertGreaterEqual(calls["n"], 3)
            finally:
                service.store.close()
                _stop_payload_server(server, thread)

    def test_import_model_from_local_file(self) -> None:
        from torr_ai.swarm.bep19 import torrent_summary

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(source)
            service = UrlImportTests._service(tmp)
            try:
                entry = service.import_model(str(source), name="TinyLocal", piece_mb=1, layers=4)
            finally:
                cleanup = service
            try:
                self.assertEqual(entry.status, ModelStatus.READY)
                self.assertTrue(entry.verification.ok, entry.verification.reasons)
                self.assertEqual(entry.manifest.files[0].path, "model/tiny.gguf")
                self.assertTrue(service.signer.verify(entry.manifest, entry.manifest.signature))
                summary = torrent_summary(
                    service.storage.torrent_path(entry.id).read_bytes()
                )
                self.assertEqual([f.path for f in summary.files], ["model/tiny.gguf"])
                self.assertEqual(summary.infohash, entry.manifest.infohash)
            finally:
                cleanup.store.close()

    def test_import_model_from_torrent_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            torrent_file = Path(tmp) / "tiny.torrent"
            torrent_file.write_bytes(bep19_torrent_bytes(["http://example/tiny.gguf"]))
            service = UrlImportTests._service(tmp)
            try:
                entry = service.import_model(str(torrent_file), layers=4)
                self.assertEqual(entry.manifest.total_size, 256)
                self.assertEqual(entry.manifest.piece_size, 64)
                self.assertEqual(entry.manifest.files[0].path, "tiny.gguf")
                self.assertEqual(entry.manifest.webseeds, ["http://example/tiny.gguf"])
                self.assertTrue(
                    service.signer.verify(entry.manifest, entry.manifest.signature)
                )
            finally:
                service.store.close()

    def test_import_model_from_magnet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                entry = service.import_model(
                    "magnet:?xt=urn:btih:" + "ef" * 20 + "&dn=MagnetModel",
                    name="MagnetModel",
                    size_gb=0.01,
                    piece_mb=1,
                    layers=4,
                )
                self.assertEqual(entry.manifest.infohash, "ef" * 20)
                self.assertTrue(entry.manifest.files[0].path.startswith("model/"))
                self.assertTrue(
                    service.signer.verify(entry.manifest, entry.manifest.signature)
                )
            finally:
                service.store.close()


class GgufLayerMapTests(unittest.TestCase):
    """MODEL-03: карта слоёв из тензоров GGUF, проверка смещений/размеров/квантования."""

    def test_tensor_summary_counts_dtypes_and_file_type(self) -> None:
        from torr_ai.storage.cache import gguf_tensor_summary

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(path, metadata={"general.file_type": 7})
            summary = gguf_tensor_summary(path)
            self.assertEqual(summary["tensors"], 9)
            self.assertEqual(summary["dtypes"], {"F32": 9})
            self.assertEqual(summary["unknown_dtypes"], [])
            self.assertEqual(summary["file_type"], 7)
            self.assertEqual(summary["first_tensor_offset"], summary["data_offset"])

    def test_parse_layers_cover_tensor_data_without_gaps(self) -> None:
        from torr_ai.storage.cache import gguf_tensor_summary, parse_gguf_layers

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(path)
            layers = parse_gguf_layers(path, 64)
            self.assertGreaterEqual(len(layers), 3)  # embed, blk.0, output
            total = path.stat().st_size
            data_offset = gguf_tensor_summary(path)["data_offset"]
            # TEST-01: слои покрывают файл целиком — первый слой включает
            # заголовок GGUF (offset=0), иначе собранный из слоёв файл не
            # сойдётся по хешу куска с оригиналом.
            self.assertEqual(sum(layer.size for layer in layers), total)
            self.assertEqual(layers[0].piece_start, data_offset // 64)
            self.assertEqual(layers[0].offset, 0)
            self.assertGreater(layers[1].offset, 0)
            for layer in layers:
                self.assertGreater(layer.size, 0)
                self.assertLessEqual(layer.piece_start, layer.piece_end)

    def test_parse_layers_reject_offset_beyond_file(self) -> None:
        from torr_ai.storage.cache import gguf_data_offset, parse_gguf_layers

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "corrupt.gguf"
            header = bytearray(b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", 1, 0))
            name = b"tok_embeddings.weight"
            header.extend(struct.pack("<Q", len(name)) + name)
            header.extend(struct.pack("<I", 1) + struct.pack("<Q", 4))
            header.extend(struct.pack("<I", 0))  # F32
            header.extend(struct.pack("<Q", 10**6))  # смещение далеко за файлом
            header.extend(b"\0" * (gguf_data_offset(len(header)) - len(header)))
            path.write_bytes(bytes(header) + b"\0" * 16)
            with self.assertRaises(ValueError):
                parse_gguf_layers(path, 64)


class PartialHealTests(unittest.TestCase):
    """MODEL-05: возобновление после перезапуска, проверка кусков, статус healing."""

    @staticmethod
    def _hashed_manifest(signer, release_id: str = "local/heal-test") -> Manifest:
        pieces = [bytes([i]) * 1024 for i in range(4)]
        manifest = Manifest(
            release_id=release_id,
            name="Heal Test",
            total_size=4096,
            piece_size=1024,
            files=[FileInfo("model/model.gguf", 4096)],
            layers=build_synthetic_layer_map(4096, 1024, 2),
            piece_hashes=[hashlib.sha256(piece).hexdigest() for piece in pieces],
            piece_hash_alg="sha256",
        )
        return sign_manifest(manifest, signer)

    def test_verify_piece_map_only_complete_pieces(self) -> None:
        from torr_ai.trust.signing import Signer, verify_piece_map, verify_pieces

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "key.key")
            manifest = self._hashed_manifest(signer)
            root = Path(tmp) / "release"
            target = root / "model" / "model.gguf"
            target.parent.mkdir(parents=True)
            pieces = [bytes([i]) * 1024 for i in range(4)]
            target.write_bytes(pieces[0] + pieces[1] + b"\x02" * 100)  # кусок 2 неполный
            self.assertEqual(verify_piece_map(root, manifest), {0: True, 1: True})
            ok, errors = verify_pieces(root, manifest)
            self.assertTrue(ok, errors)  # неполный кусок — не повреждение
            target.write_bytes(pieces[0] + b"\x09" * 1024 + pieces[2][:512])
            self.assertEqual(verify_piece_map(root, manifest), {0: True, 1: False})
            ok, errors = verify_pieces(root, manifest)
            self.assertFalse(ok)
            self.assertTrue(any("кусок 1" in error for error in errors))

    def test_startup_partial_syncs_pieces_and_waits_for_peers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            try:
                manifest = self._hashed_manifest(service.signer)
                entry = service.add_torrent(manifest, defer_verify=True)
                pieces = [bytes([i]) * 1024 for i in range(4)]
                target = Path(entry.path) / manifest.files[0].path
                target.write_bytes(pieces[0] + pieces[1])  # на диске только половина
                service._verify_queue = [entry.id]
                service._background_verify_loop()
                self.assertEqual(entry.status, ModelStatus.PARTIAL)
                self.assertEqual(
                    list(entry.pieces),
                    [PieceStatus.VERIFIED, PieceStatus.VERIFIED, PieceStatus.MISSING, PieceStatus.MISSING],
                )
                self.assertEqual(entry.downloaded, 2048)
                self.assertAlmostEqual(entry.progress, 0.5)
                self.assertIn("2/4", entry.last_error)
                self.assertIn(entry.id, service._wait_for_peers)
            finally:
                service.store.close()

    def test_heal_status_transitions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            try:
                manifest = IncompleteHelpTests._manifest(service, "local/heal-status")
                entry = service.add_torrent(manifest, priority=5)
                seen_statuses: list[ModelStatus] = []

                def fake_web(ent, max_layers=4):
                    seen_statuses.append(ent.status)
                    return []

                def fake_dht(ent, max_layers=8, *, refresh=False):
                    return []

                service.download_from_webseeds = fake_web
                service.download_from_dht = fake_dht
                result = service.heal_incomplete(entry.id, max_layers=2)
                self.assertEqual(seen_statuses, [ModelStatus.HEALING])
                self.assertEqual(entry.status, ModelStatus.PARTIAL)
                self.assertEqual(result["status"], ModelStatus.PARTIAL.value)
                self.assertEqual(result["missing_pieces"], 4)
            finally:
                service.store.close()


class RecheckReportTests(unittest.TestCase):
    """MODEL-06: структурированный отчёт перепроверки (файлы/куски/слои)."""

    def _setup(self, tmp: str):
        from torr_ai.trust.signing import Signer

        service = ApplicationService(data_dir=tmp)
        pieces = [bytes([i]) * 1024 for i in range(4)]
        data = b"".join(pieces)
        layers = build_synthetic_layer_map(4096, 1024, 2)
        layers[0].sha256 = hashlib.sha256(data[:2048]).hexdigest()
        layers[1].sha256 = hashlib.sha256(data[2048:]).hexdigest()
        manifest = Manifest(
            release_id="test/recheck",
            name="Recheck",
            total_size=4096,
            piece_size=1024,
            files=[FileInfo("model/model.gguf", 4096, sha256=hashlib.sha256(data).hexdigest())],
            layers=layers,
            piece_hashes=[hashlib.sha256(p).hexdigest() for p in pieces],
            piece_hash_alg="sha256",
        )
        manifest = sign_manifest(manifest, service.signer)
        entry = service.add_torrent(manifest)
        target = Path(entry.path) / "model" / "model.gguf"
        return service, entry, target, data

    def test_report_ok_for_intact_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, entry, target, data = self._setup(tmp)
            try:
                target.write_bytes(data)
                report = service.recheck_report(entry.id)
                self.assertTrue(report["ok"], report)
                self.assertEqual(report["pieces"]["verified"], 4)
                self.assertEqual(report["pieces"]["failed"], [])
                self.assertEqual(report["layers"]["verified"], 2)
                self.assertTrue(report["files"][0]["sha256_ok"])
                self.assertEqual(report["verdict"]["label"], "Verified")
            finally:
                service.store.close()

    def test_report_flags_corrupt_piece_layer_and_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, entry, target, data = self._setup(tmp)
            try:
                corrupted = bytearray(data)
                corrupted[1500] = 0xFF  # кусок 1, слой 0
                target.write_bytes(bytes(corrupted))
                report = service.recheck_report(entry.id)
                self.assertFalse(report["ok"])
                self.assertEqual(report["pieces"]["failed"], [1])
                self.assertEqual(report["layers"]["failed"], [0])
                self.assertFalse(report["files"][0]["sha256_ok"])
            finally:
                service.store.close()

    def test_report_flags_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, entry, target, data = self._setup(tmp)
            try:
                target.unlink()
                report = service.recheck_report(entry.id)
                self.assertFalse(report["ok"])
                self.assertFalse(report["files"][0]["present"])
                self.assertEqual(report["pieces"]["missing"], 4)
            finally:
                service.store.close()


class SeedingGateTests(unittest.TestCase):
    """MODEL-07: согласие на публикацию, лицензия, upload-лимит, read-only вид."""

    def _complete_entry(self, service, manifest):
        entry = service.add_torrent(manifest)
        entry.progress = 1.0
        for i in range(len(entry.pieces)):
            entry.pieces[i] = PieceStatus.VERIFIED
        entry.verification = service.verify(manifest)
        return entry

    def test_publish_requires_consent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                entry = self._complete_entry(service, small_manifest(service.signer))
                with self.assertRaises(PermissionError):
                    service.publish_release(entry.id)
                published = service.publish_release(entry.id, consent=True)
                self.assertEqual(published.release_id, entry.id)
            finally:
                service.store.close()

    def test_can_seed_blocks_restricted_license(self) -> None:
        from torr_ai.core.rules import can_seed

        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                manifest = small_manifest(service.signer)
                manifest.license = "NC-1.0"
                sign_manifest(manifest, service.signer)
                entry = self._complete_entry(service, manifest)
                allowed, reason = can_seed(entry)
                self.assertFalse(allowed)
                self.assertIn("R12", reason)
                with self.assertRaises(RuntimeError):
                    service.seed_from_cache(entry.id)
            finally:
                service.store.close()

    def test_set_upload_limit_propagates_to_real_backend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                calls: list[int] = []

                class FakeReal:
                    def set_upload_limit(self, kbps: int) -> None:
                        calls.append(kbps)

                service.swarm._real = FakeReal()
                self.assertEqual(service.set_upload_limit(321), 321)
                self.assertEqual(service.settings.upload_limit_kbps, 321)
                self.assertEqual(calls, [321])
            finally:
                service.store.close()

    def test_libtorrent_set_upload_limit_applies(self) -> None:
        from torr_ai.swarm.backend import LibtorrentSwarm

        backend = LibtorrentSwarm(Settings(listen_port=0, max_peers=5, use_real_libtorrent=True))
        try:
            backend.set_upload_limit(128)
            self.assertEqual(backend.settings.upload_limit_kbps, 128)
        finally:
            backend.shutdown()

    def test_hardlink_view_copy_is_readonly(self) -> None:
        import stat as stat_module
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            dest_file = None
            try:
                manifest = small_manifest(service.signer)
                entry = service.add_torrent(manifest)
                with patch("torr_ai.storage.cache.os.link", side_effect=OSError("no link")):
                    view = service.storage.hardlink_view(manifest)
                dest_file = Path(view) / manifest.files[0].path
                self.assertTrue(dest_file.is_file())
                self.assertFalse(dest_file.stat().st_mode & stat_module.S_IWRITE)
            finally:
                if dest_file is not None and dest_file.exists():
                    os.chmod(dest_file, stat_module.S_IWRITE)
                service.store.close()


class CatalogDedupeTests(unittest.TestCase):
    """MODEL-08: дедупликация каталога по infohash, импорт/экспорт манифестов."""

    def _manifest(self, signer, release_id: str, infohash: str, name: str = "M") -> Manifest:
        manifest = Manifest(
            release_id=release_id,
            name=name,
            total_size=1024,
            piece_size=1024,
            files=[FileInfo("model/m.gguf", 1024)],
            layers=build_synthetic_layer_map(1024, 1024, 1),
            infohash=infohash,
        )
        return sign_manifest(manifest, signer)

    def test_dedupe_by_infohash_keeps_last(self) -> None:
        from torr_ai.trust.signing import Signer

        with tempfile.TemporaryDirectory() as tmp:
            catalog = Catalog(Path(tmp) / "catalog.json", Signer(Path(tmp) / "k.key"))
            signer = catalog.signer
            first = self._manifest(signer, "a/1", "AA" * 20, "first")
            second = self._manifest(signer, "b/2", "aa" * 20, "second")
            other = self._manifest(signer, "c/3", "bb" * 20, "other")
            deduped = catalog.dedupe_manifests([first, other, second])
            self.assertEqual([m.name for m in deduped], ["second", "other"])

    def test_save_load_dedupes_legacy_file(self) -> None:
        from torr_ai.trust.signing import Signer

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "k.key")
            path = Path(tmp) / "catalog.json"
            catalog = Catalog(path, signer)
            one = self._manifest(signer, "a/1", "cc" * 20, "one")
            two = self._manifest(signer, "a/2", "cc" * 20, "two")
            path.write_text(
                json.dumps([one.to_dict(), two.to_dict()]), encoding="utf-8"
            )
            loaded = catalog.load()
            self.assertEqual([m.name for m in loaded], ["two"])
            catalog.save([one, two, one])
            on_disk = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(len(on_disk), 1)

    def test_export_import_roundtrip_and_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source_service = UrlImportTests._service(tmp + "/a")
            try:
                manifest = small_manifest(source_service.signer)
                manifest.infohash = "ab" * 20
                manifest.magnet = f"magnet:?xt=urn:btih:{'ab' * 20}"
                sign_manifest(manifest, source_service.signer)
                source_service.add_torrent(manifest)
                exported = Path(tmp) / "shared" / "manifest.json"
                source_service.export_manifest(manifest.release_id, exported)
                self.assertTrue(exported.is_file())
            finally:
                source_service.store.close()

            target_service = UrlImportTests._service(tmp + "/b")
            try:
                entry = target_service.import_manifest(exported)
                self.assertEqual(entry.manifest.infohash, manifest.infohash)
                self.assertEqual(entry.manifest.release_id, manifest.release_id)
                with self.assertRaises(RuntimeError):
                    target_service.import_manifest(exported)
            finally:
                target_service.store.close()

    def test_import_tampered_signature_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                manifest = small_manifest(service.signer)
                manifest.infohash = "cd" * 20
                manifest.magnet = f"magnet:?xt=urn:btih:{'cd' * 20}"
                sign_manifest(manifest, service.signer)
                signature = manifest.signature
                manifest.signature = ("0" if signature[0] != "0" else "1") + signature[1:]
                path = Path(tmp) / "tampered.json"
                Catalog.export_manifest(manifest, path)
                with self.assertRaises(RuntimeError):
                    service.import_manifest(path, require_valid_signature=True)
                entry = service.import_manifest(path)
                self.assertEqual(entry.manifest.release_id, manifest.release_id)
            finally:
                service.store.close()


class LlamaServerRuntimeTests(unittest.TestCase):
    """INFER-01: llama-server — аргументы, health-check, логи, остановка."""

    @staticmethod
    def _settings(tmp: str, port: int, timeout: float = 5.0, **overrides) -> Settings:
        params = dict(
            data_dir=tmp,
            inference_mode="llama-server",
            llama_server_path="fake-llama-server",
            llama_port=port,
            llama_health_timeout_s=timeout,
            llama_server_args="-c 4096",
        )
        params.update(overrides)
        return Settings(**params)

    @staticmethod
    def _health_server(hits_to_503: int = 0):
        state = {"hits": 0}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                state["hits"] += 1
                code = 503 if state["hits"] <= hits_to_503 else 200
                body = b'{"status":"ok"}'
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, state

    @staticmethod
    def _fake_process_class(alive: bool = True, log_line: bytes = b"", capture: list | None = None):
        class FakeProcess:  # noqa: D401
            def __init__(self, args, **kwargs) -> None:
                if capture is not None:
                    capture.append((list(args), kwargs))
                if log_line and kwargs.get("stdout") is not None:
                    try:
                        kwargs["stdout"].write(log_line)
                        kwargs["stdout"].flush()
                    except (OSError, ValueError):
                        pass
                self._alive = alive

            def poll(self):
                return None if self._alive else 1

            def terminate(self) -> None:
                self._alive = False

            def wait(self, timeout=None):
                return 0

            def kill(self) -> None:
                self._alive = False

        return FakeProcess

    def test_ensure_polls_health_and_passes_args_and_logs(self) -> None:
        from torr_ai.inference import adapters as adapters_module
        from torr_ai.inference.adapters import RuntimeManager

        server, _state = self._health_server(hits_to_503=2)
        captured: list = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                model = Path(tmp) / "model.gguf"
                model.write_bytes(b"GGUF")
                manager = RuntimeManager(self._settings(tmp, server.server_address[1]))
                with mock.patch.object(
                    adapters_module.subprocess,
                    "Popen",
                    self._fake_process_class(capture=captured),
                ):
                    self.assertTrue(manager.ensure(str(model)), manager.last_error)
                    args, kwargs = captured[0]
                    self.assertIn("-m", args)
                    self.assertIn(str(model), args)
                    self.assertIn("--port", args)
                    self.assertEqual(args[args.index("--port") + 1], str(server.server_address[1]))
                    self.assertIn("-c", args)
                    self.assertIn("4096", args)
                    self.assertIsNot(kwargs.get("stdout"), adapters_module.subprocess.DEVNULL)
                    manager.stop()
                self.assertTrue((Path(tmp) / "logs" / "llama-server.log").is_file())
        finally:
            server.shutdown()
            server.server_close()

    def test_ensure_reports_early_exit_with_log_tail(self) -> None:
        from torr_ai.inference import adapters as adapters_module
        from torr_ai.inference.adapters import RuntimeManager

        with tempfile.TemporaryDirectory() as tmp:
            model = Path(tmp) / "model.gguf"
            model.write_bytes(b"GGUF")
            manager = RuntimeManager(self._settings(tmp, 0, timeout=3.0))
            with mock.patch.object(
                adapters_module.subprocess,
                "Popen",
                self._fake_process_class(
                    alive=False, log_line=b"error: address already in use\n"
                ),
            ):
                self.assertFalse(manager.ensure(str(model)))
            self.assertIn("завершился сразу", manager.last_error)
            self.assertIn("address already in use", manager.last_error)

    def test_health_timeout_stops_process(self) -> None:
        from torr_ai.inference import adapters as adapters_module
        from torr_ai.inference.adapters import RuntimeManager

        with tempfile.TemporaryDirectory() as tmp:
            model = Path(tmp) / "model.gguf"
            model.write_bytes(b"GGUF")
            # порт 0/случайный закрытый: health никогда не ответит.
            manager = RuntimeManager(self._settings(tmp, 9, timeout=1.0))
            started = time.monotonic()
            with mock.patch.object(
                adapters_module.subprocess,
                "Popen",
                self._fake_process_class(alive=True),
            ):
                self.assertFalse(manager.ensure(str(model)))
                self.assertIsNone(manager.process)
            self.assertLess(time.monotonic() - started, 10.0)
            self.assertIn("health-check", manager.last_error)

    def test_auto_restart_off_starts_once(self) -> None:
        from torr_ai.inference import adapters as adapters_module
        from torr_ai.inference.adapters import RuntimeManager

        captured: list = []
        with tempfile.TemporaryDirectory() as tmp:
            model = Path(tmp) / "model.gguf"
            model.write_bytes(b"GGUF")
            manager = RuntimeManager(self._settings(tmp, 9, timeout=1.0))
            with mock.patch.object(
                adapters_module.subprocess,
                "Popen",
                self._fake_process_class(alive=False, capture=captured),
            ):
                self.assertFalse(manager.ensure(str(model)))
            self.assertEqual(len(captured), 1)
            self.assertEqual(manager.restarts, 0)

    def test_auto_restart_retries_once_and_succeeds(self) -> None:
        from torr_ai.inference import adapters as adapters_module
        from torr_ai.inference.adapters import RuntimeManager

        server, _state = self._health_server()
        captured: list = []
        dead = self._fake_process_class(alive=False, capture=captured)
        alive = self._fake_process_class(alive=True, capture=captured)
        factory = [dead, alive]

        def popen_factory(*args, **kwargs):
            return factory.pop(0)(*args, **kwargs)

        try:
            with tempfile.TemporaryDirectory() as tmp:
                model = Path(tmp) / "model.gguf"
                model.write_bytes(b"GGUF")
                settings = self._settings(
                    tmp, server.server_address[1], llama_auto_restart=True
                )
                manager = RuntimeManager(settings)
                with mock.patch.object(adapters_module.subprocess, "Popen", popen_factory):
                    self.assertTrue(manager.ensure(str(model)), manager.last_error)
                    self.assertEqual(len(captured), 2)
                    self.assertEqual(manager.restarts, 1)
                    self.assertTrue(manager.active)
                    manager.stop()
        finally:
            server.shutdown()
            server.server_close()

    def test_restart_replaces_process(self) -> None:
        from torr_ai.inference import adapters as adapters_module
        from torr_ai.inference.adapters import RuntimeManager

        server, _state = self._health_server()
        captured: list = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                model = Path(tmp) / "model.gguf"
                model.write_bytes(b"GGUF")
                manager = RuntimeManager(self._settings(tmp, server.server_address[1]))
                with mock.patch.object(
                    adapters_module.subprocess,
                    "Popen",
                    self._fake_process_class(alive=True, capture=captured),
                ):
                    self.assertTrue(manager.ensure(str(model)), manager.last_error)
                    self.assertTrue(manager.restart(str(model)))
                    self.assertEqual(len(captured), 2)
                    self.assertTrue(manager.active)
                    manager.stop()
        finally:
            server.shutdown()
            server.server_close()


class OpenAiRetryTests(unittest.TestCase):
    """INFER-03: retry до первого байта, список моделей."""

    class _FakeResponse:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return self._payload

        def __iter__(self):
            return iter(
                [
                    b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n',
                    b"data: [DONE]\n\n",
                ]
            )

    def _patch_urlopen(self, fake):
        original = adapters_module.urllib.request.urlopen
        adapters_module.urllib.request.urlopen = fake
        return original

    def _restore(self, original) -> None:
        adapters_module.urllib.request.urlopen = original

    def test_stream_retries_connection_failure_once(self) -> None:
        from torr_ai.inference.adapters import OpenAICompatAdapter

        calls = {"count": 0}

        def fake_urlopen(request, timeout=None):
            calls["count"] += 1
            if calls["count"] == 1:
                raise urllib.error.URLError("connection refused")
            return self._FakeResponse(b"")

        original = self._patch_urlopen(fake_urlopen)
        try:
            adapter = OpenAICompatAdapter("http://127.0.0.1:11434/v1", "llama3")
            chunks = list(
                adapter.stream(
                    "привет",
                    ChatParams(),
                    Settings(runtime_request_timeout_ms=30000),
                    threading.Event(),
                    [],
                )
            )
        finally:
            self._restore(original)
        self.assertEqual(calls["count"], 2)
        self.assertEqual(chunks[0].text, "ok")

    def test_http_400_is_not_retried(self) -> None:
        from torr_ai.inference.adapters import OpenAICompatAdapter

        calls = {"count": 0}

        def fake_urlopen(request, timeout=None):
            calls["count"] += 1
            raise urllib.error.HTTPError(
                "http://127.0.0.1:11434/v1/chat/completions", 400, "Bad Request", {}, None
            )

        original = self._patch_urlopen(fake_urlopen)
        try:
            adapter = OpenAICompatAdapter("http://127.0.0.1:11434/v1", "llama3")
            chunks = list(
                adapter.stream(
                    "привет",
                    ChatParams(),
                    Settings(runtime_request_timeout_ms=30000),
                    threading.Event(),
                    [],
                )
            )
        finally:
            self._restore(original)
        self.assertEqual(calls["count"], 1)
        self.assertIn("400", chunks[0].text)

    def test_list_models_parses_ids_and_wraps_errors(self) -> None:
        from torr_ai.inference.adapters import OpenAICompatAdapter

        payload = json.dumps({"data": [{"id": "m1"}, {"id": "m2"}, {"nope": 1}]}).encode()

        def fake_urlopen(request, timeout=None):
            return self._FakeResponse(payload)

        original = self._patch_urlopen(fake_urlopen)
        try:
            adapter = OpenAICompatAdapter("http://127.0.0.1:11434/v1", "llama3")
            self.assertEqual(
                adapter.list_models(Settings(runtime_request_timeout_ms=30000)),
                ["m1", "m2"],
            )
        finally:
            self._restore(original)

        def failing_urlopen(request, timeout=None):
            raise urllib.error.URLError("refused")

        original = self._patch_urlopen(failing_urlopen)
        try:
            adapter = OpenAICompatAdapter("http://127.0.0.1:11434/v1", "llama3", retries=0)
            with self.assertRaises(RuntimeError):
                adapter.list_models(Settings(runtime_request_timeout_ms=30000))
        finally:
            self._restore(original)


class LegacyStatsTests(unittest.TestCase):
    """ERR-14: старая статистика с удалённым полем demo не роняет загрузку чата."""

    def test_legacy_demo_key_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.sqlite3")
            session = store.create_session("legacy", "x")
            store.conn.execute(
                "INSERT INTO messages (session_id, role, content, created_at, stats, incomplete, attachments, media) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    session.id,
                    "assistant",
                    "ok",
                    time.time(),
                    json.dumps({"tokens": 3, "demo": True}),
                    0,
                    None,
                    None,
                ),
            )
            store.conn.commit()
            messages = store.load_messages(session.id)
            self.assertEqual(messages[0].stats.tokens, 3)
            self.assertNotIn("demo", messages[0].stats.to_dict())
            store.close()

    def test_generation_stats_has_no_demo_field(self) -> None:
        from torr_ai.core.models import GenerationStats

        self.assertNotIn("demo", GenerationStats(tokens=1).to_dict())


class StreamingCancelTests(unittest.TestCase):
    """INFER-05: отмена стриминга всегда завершается финальным чанком с метриками."""

    def test_distributed_cancel_in_prefill_yields_final_stats(self) -> None:
        from types import SimpleNamespace

        from torr_ai.inference.adapters import DistributedAdapter

        helper = RealForwardTests("test_real_forward_local_layers_stream_tokens")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "real.gguf"
            layers = helper._write_real_gguf(path)
            cancel = threading.Event()
            cancel.set()
            plan = SimpleNamespace(
                local_layers=[0, 1, 2],
                remote_layers=[],
                entry_id="test/distributed-cancel",
                estimated_rtt_ms=0,
            )
            adapter = DistributedAdapter(
                None,
                model_path_resolver=lambda release_id: (str(path), layers),
            )
            chunks = list(
                adapter.stream(
                    "hi",
                    ChatParams(system_prompt=""),
                    Settings(),
                    cancel,
                    [],
                    plan=plan,
                )
            )
        self.assertEqual(len(chunks), 1)
        self.assertTrue(chunks[0].done)
        self.assertIsNotNone(chunks[0].stats)
        self.assertEqual(chunks[0].stats.tokens, 0)

    def test_openai_cancel_midstream_yields_final_stats(self) -> None:
        from torr_ai.inference.adapters import OpenAICompatAdapter

        cancel = threading.Event()

        class CancellingResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                yield b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
                cancel.set()
                yield b'data: {"choices":[{"delta":{"content":"late"}}]}\n\n'
                yield b"data: [DONE]\n\n"

        original = adapters_module.urllib.request.urlopen
        adapters_module.urllib.request.urlopen = lambda request, timeout=None: CancellingResponse()
        try:
            adapter = OpenAICompatAdapter("http://127.0.0.1:11434/v1", "llama3")
            chunks = list(
                adapter.stream(
                    "привет",
                    ChatParams(),
                    Settings(runtime_request_timeout_ms=30000),
                    cancel,
                    [],
                )
            )
        finally:
            adapters_module.urllib.request.urlopen = original
        texts = [c.text for c in chunks if c.text]
        self.assertEqual(texts, ["ok"])
        final = chunks[-1]
        self.assertTrue(final.done)
        self.assertIsNotNone(final.stats)
        self.assertEqual(final.stats.tokens, 1)
        self.assertGreaterEqual(final.stats.ttft_ms, 0)


class UnifiedErrorTests(unittest.TestCase):
    """INFER-06: единый формат ошибок — код, подсказка, флаг error на чанке."""

    def test_runtime_error_code_mapping(self) -> None:
        from torr_ai.inference.adapters import runtime_error_code

        self.assertEqual(runtime_error_code(TimeoutError("timed out")), "runtime_timeout")
        self.assertEqual(
            runtime_error_code(urllib.error.URLError("connection refused")),
            "runtime_unavailable",
        )
        self.assertEqual(
            runtime_error_code(
                urllib.error.HTTPError("http://x/v1", 503, "Unavailable", {}, None)
            ),
            "runtime_http_503",
        )
        self.assertEqual(runtime_error_code(ValueError("boom")), "runtime_error")

    def test_openai_timeout_chunk_carries_code(self) -> None:
        from torr_ai.inference.adapters import OpenAICompatAdapter

        def fake_urlopen(request, timeout=None):
            raise TimeoutError("timed out")

        original = adapters_module.urllib.request.urlopen
        adapters_module.urllib.request.urlopen = fake_urlopen
        try:
            adapter = OpenAICompatAdapter("http://127.0.0.1:11434/v1", "llama3")
            chunks = list(
                adapter.stream(
                    "привет",
                    ChatParams(),
                    Settings(runtime_request_timeout_ms=30000),
                    threading.Event(),
                    [],
                )
            )
        finally:
            adapters_module.urllib.request.urlopen = original
        self.assertTrue(chunks[0].error)
        self.assertEqual(chunks[0].error_code, "runtime_timeout")
        self.assertIn("Таймаут рантайма", chunks[0].text)

    def test_openai_http_error_chunk_carries_code(self) -> None:
        from torr_ai.inference.adapters import OpenAICompatAdapter

        def fake_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(
                "http://127.0.0.1:11434/v1/chat/completions", 400, "Bad Request", {}, None
            )

        original = adapters_module.urllib.request.urlopen
        adapters_module.urllib.request.urlopen = fake_urlopen
        try:
            adapter = OpenAICompatAdapter("http://127.0.0.1:11434/v1", "llama3")
            chunks = list(
                adapter.stream(
                    "привет",
                    ChatParams(),
                    Settings(runtime_request_timeout_ms=30000),
                    threading.Event(),
                    [],
                )
            )
        finally:
            adapters_module.urllib.request.urlopen = original
        self.assertTrue(chunks[0].error)
        self.assertEqual(chunks[0].error_code, "runtime_http_400")


class GgufKernelFallbackTests(unittest.TestCase):
    """INFER-07: mmap-чтение, поддерживаемые кванты, fallback с предупреждением."""

    def test_supported_dtype_gate(self) -> None:
        from torr_ai.inference.gguf import DT_F32, DT_Q4_K, is_supported_dtype

        self.assertTrue(is_supported_dtype(DT_F32))
        self.assertTrue(is_supported_dtype(DT_Q4_K))
        self.assertFalse(is_supported_dtype(999))

    def test_tensor_reads_via_mmap_and_close_is_idempotent(self) -> None:
        from torr_ai.inference.gguf import GgufFile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(path)
            gguf = GgufFile(path)
            try:
                first = gguf.tensor("tok_embeddings.weight")
                second = gguf.tensor("tok_embeddings.weight")
                self.assertEqual(first.shape, second.shape)
                self.assertTrue(bool((first == second).all()))
            finally:
                gguf.close()
                gguf.close()

    def test_tensor_cache_lru_and_eviction(self) -> None:
        """PERF-01: повторный tensor() отдаёт кэшированный массив, LRU вытесняет."""
        from torr_ai.inference.gguf import GgufFile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(path)
            gguf = GgufFile(path)
            try:
                first = gguf.tensor("blk.0.attn_q.weight")
                second = gguf.tensor("blk.0.attn_q.weight")
                self.assertIs(first, second)
                # Лимит в один тензор: следующий вытесняет предыдущий.
                gguf._cache_max_elems = first.size
                other_first = gguf.tensor("blk.0.attn_k.weight")
                other_second = gguf.tensor("blk.0.attn_k.weight")
                self.assertIs(other_first, other_second)
                reloaded = gguf.tensor("blk.0.attn_q.weight")
                self.assertIsNot(reloaded, first)
                self.assertTrue(bool((reloaded == first).all()))
            finally:
                gguf.close()
            self.assertEqual(gguf._tensor_cache_elems, 0)

    def test_read_value_array_above_legacy_100k_cap(self) -> None:
        """BETA: массивы >100k элементов (словари Qwen/Gemma) не режутся."""
        import io as _io

        from torr_ai.storage.cache import _read_value

        count = 100_001
        payload = struct.pack("<IQ", 4, count) + struct.pack(f"<{count}I", *range(count))
        values = _read_value(_io.BytesIO(payload + b"tail"), 9)
        self.assertEqual(len(values), count)
        self.assertEqual(values[-1], count - 1)

    def test_metadata_cache_shared_and_invalidated_on_rewrite(self) -> None:
        """PERF-03: заголовок парсится один раз; перезапись файла инвалидирует кэш."""
        from torr_ai.inference.gguf import GgufFile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(path)
            first = GgufFile(path)
            second = GgufFile(path)
            self.assertIs(first.metadata, second.metadata)
            self.assertIs(first.tensors, second.tensors)
            write_tiny_gguf(path, {"llama.attention.head_count": 7})
            third = GgufFile(path)
            self.assertIsNot(third.metadata, first.metadata)
            self.assertEqual(third.metadata.get("llama.attention.head_count"), 7)

    def test_rope_matches_scalar_reference(self) -> None:
        """PERF-04: векторизованный RoPE совпадает с попарной формулой."""
        import numpy as np

        from torr_ai.inference.gguf import GGUFLayerKernel

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(path)
            kernel = GGUFLayerKernel(path, [])
            try:
                vector = np.array(
                    [0.3, -0.7, 1.1, 0.2, -0.4, 0.9, 0.05, -1.3], dtype=np.float32
                )
                self.assertIs(kernel._rope(vector, 2, 4, 0), vector)
                got = kernel._rope(vector, heads=2, head_dim=4, position=3)
                expected = vector.astype(np.float64).copy()
                for head in range(2):
                    for i in range(2):
                        angle = 3 * (10000.0 ** (-2 * i / 4))
                        first = expected[head * 4 + 2 * i]
                        second = expected[head * 4 + 2 * i + 1]
                        expected[head * 4 + 2 * i] = first * math.cos(angle) - second * math.sin(angle)
                        expected[head * 4 + 2 * i + 1] = first * math.sin(angle) + second * math.cos(angle)
                for got_value, want in zip(got.tolist(), expected.tolist()):
                    self.assertAlmostEqual(got_value, float(want), places=6)

                # BETA: qwen2 — NeoX-пары (i, i+half) на тех же весах.
                kernel.file.metadata["general.architecture"] = "qwen2"
                got_qwen = kernel._rope(vector, heads=2, head_dim=4, position=3)
                expected_qwen = vector.astype(np.float64).copy()
                for head in range(2):
                    for i in range(2):
                        angle = 3 * (10000.0 ** (-2 * i / 4))
                        first = expected_qwen[head * 4 + i]
                        second = expected_qwen[head * 4 + 2 + i]
                        expected_qwen[head * 4 + i] = first * math.cos(angle) - second * math.sin(angle)
                        expected_qwen[head * 4 + 2 + i] = first * math.sin(angle) + second * math.cos(angle)
                for got_value, want in zip(got_qwen.tolist(), expected_qwen.tolist()):
                    self.assertAlmostEqual(got_value, float(want), places=6)
            finally:
                kernel.close()

    def test_partial_keep_ranges_mandatory_and_budget(self) -> None:
        """TEST-09: обязательные тензоры в диапазонах всегда, блоки — по бюджету."""
        from torr_ai.inference.gguf import GgufFile
        from torr_ai.storage.cache import partial_keep_ranges

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(path)
            info = GgufFile(path)
            emb_start = info.data_offset + info.tensors["tok_embeddings.weight"].offset
            blk_start = info.data_offset + info.tensors["blk.0.attn_q.weight"].offset
            budget = info.data_offset + 64 + 64  # заголовок + emb + output
            ranges = partial_keep_ranges(path, budget)

            def covered(point: int) -> bool:
                return any(start <= point < end for start, end in ranges)

            self.assertTrue(covered(0))
            self.assertTrue(covered(emb_start))
            self.assertFalse(covered(blk_start))

    def test_clean_activation_vectorized_semantics(self) -> None:
        """PERF-05: numpy-чистка активации сохраняет прежние отказы."""
        from torr_ai.inference.node import MAX_ACTIVATION_DIM, _clean_activation

        self.assertEqual(_clean_activation([1, 0.5, -2]), [1.0, 0.5, -2.0])
        for bad in (
            [],
            [float("nan")],
            [float("inf")],
            [[1.0]],
            ["не число"],
            [0.1] * (MAX_ACTIVATION_DIM + 1),
        ):
            with self.assertRaises(ValueError):
                _clean_activation(bad)

    def test_unsupported_tensor_type_raises(self) -> None:
        from torr_ai.inference.gguf import GgufFile, UnsupportedTensorType

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "odd.gguf"
            write_single_tensor_gguf(path, "x.weight", (2,), 999, b"\0" * 8)
            gguf = GgufFile(path)
            try:
                with self.assertRaises(UnsupportedTensorType):
                    gguf.tensor("x.weight")
            finally:
                gguf.close()

    def test_kernel_supports_rejects_unsupported_layer_dtypes(self) -> None:
        from torr_ai.inference.gguf import GGUFLayerKernel

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "odd-blk.gguf"
            write_single_tensor_gguf(
                path, "blk.0.attn_q.weight", (4, 4), 999, b"\0" * 64
            )
            layers = [LayerInfo(0, "blk.0.attn_q.weight", 64, 0, 0)]
            kernel = GGUFLayerKernel(path, layers)
            try:
                self.assertFalse(kernel.supports(0))
            finally:
                kernel.close()

    def test_ensure_layer_kernel_warns_and_falls_back(self) -> None:
        from torr_ai.inference.node import clear_layer_kernels, ensure_layer_kernel

        clear_layer_kernels()
        with tempfile.TemporaryDirectory() as tmp:
            layers = [LayerInfo(0, "blk.0.attn_q.weight", 64, 0, 0)]
            with self.assertLogs("torr_ai.inference.node", level="WARNING") as logs:
                result = ensure_layer_kernel(
                    "test/missing-kernel", str(Path(tmp) / "absent.gguf"), layers
                )
            self.assertIsNone(result)
            self.assertTrue(any("falling back" in line for line in logs.output))


class GgufTokenizerTests(unittest.TestCase):
    """DIST-01: токенизатор из GGUF (vocab/merges/specials, BPE и SentencePiece)."""

    TOKENS = ["<|begin_of_text|>", "h", "e", "l", "o", "he", "lo", "<|end_of_text|>"]
    MERGES = ["h e", "l o"]

    def _write_tokenizer_gguf(self, path: Path) -> None:
        from torr_ai.storage.cache import gguf_data_offset

        def w_string(value: str) -> bytes:
            encoded = value.encode("utf-8")
            return struct.pack("<Q", len(encoded)) + encoded

        def kv_string(key: str, value: str) -> bytes:
            return w_string(key) + struct.pack("<I", 8) + w_string(value)

        def kv_uint(key: str, value: int) -> bytes:
            return w_string(key) + struct.pack("<I", 4) + struct.pack("<I", value)

        def kv_str_array(key: str, values: list[str]) -> bytes:
            out = w_string(key) + struct.pack("<I", 9) + struct.pack("<I", 8) + struct.pack("<Q", len(values))
            for value in values:
                out += w_string(value)
            return out

        entries = [
            kv_string("tokenizer.ggml.model", "gpt2"),
            kv_str_array("tokenizer.ggml.tokens", self.TOKENS),
            kv_str_array("tokenizer.ggml.merges", self.MERGES),
            kv_uint("tokenizer.ggml.bos_token_id", 0),
            kv_uint("tokenizer.ggml.eos_token_id", 7),
        ]
        header = bytearray(
            b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", 1, len(entries))
        )
        for entry in entries:
            header.extend(entry)
        name = b"tok_embeddings.weight"
        header.extend(struct.pack("<Q", len(name)) + name)
        header.extend(struct.pack("<I", 1) + struct.pack("<Q", 1))
        header.extend(struct.pack("<I", 0) + struct.pack("<Q", 0))
        header.extend(b"\0" * (gguf_data_offset(len(header)) - len(header)))
        path.write_bytes(bytes(header) + struct.pack("<f", 0.0))

    def test_bpe_encode_decode_and_specials(self) -> None:
        from torr_ai.inference.tokenizer import GgufTokenizer

        tok = GgufTokenizer(self.TOKENS, merges=self.MERGES, bos_id=0, eos_id=7)
        ids = tok.encode("hello")
        self.assertEqual(ids, [5, 3, 6])  # he + l + lo по рангам merges
        self.assertEqual(tok.decode(ids), "hello")
        with_special = tok.encode("hello<|end_of_text|>")
        self.assertEqual(with_special[-1], 7)
        self.assertEqual(tok.decode(with_special), "hello")
        self.assertEqual(tok.decode(with_special, skip_special=False), "hello<|end_of_text|>")

    def test_sentencepiece_fallback_encode_decode(self) -> None:
        from torr_ai.inference.tokenizer import GgufTokenizer

        tok = GgufTokenizer(
            ["<unk>", "<s>", "▁hello", "▁world"],
            scores=[0.0, 0.0, -1.0, -2.0],
            unk_id=0,
            bos_id=1,
        )
        ids = tok.encode("hello world")
        self.assertEqual(ids, [2, 3])
        self.assertEqual(tok.decode(ids), "hello world")
        self.assertEqual(tok.encode("hello", add_bos=True), [1, 2])

    def test_q3k_import_is_refused_with_clear_message(self) -> None:
        """DIST-09: неподдерживаемый квант отклоняется при импорте с понятным текстом."""
        from torr_ai.storage.cache import gguf_data_offset

        with tempfile.TemporaryDirectory() as tmp:
            q3_path = Path(tmp) / "q3k-block.gguf"
            header = bytearray(b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", 1, 0))
            name = b"blk.0.attn_q.weight"
            header.extend(struct.pack("<Q", len(name)) + name)
            header.extend(struct.pack("<I", 2) + struct.pack("<Q", 4) + struct.pack("<Q", 4))
            header.extend(struct.pack("<I", 11) + struct.pack("<Q", 0))  # DT_Q3_K
            header.extend(b"\0" * (gguf_data_offset(len(header)) - len(header)))
            q3_path.write_bytes(bytes(header) + b"\0" * 64)
            service = UrlImportTests._service(tmp)
            try:
                with self.assertRaises(RuntimeError) as ctx:
                    service.import_model(str(q3_path), name="Q3K", piece_mb=1, layers=2)
                message = str(ctx.exception)
                self.assertIn("неподдерживаемые", message)
                self.assertIn("Q3_K", message)
            finally:
                service.store.close()

    def test_from_gguf_reads_vocab_merges_and_specials(self) -> None:
        from torr_ai.inference.tokenizer import GgufTokenizer, tokenizer_for_model

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny-tokenizer.gguf"
            self._write_tokenizer_gguf(path)
            tok = GgufTokenizer.from_gguf(path)
            self.assertEqual(tok.vocab_size, len(self.TOKENS))
            self.assertEqual(tok.model, "gpt2")
            self.assertEqual(tok.bos_id, 0)
            self.assertEqual(tok.eos_id, 7)
            self.assertEqual(tok.decode(tok.encode("hello")), "hello")
            self.assertIsNotNone(tokenizer_for_model(path))
            self.assertIsNone(tokenizer_for_model(Path(tmp) / "absent.gguf"))


class GgufEmbeddingTests(unittest.TestCase):
    """DIST-02: эмбеддинги и LM-head из GGUF, проверки размерностей и dtype."""

    @staticmethod
    def _matrix(seed: int) -> list[float]:
        return [round(((row * 3 + col + seed) % 7) / 7.0 - 0.3, 4) for row in range(4) for col in range(4)]

    def test_embedding_info_and_vectors_on_tiny_gguf(self) -> None:
        from torr_ai.inference.gguf import GGUFLayerKernel, GgufFile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(path)
            gguf = GgufFile(path)
            try:
                info = gguf.embedding_info(expected_vocab=4)
            finally:
                gguf.close()
            self.assertEqual(info["embedding"]["name"], "tok_embeddings.weight")
            self.assertEqual(info["output"]["name"], "output.weight")
            self.assertFalse(info["tied_embeddings"])
            self.assertEqual(info["hidden"], 4)
            self.assertEqual(info["vocab"], 4)

            kernel = GGUFLayerKernel(path, [])
            try:
                flat = self._matrix(1)
                # GGUF-layout: строка токена 1 лежит подряд (ne0 = hidden).
                expected_col1 = [flat[1 * 4 + col] for col in range(4)]
                self.assertEqual(kernel.embedding_vector(1), expected_col1)
                with self.assertRaises(ValueError):
                    kernel.embedding_vector(4)
                out_flat = self._matrix(7)
                expected_logits = [out_flat[row * 4 + 0] for row in range(4)]
                self.assertEqual(kernel.logits([1.0, 0.0, 0.0, 0.0]), expected_logits)
            finally:
                kernel.close()

    def test_embedding_info_rejects_hidden_mismatch(self) -> None:
        from torr_ai.inference.gguf import GgufFile
        from torr_ai.storage.cache import gguf_data_offset

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mismatch.gguf"
            header = bytearray(b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", 2, 0))
            for name, dims in (("tok_embeddings.weight", (4, 8)), ("output.weight", (16, 8))):
                encoded = name.encode()
                header.extend(struct.pack("<Q", len(encoded)) + encoded)
                header.extend(struct.pack("<I", 2))
                for dim in dims:
                    header.extend(struct.pack("<Q", dim))
                header.extend(struct.pack("<I", 0) + struct.pack("<Q", 0))
            header.extend(b"\0" * (gguf_data_offset(len(header)) - len(header)))
            path.write_bytes(bytes(header) + b"\0" * 64)
            gguf = GgufFile(path)
            try:
                with self.assertRaises(ValueError):
                    gguf.embedding_info()
            finally:
                gguf.close()

    def test_ensure_layer_kernel_rejects_mismatched_embeddings(self) -> None:
        from torr_ai.inference.node import clear_layer_kernels, ensure_layer_kernel
        from torr_ai.storage.cache import gguf_data_offset

        clear_layer_kernels()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mismatch.gguf"
            header = bytearray(b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", 1, 0))
            name = b"tok_embeddings.weight"
            header.extend(struct.pack("<Q", len(name)) + name)
            header.extend(struct.pack("<I", 2) + struct.pack("<Q", 4) + struct.pack("<Q", 8))
            header.extend(struct.pack("<I", 999) + struct.pack("<Q", 0))  # неподдерживаемый dtype
            header.extend(b"\0" * (gguf_data_offset(len(header)) - len(header)))
            path.write_bytes(bytes(header) + b"\0" * 32)
            layers = [LayerInfo(0, "tok_embeddings.weight", 32, 0, 0)]
            with self.assertLogs("torr_ai.inference.node", level="WARNING"):
                result = ensure_layer_kernel("test/bad-embedding", str(path), layers)
            self.assertIsNone(result)


class SamplerTests(unittest.TestCase):
    """DIST-03: temperature/top-p/top-k/repetition penalty/seed/stop."""

    def test_greedy_and_temperature_determinism(self) -> None:
        from torr_ai.inference.sampler import SamplingParams, sample_token

        logits = [0.1, 2.0, 0.5]
        greedy = SamplingParams(temperature=0.0)
        self.assertEqual(sample_token(logits, greedy, greedy.make_rng()), 1)
        params = SamplingParams(temperature=0.7, seed=42)
        first = [sample_token(logits, params, params.make_rng()) for _ in range(1)]
        second = [sample_token(logits, params, params.make_rng()) for _ in range(1)]
        self.assertEqual(first, second)
        rng_a, rng_b = SamplingParams(seed=7).make_rng(), SamplingParams(seed=7).make_rng()
        seq_a = [sample_token(logits, SamplingParams(seed=7), rng_a) for _ in range(5)]
        seq_b = [sample_token(logits, SamplingParams(seed=7), rng_b) for _ in range(5)]
        self.assertEqual(seq_a, seq_b)

    def test_top_k_and_top_p_filter_tail(self) -> None:
        import random

        from torr_ai.inference.sampler import SamplingParams, filter_top_p, sample_token

        logits = [3.0, 2.0, 1.0, 0.0]
        top1 = SamplingParams(temperature=0.7, top_k=1, top_p=1.0, seed=1)
        for seed in range(10):
            self.assertEqual(sample_token(logits, top1, random.Random(seed)), 0)
        probs = [0.7, 0.2, 0.07, 0.03]
        self.assertEqual(filter_top_p(probs, 0.75), {0, 1})
        self.assertEqual(filter_top_p(probs, 0.5), {0})

    def test_repetition_penalty_flips_choice(self) -> None:
        from torr_ai.inference.sampler import SamplingParams, apply_repetition_penalty, sample_token

        logits = [2.0, 1.9]
        penalised = apply_repetition_penalty(logits, [0], 2.0)
        self.assertAlmostEqual(penalised[0], 1.0)
        greedy = SamplingParams(temperature=0.0, repetition_penalty=2.0)
        self.assertEqual(sample_token(logits, greedy, greedy.make_rng(), seen_ids=[0]), 1)
        self.assertEqual(apply_repetition_penalty([-2.0], [0], 2.0), [-4.0])

    def test_stop_truncation_and_partial_suffix(self) -> None:
        from torr_ai.inference.sampler import partial_stop_suffix_len, truncate_at_stop

        self.assertEqual(truncate_at_stop("hello STOP tail", ["STOP"]), "hello ")
        self.assertEqual(truncate_at_stop("no stop here", ["STOP", "END"]), "no stop here")
        self.assertEqual(partial_stop_suffix_len("abc ST", ["STOP"]), 2)
        self.assertEqual(partial_stop_suffix_len("abc", ["STOP"]), 0)

    def test_from_chat_params(self) -> None:
        from torr_ai.core.models import ChatParams
        from torr_ai.inference.sampler import SamplingParams

        params = ChatParams(temperature=0.5, top_p=0.8, top_k=40, repetition_penalty=1.1, seed=123)
        sampling = SamplingParams.from_chat_params(params)
        self.assertEqual(sampling.top_k, 40)
        self.assertAlmostEqual(sampling.repetition_penalty, 1.1)
        self.assertEqual(sampling.seed, 123)


class RealForwardTests(unittest.TestCase):
    """DIST-04: реальный forward (токенизатор → эмбеддинги → слои → LM-head → сэмплер)."""

    TOKENS = ["<s>", "h", "i", "hi", "</s>"]

    def setUp(self) -> None:
        from torr_ai.inference.node import clear_layer_kernels

        clear_layer_kernels()

    def tearDown(self) -> None:
        from torr_ai.inference.node import clear_layer_kernels

        clear_layer_kernels()

    def _write_real_gguf(self, path: Path) -> list:
        from torr_ai.storage.cache import gguf_data_offset

        def w_string(value: str) -> bytes:
            encoded = value.encode("utf-8")
            return struct.pack("<Q", len(encoded)) + encoded

        def kv_string(key: str, value: str) -> bytes:
            return w_string(key) + struct.pack("<I", 8) + w_string(value)

        def kv_uint(key: str, value: int) -> bytes:
            return w_string(key) + struct.pack("<I", 4) + struct.pack("<I", value)

        def kv_str_array(key: str, values: list[str]) -> bytes:
            out = w_string(key) + struct.pack("<I", 9) + struct.pack("<I", 8) + struct.pack("<Q", len(values))
            for value in values:
                out += w_string(value)
            return out

        def identity(n: int = 4) -> list[float]:
            return [1.0 if r == c else 0.0 for r in range(n) for c in range(n)]

        # GGUF-layout (ggml ne0-contiguous): строка токена идёт подряд,
        # flat[t * hidden + h] — как пишет конвертер llama.cpp.
        embedding_rows = [[0.0] * 4 for _ in range(5)]
        embedding_rows[3] = [1.0, 0.03, 0.03, 0.03]
        embedding = [value for row in embedding_rows for value in row]
        output_rows = [[0.0] * 4 for _ in range(5)]
        output_rows[3] = [1.0, 0.0, 0.0, 0.0]
        output = [value for row in output_rows for value in row]
        specs: list[tuple[str, tuple[int, ...], list[float]]] = [
            ("tok_embeddings.weight", (4, 5), embedding),
            ("blk.0.attn_norm.weight", (4,), [1.0] * 4),
            ("blk.0.attn_q.weight", (4, 4), identity()),
            ("blk.0.attn_k.weight", (4, 4), identity()),
            ("blk.0.attn_v.weight", (4, 4), identity()),
            ("blk.0.attn_output.weight", (4, 4), identity()),
            ("blk.0.ffn_norm.weight", (4,), [1.0] * 4),
            ("blk.0.ffn_up.weight", (4, 4), identity()),
            ("blk.0.ffn_down.weight", (4, 4), identity()),
            ("output.weight", (4, 5), output),
        ]
        entries = [
            kv_string("tokenizer.ggml.model", "gpt2"),
            kv_str_array("tokenizer.ggml.tokens", self.TOKENS),
            kv_str_array("tokenizer.ggml.merges", ["h i"]),
            kv_uint("tokenizer.ggml.bos_token_id", 0),
            kv_uint("tokenizer.ggml.eos_token_id", 4),
        ]
        header = bytearray(b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", len(specs), len(entries)))
        for entry in entries:
            header.extend(entry)
        data = bytearray()
        for name, dims, values in specs:
            encoded = name.encode()
            header.extend(struct.pack("<Q", len(encoded)) + encoded)
            header.extend(struct.pack("<I", len(dims)))
            for dim in dims:
                header.extend(struct.pack("<Q", dim))
            header.extend(struct.pack("<I", 0) + struct.pack("<Q", len(data)))
            data.extend(struct.pack(f"<{len(values)}f", *values))
        header.extend(b"\0" * (gguf_data_offset(len(header)) - len(header)))
        path.write_bytes(bytes(header) + bytes(data))
        return [
            LayerInfo(0, "tok_embeddings.weight", 80, 0, 0),
            LayerInfo(1, "blk.0.attn_q.weight", 64, 0, 0),
            LayerInfo(2, "output.weight", 80, 0, 0),
        ]

    def _run(self, tmp: str, remote_layers: list[int], remote=None, temperature: float = 0.0, seed: int = 0, max_tokens: int = 3, system_prompt: str = ""):
        from types import SimpleNamespace

        from torr_ai.inference.adapters import DistributedAdapter

        path = Path(tmp) / "real.gguf"
        layers = self._write_real_gguf(path)
        plan = SimpleNamespace(
            entry_id="test/real-forward",
            local_layers=[i for i in range(3) if i not in remote_layers],
            remote_layers=list(remote_layers),
            estimated_rtt_ms=0.0,
            remote_node=lambda index: "node:1",
        )
        adapter = DistributedAdapter(
            remote,
            model_path_resolver=lambda release_id: (str(path), layers),
        )
        params = ChatParams(
            max_tokens=max_tokens, temperature=temperature, seed=seed, system_prompt=system_prompt
        )
        chunks = list(
            adapter.stream(
                "hi",
                params,
                Settings(),
                threading.Event(),
                [],
                plan=plan,
            )
        )
        return chunks

    def test_tokenizer_error_is_clean_chunk(self) -> None:
        """TEST-04: токен вне словаря фикстуры — терминальный tokenizer_error."""
        with tempfile.TemporaryDirectory() as tmp:
            chunks = self._run(tmp, remote_layers=[], system_prompt="Привет")
        final = chunks[-1]
        self.assertTrue(final.done)
        self.assertTrue(final.error)
        self.assertEqual(final.error_code, "tokenizer_error")
        self.assertIn("токенизатора", final.text)

    def test_real_forward_local_layers_stream_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            chunks = self._run(tmp, remote_layers=[])
        text = "".join(c.text for c in chunks)
        self.assertEqual(text, "hihihi")
        final = chunks[-1]
        self.assertTrue(final.done)
        self.assertIsNotNone(final.stats)
        self.assertEqual(final.stats.tokens, 3)

    def test_real_forward_remote_layer_via_rpc_client(self) -> None:
        from torr_ai.inference.node import layer_transform_with_kv

        class FakeRemote:
            def __init__(self) -> None:
                self.calls = 0

            def forward_state(self, address, entry_id, index, state, kv, window):
                self.calls += 1
                return layer_transform_with_kv(entry_id, index, state, kv, window)

        remote = FakeRemote()
        with tempfile.TemporaryDirectory() as tmp:
            chunks = self._run(tmp, remote_layers=[1], remote=remote)
        self.assertGreater(remote.calls, 0)
        text = "".join(c.text for c in chunks)
        self.assertEqual(text, "hihihi")

    def test_block_matches_independent_reference(self) -> None:
        """DIST-07: референс одного блока на позиции 0 посчитан независимо от ядра.

        Одна позиция: softmax внимания = [1], RoPE на позиции 0 — тождество,
        gate/V в фикстуре отсутствуют (V связан с K). Референс повторяет
        формулы блока вручную на реальных тензорах фикстуры.
        Сверка с бинарём llama.cpp — ручной шаг (бинаря в окружении/CI нет).
        """
        import numpy as np

        from torr_ai.inference.gguf import GGUFLayerKernel, GgufFile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny.gguf"
            write_tiny_gguf(path)
            activation = [0.2, -0.1, 0.35, 0.5]
            gguf = GgufFile(path)
            try:
                tensors = {
                    name: gguf.tensor(f"blk.0.{name}.weight")
                    for name in ("attn_norm", "attn_q", "attn_k", "attn_output", "ffn_norm", "ffn_up", "ffn_down")
                }
            finally:
                gguf.close()

            def rmsnorm(x, weight):
                return x / np.sqrt(np.mean(x * x) + 1e-5) * weight

            x = np.asarray(activation, dtype=np.float32)
            h = rmsnorm(x, tensors["attn_norm"])
            # tensor() отдаёт ggml-матрицы (in, out); линейное применение — транспонирование.
            q = tensors["attn_q"].T @ h
            k = tensors["attn_k"].T @ h
            v = k  # в фикстуре нет attn_v.weight — ядро связано K/V
            # Одна позиция: softmax([1]) = [1], RoPE(0) = identity, out = V.
            after_attn = x + tensors["attn_output"].T @ v
            h2 = rmsnorm(after_attn, tensors["ffn_norm"])
            block_out = after_attn + tensors["ffn_down"].T @ (tensors["ffn_up"].T @ h2)
            expected = block_out

            layers = [
                LayerInfo(0, "tok_embeddings.weight", 64, 0, 0),
                LayerInfo(1, "blk.0.attn_norm.weight", 64, 0, 0),
                LayerInfo(2, "output.weight", 64, 0, 0),
            ]
            kernel = GGUFLayerKernel(path, layers)
            try:
                output, kv = kernel.forward(1, activation, window=4)
            finally:
                kernel.close()
            self.assertEqual(len(kv["k"]), 1)
            for got, want in zip(output, expected.tolist()):
                self.assertAlmostEqual(got, float(want), places=5)

    def test_seeded_generation_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = self._run(tmp, remote_layers=[], temperature=0.7, seed=42, max_tokens=5)
            second = self._run(tmp, remote_layers=[], temperature=0.7, seed=42, max_tokens=5)
        self.assertEqual(
            "".join(c.text for c in first), "".join(c.text for c in second)
        )
        self.assertEqual(first[-1].stats.tokens, second[-1].stats.tokens)


class DistributedRerouteTests(unittest.TestCase):
    """DIST-10: потеря RPC-узла → телеметрия сбоя → reroute на запасной клон."""

    def setUp(self) -> None:
        from torr_ai.inference.node import clear_layer_kernels

        clear_layer_kernels()

    def tearDown(self) -> None:
        from torr_ai.inference.node import clear_layer_kernels

        clear_layer_kernels()

    def test_node_loss_reroutes_to_backup_clone(self) -> None:
        from types import SimpleNamespace

        from torr_ai.inference.adapters import DistributedAdapter
        from torr_ai.inference.node import (
            LayerNodeServer,
            LayerSource,
            RemoteLayerClient,
        )
        from torr_ai.inference.orchestrator import LayerOrchestrator

        helper = RealForwardTests("test_real_forward_local_layers_stream_tokens")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "real.gguf"
            layers = helper._write_real_gguf(path)
            size = path.stat().st_size
            signer = Signer(Path(tmp) / "key.key")
            manifest = sign_manifest(
                Manifest(
                    release_id="test/reroute",
                    name="reroute",
                    total_size=size,
                    piece_size=1024 * 1024,
                    files=[FileInfo("model.gguf", size)],
                    layers=layers,
                ),
                signer,
            )
            settings = Settings(mesh_secret="reroute-secret", layer_node_tls=False)

            def make_node(name: str):
                node = LayerNodeServer(settings, name, {})
                node.add_source(LayerSource(manifest, str(path)))
                return node, node.start(port=0)

            node_a, addr_a = make_node("node-a")
            node_b, addr_b = make_node("node-b")
            orch = LayerOrchestrator(settings)
            adapter = DistributedAdapter(
                RemoteLayerClient(settings),
                orchestrator=orch,
                model_path_resolver=lambda release_id: (str(path), layers),
            )

            def generate(plan):
                params = ChatParams(
                    max_tokens=3, temperature=0.0, seed=0, system_prompt=""
                )
                chunks = list(
                    adapter.stream(
                        "hi",
                        params,
                        Settings(),
                        threading.Event(),
                        [],
                        plan=plan,
                    )
                )
                text = "".join(
                    chunk.text
                    for chunk in chunks
                    if not getattr(chunk, "error", False)
                )
                return text, chunks

            def plan_to(address: str):
                return SimpleNamespace(
                    entry_id=manifest.release_id,
                    local_layers=[0, 2],
                    remote_layers=[1],
                    estimated_rtt_ms=0.0,
                    remote_node=lambda index, addr=address: addr,
                )

            try:
                local_plan = SimpleNamespace(
                    entry_id=manifest.release_id,
                    local_layers=[0, 1, 2],
                    remote_layers=[],
                    estimated_rtt_ms=0.0,
                    remote_node=lambda index: "",
                )
                baseline, _ = generate(local_plan)
                self.assertEqual(baseline, "hihihi")

                text_a, chunks_a = generate(plan_to(addr_a))
                self.assertEqual(text_a, baseline)

                node_a.stop()
                _text_dead, chunks_dead = generate(plan_to(addr_a))
                self.assertTrue(
                    any(getattr(chunk, "error", False) for chunk in chunks_dead),
                    chunks_dead,
                )
                snapshot = orch.snapshot()
                self.assertGreaterEqual(snapshot["stats"]["probe_failures"], 1)
                self.assertTrue(
                    any("clone-down" in str(event) for event in snapshot["events"]),
                    snapshot["events"],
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
                rebuilt = orch.reroute(
                    entry, peers, initial, failed_nodes={addr_a}
                )
                self.assertTrue(rebuilt.ready, rebuilt.reason)
                self.assertEqual(rebuilt.remote_node(1), addr_b)

                text_b, chunks_b = generate(rebuilt)
                self.assertEqual(text_b, baseline)

                snapshot = orch.snapshot(entry, peers)
                self.assertGreaterEqual(snapshot["stats"]["reroutes"], 1)
                self.assertTrue(
                    any("reroute" in str(event) for event in snapshot["events"]),
                    snapshot["events"],
                )
            finally:
                node_b.stop()


class ReleaseScriptTests(unittest.TestCase):
    """OPS-04: bump версии, извлечение/замена в обоих источниках, нарезка changelog."""

    def test_bump_and_parse_version(self) -> None:
        from tools.release import bump_version, format_version, parse_version

        self.assertEqual(parse_version("0.1.0"), (0, 1, 0))
        self.assertEqual(format_version((1, 2, 3)), "1.2.3")
        self.assertEqual(bump_version("0.1.0", "patch"), "0.1.1")
        self.assertEqual(bump_version("0.1.0", "minor"), "0.2.0")
        self.assertEqual(bump_version("0.1.0", "major"), "1.0.0")
        with self.assertRaises(ValueError):
            bump_version("0.1.0", "build")
        with self.assertRaises(ValueError):
            parse_version("1.0")
        with self.assertRaises(ValueError):
            parse_version("1.0.x")

    def test_extract_and_replace_version_in_both_sources(self) -> None:
        from tools.release import extract_version, replace_version

        init_text = '__version__ = "0.1.0"\n'
        installer_text = '#define MyAppVersion "0.1.0"\n'
        self.assertEqual(extract_version(init_text), "0.1.0")
        self.assertEqual(extract_version(installer_text), "0.1.0")
        self.assertEqual(replace_version(init_text, "0.2.0"), '__version__ = "0.2.0"\n')
        self.assertEqual(
            replace_version(installer_text, "0.2.0"), '#define MyAppVersion "0.2.0"\n'
        )
        with self.assertRaises(ValueError):
            extract_version("no version here")

    def test_cut_changelog_inserts_release_section(self) -> None:
        from tools.release import cut_changelog

        sample = "# Changelog\n\n## [Unreleased]\n\n### Added\n\n- X\n"
        cut = cut_changelog(sample, "0.1.0", "2026-12-10")
        self.assertEqual(
            cut,
            "# Changelog\n\n## [Unreleased]\n\n## [0.1.0] - 2026-12-10\n\n### Added\n\n- X\n",
        )
        with self.assertRaises(ValueError):
            cut_changelog("# Changelog\n", "0.1.0", "2026-12-10")


class BenchmarkRealForwardTests(unittest.TestCase):
    """OPS-05: real-режим tools/benchmark.py идёт настоящим forward (без заглушек)."""

    def test_real_forward_on_fixture_file(self) -> None:
        from tools.benchmark import benchmark_real_forward

        helper = RealForwardTests("test_real_forward_local_layers_stream_tokens")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "real.gguf"
            helper._write_real_gguf(path)
            result = benchmark_real_forward(str(path), tokens=3, prompt="hi")
        self.assertEqual(result["tokens"], 3)
        self.assertGreater(result["tok_per_s"], 0.0)
        self.assertIn("hihihi"[:3], result["text_sample"])

    def test_distributed_forward_on_fixture_file(self) -> None:
        """PERF-02: RPC-диапазон блоков на фикстуре даёт тот же текст."""
        from tools.benchmark import benchmark_distributed_forward

        helper = RealForwardTests("test_real_forward_local_layers_stream_tokens")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "real.gguf"
            helper._write_real_gguf(path)
            result = benchmark_distributed_forward(
                str(path), tokens=2, prompt="hi", remote_start=0, remote_count=1
            )
        self.assertEqual(result["tokens"], 2)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["remote_layers"], [1])
        self.assertEqual(result["text_sample"], "hihi")


class KvSessionTests(unittest.TestCase):
    """DIST-05: KV на владельце слоя по сессии, скользящее окно, LRU-ограничение."""

    def test_kv_store_window_isolation_and_eviction(self) -> None:
        from torr_ai.inference.node import MAX_KV_SESSIONS, LayerNodeServer

        server = LayerNodeServer(Settings(mesh_secret="kv-store"), "node-store", {})
        key_a = ("rel", 0, "session-a")
        server._kv_put(key_a, [[1.0], [2.0], [3.0], [4.0]], dim=1, window=2)
        self.assertEqual(server._kv_load(key_a, dim=1, window=2), [[3.0], [4.0]])
        self.assertEqual(server._kv_load(("rel", 0, "other"), dim=1, window=4), [])
        for i in range(MAX_KV_SESSIONS + 5):
            server._kv_put(("rel", 0, f"s{i}"), [[float(i)]], dim=1, window=4)
        self.assertEqual(len(server._kv_store), MAX_KV_SESSIONS)
        self.assertEqual(server._kv_load(("rel", 0, "s0"), dim=1, window=4), [])

    def test_rpc_session_kv_is_owned_by_node(self) -> None:
        from torr_ai.inference.node import (
            LayerNodeServer,
            LayerSource,
            RemoteLayerClient,
            layer_transform_with_kv,
        )
        from torr_ai.trust.signing import Signer

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(mesh_secret="kv-session-secret")
            manifest = small_manifest(Signer(Path(tmp) / "key.key"))
            node = LayerNodeServer(
                settings, "node-kv-session", {manifest.release_id: LayerSource(manifest)}
            )
            address = node.start(port=0)
            client = RemoteLayerClient(settings)
            try:
                first, kv1 = client.forward_state(
                    address, manifest.release_id, 0, [0.1, -0.2, 0.3], window=4, session="chat-1"
                )
                # PERF-06: в сессионном режиме KV в ответ не возвращается.
                self.assertEqual(kv1, [])
                # Клиент не присылает KV второй раз — узел помнит сессию сам:
                # результат равен локальному stub с KV=[первый результат].
                second, kv2 = client.forward_state(
                    address, manifest.release_id, 0, [0.4, -0.5, 0.6], kv=[], window=4, session="chat-1"
                )
                self.assertEqual(kv2, [])
                expected_second, _ = layer_transform_with_kv(
                    manifest.release_id, 0, [0.4, -0.5, 0.6], [first], 4
                )
                self.assertEqual(second, expected_second)
                third, kv_other = client.forward_state(
                    address, manifest.release_id, 0, [0.1, 0.2, 0.3], kv=[], window=4, session="chat-2"
                )
                self.assertEqual(kv_other, [])
                expected_third, _ = layer_transform_with_kv(
                    manifest.release_id, 0, [0.1, 0.2, 0.3], [], 4
                )
                self.assertEqual(third, expected_third)
            finally:
                node.stop()


class DistRpcRetryTests(unittest.TestCase):
    """DIST-06: retry транзиентных сбоев RPC, читаемые HTTP-ошибки, отмена."""

    def _signed_response(self, settings, activation, kv):
        from torr_ai.inference.node import canonical_json, hmac_hex

        payload = {
            "release": "test/model-q4",
            "index": 0,
            "activation": activation,
            "sha256": hashlib.sha256(canonical_json(activation)).hexdigest(),
            "kv": kv,
            "kv_sha256": hashlib.sha256(canonical_json(kv)).hexdigest(),
            "window": 4,
            "session": "",
        }
        body = canonical_json(payload)
        headers = {
            "X-TorrAi-Sig": hmac_hex(settings.mesh_secret, hashlib.sha256(body).digest()),
            "X-TorrAi-Sha256": hashlib.sha256(body).hexdigest(),
        }

        class FakeResponse:
            def __init__(self) -> None:
                self.headers = headers

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self) -> bytes:
                return body

        return FakeResponse()

    def test_session_mode_omits_kv_from_request_body(self) -> None:
        """DIST-14: при session клиент не тащит KV в теле (сервер игнорирует)."""
        from torr_ai.inference import node as node_module
        from torr_ai.inference.node import RemoteLayerClient

        settings = Settings(mesh_secret="retry-secret", layer_node_tls=False)
        captured: list[dict] = []

        def fake_urlopen(request, timeout=None, context=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            return self._signed_response(settings, [0.1, 0.2], [[0.1, 0.2]])

        original = node_module.urllib.request.urlopen
        node_module.urllib.request.urlopen = fake_urlopen
        try:
            client = RemoteLayerClient(settings)
            client.forward_state(
                "127.0.0.1:1", "test/model-q4", 0, [0.1, 0.2],
                kv=[[9.0, 9.0]], window=4, session="s1",
            )
            client.forward_state(
                "127.0.0.1:1", "test/model-q4", 0, [0.1, 0.2],
                kv=[[9.0, 9.0]], window=4,
            )
        finally:
            node_module.urllib.request.urlopen = original
        self.assertEqual(captured[0]["kv"], [])
        self.assertEqual(captured[0]["session"], "s1")
        self.assertEqual(captured[1]["kv"], [[9.0, 9.0]])

    def test_session_response_without_kv_body_accepted(self) -> None:
        """PERF-06: kv=[] + kv_len принимается; в запросе kv_accept выставлен."""
        from torr_ai.inference import node as node_module
        from torr_ai.inference.node import RemoteLayerClient, canonical_json, hmac_hex

        settings = Settings(mesh_secret="retry-secret", layer_node_tls=False)
        captured: list[dict] = []

        def fake_urlopen(request, timeout=None, context=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            payload = {
                "release": "test/model-q4",
                "index": 0,
                "activation": [0.1, 0.2],
                "sha256": hashlib.sha256(canonical_json([0.1, 0.2])).hexdigest(),
                "kv": [],
                "kv_len": 1,
                "kv_sha256": "",  # PERF-07: omit-режим хеш не требует
                "window": 4,
                "session": "s1",
            }
            body = canonical_json(payload)
            headers = {
                "X-TorrAi-Sig": hmac_hex(settings.mesh_secret, hashlib.sha256(body).digest()),
                "X-TorrAi-Sha256": hashlib.sha256(body).hexdigest(),
            }

            class FakeResponse:
                def __init__(self) -> None:
                    self.headers = headers

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self) -> bytes:
                    return body

            return FakeResponse()

        original = node_module.urllib.request.urlopen
        node_module.urllib.request.urlopen = fake_urlopen
        try:
            client = RemoteLayerClient(settings)
            values, kv = client.forward_state(
                "127.0.0.1:1", "test/model-q4", 0, [0.1, 0.2],
                kv=[[9.0, 9.0]], window=4, session="s1",
            )
        finally:
            node_module.urllib.request.urlopen = original
        self.assertTrue(captured[0].get("kv_accept"))
        self.assertEqual(captured[0]["kv"], [])
        self.assertEqual(values, [0.1, 0.2])
        self.assertEqual(kv, [])

    def test_retry_on_503_then_success(self) -> None:
        from torr_ai.inference import node as node_module
        from torr_ai.inference.node import RemoteLayerClient

        settings = Settings(mesh_secret="retry-secret", layer_node_tls=False)
        calls = {"count": 0}

        def fake_urlopen(request, timeout=None, context=None):
            calls["count"] += 1
            if calls["count"] == 1:
                raise urllib.error.HTTPError(
                    "http://127.0.0.1:1/v1/forward",
                    503,
                    "Service Unavailable",
                    {},
                    io.BytesIO(b'{"error":"node busy"}'),
                )
            return self._signed_response(settings, [0.1, 0.2], [[0.1, 0.2]])

        original = node_module.urllib.request.urlopen
        node_module.urllib.request.urlopen = fake_urlopen
        try:
            client = RemoteLayerClient(settings, forward_retries=1)
            values, kv = client.forward_state(
                "127.0.0.1:1", "test/model-q4", 0, [0.1, 0.2], window=4
            )
        finally:
            node_module.urllib.request.urlopen = original
        self.assertEqual(calls["count"], 2)
        self.assertEqual(values, [0.1, 0.2])
        self.assertEqual(kv, [[0.1, 0.2]])

    def test_http_400_not_retried_and_detail_shown(self) -> None:
        from torr_ai.inference import node as node_module
        from torr_ai.inference.node import NodeUnavailable, RemoteLayerClient

        settings = Settings(mesh_secret="retry-secret", layer_node_tls=False)
        calls = {"count": 0}

        def fake_urlopen(request, timeout=None, context=None):
            calls["count"] += 1
            raise urllib.error.HTTPError(
                "http://127.0.0.1:1/v1/forward",
                400,
                "Bad Request",
                {},
                io.BytesIO(b'{"error":"bad layer"}'),
            )

        original = node_module.urllib.request.urlopen
        node_module.urllib.request.urlopen = fake_urlopen
        try:
            client = RemoteLayerClient(settings, forward_retries=3)
            with self.assertRaises(NodeUnavailable) as ctx:
                client.forward_state("127.0.0.1:1", "test/model-q4", 0, [0.1], window=4)
        finally:
            node_module.urllib.request.urlopen = original
        self.assertEqual(calls["count"], 1)
        self.assertIn("HTTP 400", str(ctx.exception))
        self.assertIn("bad layer", str(ctx.exception))

    def test_connection_failure_retries_exhausted(self) -> None:
        from torr_ai.inference import node as node_module
        from torr_ai.inference.node import NodeUnavailable, RemoteLayerClient

        settings = Settings(mesh_secret="retry-secret", layer_node_tls=False)
        calls = {"count": 0}

        def fake_urlopen(request, timeout=None, context=None):
            calls["count"] += 1
            raise urllib.error.URLError("connection refused")

        original = node_module.urllib.request.urlopen
        node_module.urllib.request.urlopen = fake_urlopen
        try:
            client = RemoteLayerClient(settings, forward_retries=1)
            with self.assertRaises(NodeUnavailable):
                client.forward_state("127.0.0.1:1", "test/model-q4", 0, [0.1], window=4)
        finally:
            node_module.urllib.request.urlopen = original
        self.assertEqual(calls["count"], 2)

    def test_cancel_before_attempt(self) -> None:
        from torr_ai.inference.node import NodeUnavailable, RemoteLayerClient

        settings = Settings(mesh_secret="retry-secret", layer_node_tls=False)
        client = RemoteLayerClient(settings)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(NodeUnavailable):
            client.forward_state(
                "127.0.0.1:1", "test/model-q4", 0, [0.1], window=4, cancel=cancel
            )


class RealForwardProbeTests(unittest.TestCase):
    """DIST-08: проба реального forward для честного UI-индикатора режима."""

    def test_probe_default_mode_without_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            try:
                self.assertEqual(service.settings.inference_mode, "distributed")
                ok, reason = service.gateway.real_forward_probe(None)
                self.assertFalse(ok)
                self.assertIn("не выбрана", reason)
            finally:
                service.shutdown()

    def test_set_mode_rejects_unknown_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            try:
                with self.assertRaises(ValueError):
                    service.gateway.set_mode("demo")
                self.assertEqual(service.settings.inference_mode, "distributed")
            finally:
                service.shutdown()

    def test_settings_store_migrates_legacy_demo_mode(self) -> None:
        from torr_ai.app.settings_store import SettingsStore

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text('{"inference_mode": "demo"}', encoding="utf-8")
            self.assertEqual(SettingsStore(path).load().inference_mode, "distributed")

    def test_probe_distributed_without_tokenizer_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            try:
                service.gateway.set_mode("distributed")
                write_tiny_gguf(Path(tmp) / "model.gguf")
                manifest = small_manifest(service.signer)
                entry = TorrentEntry(manifest=manifest, path=tmp)
                ok, reason = service.gateway.real_forward_probe(entry)
                self.assertFalse(ok)
                self.assertIn("токенизатор", reason)
            finally:
                service.shutdown()

    def test_probe_distributed_with_real_gguf(self) -> None:
        from torr_ai.inference.node import clear_layer_kernels

        clear_layer_kernels()
        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            try:
                service.gateway.set_mode("distributed")
                helper = RealForwardTests("test_real_forward_local_layers_stream_tokens")
                model_dir = Path(tmp) / "model"
                model_dir.mkdir(parents=True)
                layers = helper._write_real_gguf(model_dir / "real.gguf")
                manifest = Manifest(
                    release_id="test/probe-real",
                    name="Probe Real",
                    total_size=4096,
                    piece_size=1024,
                    files=[FileInfo("model/real.gguf", 4096)],
                    layers=layers,
                )
                entry = TorrentEntry(manifest=manifest, path=tmp)
                ok, reason = service.gateway.real_forward_probe(entry)
                self.assertTrue(ok, reason)
                # Повторная проба — из кэша, результат тот же.
                ok2, _reason2 = service.gateway.real_forward_probe(entry)
                self.assertTrue(ok2)
            finally:
                clear_layer_kernels()
                service.shutdown()


class I18nTests(unittest.TestCase):
    """UI-01: словарь RU/EN, fallback, подписка на смену языка."""

    def tearDown(self) -> None:
        from torr_ai.ui import i18n

        i18n.set_language("ru")

    def test_ru_default_and_en_switch(self) -> None:
        from torr_ai.ui import i18n

        i18n.set_language("ru")
        self.assertEqual(i18n.t("tab.chat"), "Чат")
        i18n.set_language("en")
        self.assertEqual(i18n.t("tab.chat"), "Chat")
        self.assertEqual(i18n.language(), "en")

    def test_unknown_language_falls_back_to_ru(self) -> None:
        from torr_ai.ui import i18n

        i18n.set_language("de")
        self.assertEqual(i18n.language(), "ru")
        self.assertEqual(i18n.t("tab.torrents"), "Торренты")

    def test_missing_key_and_format(self) -> None:
        from torr_ai.ui import i18n

        self.assertEqual(i18n.t("no.such.key"), "no.such.key")
        i18n.set_language("en")
        self.assertIn("1.0", i18n.t("window.title", version="1.0"))

    def test_subscribers_notified_on_switch(self) -> None:
        from torr_ai.ui import i18n

        seen: list[str] = []

        def callback() -> None:
            seen.append(i18n.language())

        i18n.subscribe(callback)
        try:
            i18n.set_language("en")
            i18n.set_language("en")  # без изменений — без уведомления
        finally:
            i18n.unsubscribe(callback)
        self.assertEqual(seen, ["en"])

    def test_settings_default_language_ru(self) -> None:
        self.assertEqual(Settings().ui_language, "ru")

    def test_ru_en_key_parity(self) -> None:
        from torr_ai.ui.i18n import STRINGS

        self.assertEqual(set(STRINGS["ru"]), set(STRINGS["en"]))

    def test_no_dead_dictionary_keys(self) -> None:
        """ERR-08: каждый ключ словаря встречается в коде (литерал или f-префикс)."""
        from torr_ai.ui.i18n import STRINGS

        ui_root = Path(__file__).resolve().parent.parent / "torr_ai"
        blob = ""
        for path in sorted(ui_root.rglob("*.py")):
            if path.name == "i18n.py":
                continue
            blob += path.read_text(encoding="utf-8", errors="replace") + "\n"
        dead = []
        for key in sorted(set(STRINGS["ru"]) | set(STRINGS["en"])):
            if f'"{key}"' in blob or f"'{key}'" in blob:
                continue
            prefix = key.rsplit(".", 1)[0] + "."
            if f'f"{prefix}' in blob or f"f'{prefix}" in blob:
                continue
            dead.append(key)
        self.assertEqual(dead, [])

    def test_human_units_follow_language(self) -> None:
        from torr_ai.ui import i18n
        from torr_ai.ui.theme import human_size, human_time

        try:
            i18n.set_language("ru")
            self.assertEqual(human_size(2048), "2.0 КБ")
            self.assertEqual(human_time(125), "2 мин 5 с")
            i18n.set_language("en")
            self.assertEqual(human_size(2048), "2.0 KB")
            self.assertEqual(human_time(125), "2 min 5s")
        finally:
            i18n.set_language("ru")


class ThemeTests(unittest.TestCase):
    """UI-10: тёмная/светлая/системная тема."""

    def test_resolve_theme(self) -> None:
        from torr_ai.ui.theme import resolve_theme

        self.assertEqual(resolve_theme("dark"), "dark")
        self.assertEqual(resolve_theme("LIGHT"), "light")
        self.assertEqual(resolve_theme("system", system_is_light=True), "light")
        self.assertEqual(resolve_theme("system", system_is_light=False), "dark")
        self.assertEqual(resolve_theme("system"), "dark")
        self.assertEqual(resolve_theme("bogus"), "dark")
        self.assertEqual(resolve_theme(None), "dark")

    def test_stylesheets_differ_and_legacy_constant_is_dark(self) -> None:
        from torr_ai.ui.theme import STYLESHEET, stylesheet

        self.assertIn("#1e1f22", stylesheet("dark"))
        self.assertIn("#eef0f3", stylesheet("light"))
        self.assertNotEqual(stylesheet("dark"), stylesheet("light"))
        self.assertEqual(STYLESHEET, stylesheet("dark"))

    def test_settings_default_theme_dark(self) -> None:
        self.assertEqual(Settings().ui_theme, "dark")

    def test_font_scale_in_stylesheet(self) -> None:
        from torr_ai.ui.theme import stylesheet

        self.assertIn("font-size: 12px", stylesheet("dark", 1.0))
        self.assertIn("font-size: 15px", stylesheet("dark", 1.25))
        self.assertEqual(Settings().ui_font_scale, 1.0)

    def test_palette_contrast_aa(self) -> None:
        from torr_ai.ui.theme import _PALETTES

        def luminance(hex_color: str) -> float:
            rgb = [int(hex_color[i : i + 2], 16) / 255.0 for i in (1, 3, 5)]
            linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
            return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

        def contrast(fg: str, bg: str) -> float:
            l1, l2 = sorted((luminance(fg), luminance(bg)), reverse=True)
            return (l1 + 0.05) / (l2 + 0.05)

        for theme in ("dark", "light"):
            palette = _PALETTES[theme]
            self.assertGreaterEqual(contrast(palette["text"], palette["bg"]), 4.5, theme)
            self.assertGreaterEqual(contrast(palette["text"], palette["pane"]), 4.5, theme)


class ToastLogTests(unittest.TestCase):
    """UI-11: журнал ошибок (порядок, ограничение, очистка, формат строки)."""

    def test_record_order_cap_and_clear(self) -> None:
        from torr_ai.ui.toasts import MAX_ERRORS, ErrorLog

        log = ErrorLog(capacity=3)
        log.record("T1", "first", timestamp=1000.0)
        log.record("T2", "second", timestamp=2000.0)
        items = log.items()
        self.assertEqual([item.title for item in items], ["T2", "T1"])
        for i in range(MAX_ERRORS + 10):
            log.record("X", f"e{i}")
        self.assertEqual(len(log), 3)
        log.clear()
        self.assertEqual(len(log), 0)
        self.assertEqual(log.items(), [])

    def test_format_error_line(self) -> None:
        from torr_ai.ui.toasts import ErrorLog, format_error_line

        log = ErrorLog()
        record = log.record("Проверка", "плохой кусок", timestamp=0.0)
        line = format_error_line(record)
        self.assertIn("Проверка: плохой кусок", line)


class TorrentFilterTests(unittest.TestCase):
    """UI-03: поиск/фильтр по статусу и числовые ключи сортировки таблицы."""

    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls._app = QApplication.instance() or QApplication([])

    @staticmethod
    def _entry(name: str, status, **kwargs):
        from types import SimpleNamespace

        manifest = SimpleNamespace(name=name, license="MIT", infohash="ab" * 20)
        return SimpleNamespace(
            id=f"rel/{name}",
            manifest=manifest,
            status=status,
            progress=kwargs.get("progress", 0.0),
            layers_ready=2,
            dl_speed=kwargs.get("dl_speed", 0.0),
            ul_speed=0.0,
            seeds=0,
            peers=0,
            eta=-1,
            priority=5,
            health="ok",
            total_size=0,
        )

    def test_matches_filter_text_and_status(self) -> None:
        from torr_ai.core.models import ModelStatus
        from torr_ai.ui.torrents_view import entry_matches_filter

        entry = self._entry("TinyLlama", ModelStatus.READY)
        self.assertTrue(entry_matches_filter(entry, "tiny"))
        self.assertTrue(entry_matches_filter(entry, "MIT"))
        self.assertTrue(entry_matches_filter(entry, ""))
        self.assertFalse(entry_matches_filter(entry, "zzz"))
        self.assertTrue(entry_matches_filter(entry, "", "READY"))
        self.assertFalse(entry_matches_filter(entry, "", "PARTIAL"))

    def test_sort_keys_are_numeric(self) -> None:
        from torr_ai.core.models import ModelStatus
        from torr_ai.ui.torrents_view import torrent_sort_key

        small = self._entry("b", ModelStatus.READY, dl_speed=10.0)
        small.manifest.total_size = 100
        big = self._entry("a", ModelStatus.PARTIAL, dl_speed=2.0)
        big.manifest.total_size = 1000
        self.assertLess(torrent_sort_key(small, 1), torrent_sort_key(big, 1))
        self.assertGreater(torrent_sort_key(small, 4), torrent_sort_key(big, 4))
        self.assertLess(torrent_sort_key(big, 0), torrent_sort_key(small, 0))

    def test_less_than_and_data_never_raise_into_qt(self) -> None:
        """ERR-10: битые записи не бросают исключения в C++ сортировку/рендер."""
        from types import SimpleNamespace

        from torr_ai.core.models import ModelStatus
        from torr_ai.ui.torrents_view import TorrentFilterProxy, TorrentTableModel

        def bad(name: str):
            return SimpleNamespace(
                id=f"bad/{name}",
                manifest=SimpleNamespace(name=name),  # нет total_size/license/infohash
                status=ModelStatus.READY,
                progress=0.0,
                layers_ready=0,
                dl_speed=0.0,
                ul_speed=0.0,
                seeds=0,
                peers=0,
                eta=-1,
                priority=5,
                health="",
            )

        model = TorrentTableModel(lambda: [bad("a"), bad("b")], None)
        proxy = TorrentFilterProxy()
        proxy.setSourceModel(model)
        left = proxy.mapFromSource(model.index(0, 1))
        right = proxy.mapFromSource(model.index(1, 1))
        self.assertIsInstance(proxy.lessThan(left, right), bool)
        self.assertIsNone(model.data(model.index(0, 1)))

    def test_model_refresh_signals(self) -> None:
        """ERR-11: refresh без голого layoutChanged — dataChanged/reset по сигнатуре."""
        from torr_ai.core.models import ModelStatus
        from torr_ai.ui.torrents_view import TorrentTableModel

        entries = [
            self._entry("alpha", ModelStatus.READY),
            self._entry("beta", ModelStatus.PARTIAL),
        ]
        model = TorrentTableModel(lambda: entries, None)
        changed: list[int] = []
        laid_out: list[int] = []
        model.dataChanged.connect(lambda *a: changed.append(1))
        model.layoutChanged.connect(lambda *a: laid_out.append(1))

        model.refresh()  # первая сигнатура — reset
        self.assertEqual(model.rowCount(), 2)
        self.assertEqual(changed, [])
        self.assertEqual(laid_out, [])

        entries[0].progress = 0.9
        model.refresh()  # тот же состав — только dataChanged
        self.assertEqual(len(changed), 1)
        self.assertEqual(laid_out, [])

        entries.reverse()
        model.refresh()  # новый порядок — reset, не dataChanged
        self.assertEqual(len(changed), 1)
        self.assertEqual(laid_out, [])
        self.assertEqual(model.entry_at(0).id, entries[0].id)

    def test_refresh_throttles_details_update(self) -> None:
        """ERR-10: тяжёлый update деталей — по смене выбора или раз в 5 тиков."""
        from torr_ai.ui.torrents_view import TorrentsView

        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                first = service.add_torrent(small_manifest(service.signer))
                second_manifest = small_manifest(service.signer)
                second_manifest.release_id = "test/model-q4-second"
                second = service.add_torrent(second_manifest)
                view = TorrentsView(service)
                calls: list[str] = []
                original = view.details.update

                def counting(entry, plan=None):
                    calls.append(entry.id if entry else None)
                    return original(entry, plan)

                view.details.update = counting
                view._selected = first.id
                view._details_id = first.id
                view._refresh_count = 0
                calls.clear()
                for _ in range(4):
                    view.refresh()
                self.assertEqual(calls, [])
                view.refresh()
                self.assertEqual(calls, [first.id])
                calls.clear()
                view._selected = second.id
                view.refresh()
                self.assertEqual(calls, [second.id])
                view.close()
            finally:
                service.store.close()

    def test_ready_transition_uses_toast_not_modal(self) -> None:
        """ERR-10: готовность модели из таймера не открывает модальный диалог."""
        from PySide6.QtWidgets import QMessageBox

        from torr_ai.ui.torrents_view import TorrentsView

        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                entry = service.add_torrent(small_manifest(service.signer))
                entry.progress = 0.5
                entry.verification = VerificationVerdict("Unverified", "", False, False)
                view = TorrentsView(service)
                view.refresh()  # засевает _ready_seen без готовых
                questions: list = []
                infos: list = []
                orig_question = QMessageBox.question
                orig_info = QMessageBox.information
                QMessageBox.question = staticmethod(
                    lambda *a, **k: questions.append(a) or QMessageBox.StandardButton.No
                )
                QMessageBox.information = staticmethod(
                    lambda *a, **k: infos.append(a) or QMessageBox.StandardButton.Ok
                )
                try:
                    entry.progress = 1.0
                    entry.verification = VerificationVerdict("Verified", "s", True, True)
                    view._notify_ready_transitions()
                finally:
                    QMessageBox.question = orig_question
                    QMessageBox.information = orig_info
                self.assertEqual(questions, [])
                self.assertIn(entry.id, view._ready_notified)
                view.close()
            finally:
                service.store.close()


class SettingsExchangeTests(unittest.TestCase):
    """UI-06: экспорт без секретов, импорт с сохранением секретов, валидация путей."""

    def test_export_excludes_secrets(self) -> None:
        from torr_ai.ui.settings_view import export_settings_dict

        settings = Settings(mesh_secret="top-secret", quota_gb=42)
        exported = export_settings_dict(settings)
        self.assertNotIn("mesh_secret", exported)
        self.assertEqual(exported["quota_gb"], 42)

    def test_import_preserves_secret_and_ignores_unknown(self) -> None:
        from torr_ai.ui.settings_view import import_settings_dict

        base = Settings(mesh_secret="keep-me", quota_gb=1)
        imported = import_settings_dict(
            {"quota_gb": 99, "mesh_secret": "hacked", "no_such_field": 1}, base
        )
        self.assertEqual(imported.mesh_secret, "keep-me")
        self.assertEqual(imported.quota_gb, 99)

    def test_import_rejects_non_object(self) -> None:
        from torr_ai.ui.settings_view import import_settings_dict

        with self.assertRaises(ValueError):
            import_settings_dict(["not", "a", "dict"], Settings())

    def test_validate_settings_paths(self) -> None:
        from torr_ai.ui.settings_view import validate_settings_paths

        with tempfile.TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "a-file"
            file_path.write_bytes(b"x")
            problems = validate_settings_paths(
                str(Path(tmp) / "missing-server"),
                str(file_path),
                tmp,
                "ftp://bad.example/x, https://ok.example/m.gguf",
            )
            self.assertEqual(len(problems), 3)
            self.assertEqual(validate_settings_paths("", "", "", "https://ok.example/x"), [])


class OrchestratorActionTests(unittest.TestCase):
    """UI-07: репликация выбранного слоя сервисом."""

    def test_replicate_layer_without_peers_returns_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                entry = service.add_torrent(small_manifest(service.signer))
                self.assertFalse(service.replicate_layer(entry.id, 0))
                with self.assertRaises(RuntimeError):
                    service.replicate_layer("local/missing", 0)
                with self.assertRaises(RuntimeError):
                    service.replicate_layer(entry.id, 999)
            finally:
                service.store.close()

    def test_replicate_layer_failure_log_is_deduped(self) -> None:
        """ERR-03: повторный отказ того же пира по слою не спамит лог."""
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                entry = service.add_torrent(small_manifest(service.signer))
                entry.manifest.layers[0].sha256 = "ab" * 32

                def failing_fetch(*_args, **_kwargs):
                    raise RuntimeError("HTTP Error 404: Not Found")

                service.remote_layers.fetch_layer = failing_fetch
                peer = SimpleNamespace(address="https://127.0.0.1:9")
                self.assertFalse(service._replicate_layer(entry, 0, peer))
                self.assertFalse(service._replicate_layer(entry, 0, peer))
                rows = service.store.conn.execute(
                    "SELECT payload FROM events WHERE topic = 'log'"
                ).fetchall()
                hits = []
                for row in rows:
                    raw = str(row[0])
                    try:
                        text = json.loads(raw)
                    except Exception:
                        text = raw
                    if isinstance(text, str) and "не отдал слой 0" in text:
                        hits.append(text)
                self.assertEqual(len(hits), 1, hits)
            finally:
                service.store.close()

    def test_heal_passes_do_not_spam_sha256_log(self) -> None:
        """ERR-04: повторные heal-проходы по слою без SHA-256 — одна строка лога."""
        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                service.settings.webseeds_enabled = True
                service.webseeds.fetch_layer = lambda *_a, **_k: None
                # Синтетический манифест без хешей кусков _layer_bytes_ok
                # считает вакуумно True — форсируем вход в R1-ветку.
                service._layer_bytes_ok = lambda *_a, **_k: False
                entry = service.add_torrent(small_manifest(service.signer))
                for layer in entry.manifest.layers[1:]:
                    layer.sha256 = "cd" * 32
                entry.manifest.layers[0].sha256 = ""
                service.download_from_webseeds(entry)
                service.download_from_webseeds(entry)
                hits = []
                for row in service.store.conn.execute(
                    "SELECT payload FROM events WHERE topic = 'log'"
                ):
                    raw = str(row[0])
                    try:
                        text = json.loads(raw)
                    except Exception:
                        text = raw
                    if isinstance(text, str) and "у слоя нет SHA-256" in text:
                        hits.append(text)
                self.assertEqual(len(hits), 1, hits)
            finally:
                service.store.close()

    def test_replicate_layer_sha256_log_deduped(self) -> None:
        """ERR-04: _replicate_layer по слою без SHA-256 не спамит R1 в лог."""
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                entry = service.add_torrent(small_manifest(service.signer))
                entry.manifest.layers[0].sha256 = ""
                peer = SimpleNamespace(address="https://127.0.0.1:9")
                self.assertFalse(service._replicate_layer(entry, 0, peer))
                self.assertFalse(service._replicate_layer(entry, 0, peer))
                hits = []
                for row in service.store.conn.execute(
                    "SELECT payload FROM events WHERE topic = 'log'"
                ):
                    raw = str(row[0])
                    try:
                        text = json.loads(raw)
                    except Exception:
                        text = raw
                    if isinstance(text, str) and "у слоя нет SHA-256" in text:
                        hits.append(text)
                self.assertEqual(len(hits), 1, hits)
            finally:
                service.store.close()


class ChatDraftTests(unittest.TestCase):
    """CHAT-01: пустой черновик чата и удаление последнего чата."""

    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls._app = QApplication.instance() or QApplication([])

    def test_draft_chat_and_last_delete(self) -> None:
        from unittest import mock

        from PySide6.QtWidgets import QMessageBox

        from torr_ai.ui.chat_view import ChatView

        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            chat = ChatView(service)
            try:
                self.assertEqual(service.gateway.sessions(), [])
                self.assertEqual(chat.session.id, "")
                chat.new_chat()
                self.assertEqual(len(service.gateway.sessions()), 1)
                session_id = chat.session.id
                with mock.patch.object(
                    QMessageBox,
                    "question",
                    return_value=QMessageBox.StandardButton.Yes,
                ):
                    chat._delete_session(session_id)
                self.assertEqual(service.gateway.sessions(), [])
                self.assertEqual(chat.session.id, "")
                chat.close()
            finally:
                service.shutdown()
                service.store.close()


class ReleaseDeleteTests(unittest.TestCase):
    """MODEL-10: полное удаление релиза с очисткой кэша и истории."""

    def test_full_delete_removes_files_seed_view_torrent_and_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                manifest = small_manifest(service.signer)
                entry = service.add_torrent(manifest)
                target = Path(entry.path) / manifest.files[0].path
                target.write_bytes(b"x" * 2048)
                seed_view = Path(service.storage.hardlink_view(manifest))
                service.storage.save_torrent_bytes(entry.id, b"dummy-torrent")
                service.gateway.new_session(entry.id)
                self.assertTrue(any(s.release_id == entry.id for s in service.store.list_sessions()))

                result = service.remove_torrent(entry.id, delete_files=True)

                self.assertIsNone(service.entry(entry.id))
                self.assertFalse(service.storage.release_dir(entry.id).exists())
                self.assertFalse(seed_view.exists())
                self.assertFalse(service.storage.torrent_path(entry.id).exists())
                self.assertGreater(int(result["bytes_freed"]), 0)
                self.assertGreaterEqual(int(result["sessions_removed"]), 1)
                self.assertFalse(
                    any(s.release_id == entry.id for s in service.store.list_sessions())
                )
            finally:
                service.store.close()

    def test_default_remove_keeps_files_and_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                manifest = small_manifest(service.signer)
                entry = service.add_torrent(manifest)
                target = Path(entry.path) / manifest.files[0].path
                target.write_bytes(b"y" * 1024)
                service.gateway.new_session(entry.id)
                result = service.remove_torrent(entry.id)
                self.assertFalse(result["files_deleted"])
                self.assertIsNone(service.entry(entry.id))
                self.assertTrue(target.is_file())
                self.assertTrue(
                    any(s.release_id == entry.id for s in service.store.list_sessions())
                )
            finally:
                service.store.close()


class ImportRecommendationTests(unittest.TestCase):
    """MODEL-09: рекомендации куска/слоёв по размеру модели."""

    def test_tiers(self) -> None:
        from torr_ai.storage.cache import import_recommendations

        mib = 1024 * 1024
        self.assertEqual(import_recommendations(10 * mib)["piece_mb"], 1)
        self.assertEqual(import_recommendations(10 * mib)["layers"], 8)
        self.assertEqual(import_recommendations(1 * 1024 * mib)["piece_mb"], 4)
        self.assertEqual(import_recommendations(4 * 1024 * mib)["piece_mb"], 16)
        self.assertEqual(import_recommendations(4 * 1024 * mib)["layers"], 32)
        big = import_recommendations(70 * 1024 * mib)
        self.assertEqual(big["piece_mb"], 32)
        self.assertEqual(big["piece_size"], 32 * mib)
        self.assertEqual(import_recommendations(0)["piece_mb"], 1)


class LogFilterAndCsvTests(unittest.TestCase):
    """UI-13/UI-12: уровни лога и CSV-экспорт статистики."""

    def test_log_level_classification(self) -> None:
        from torr_ai.ui.main_window import MainWindow

        self.assertEqual(MainWindow._log_level("ошибка загрузки"), "error")
        self.assertEqual(MainWindow._log_level("HTTP Error 500"), "error")
        self.assertEqual(MainWindow._log_level("warning: low disk"), "warn")
        self.assertEqual(MainWindow._log_level("предупреждение: квота"), "warn")
        self.assertEqual(MainWindow._log_level("релиз добавлен"), "info")

    def test_stats_csv_text(self) -> None:
        import csv
        import io
        import os
        from types import SimpleNamespace

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        _app = QApplication.instance() or QApplication([])
        from torr_ai.ui.statistics_view import StatisticsView

        service = SimpleNamespace(
            entries=[
                SimpleNamespace(
                    manifest=SimpleNamespace(name="Tiny, Model"),
                    downloaded=1024,
                    uploaded=512,
                    ratio=0.5,
                    dl_speed=100,
                    ul_speed=50,
                )
            ]
        )
        view = StatisticsView(service)
        rows = list(csv.reader(io.StringIO(view.export_csv_text())))
        self.assertEqual(len(rows[0]), 5)
        self.assertEqual(rows[1][0], "Tiny, Model")
        self.assertEqual(rows[1][1], "1024")
        self.assertEqual(rows[1][3], "0.50")


class ImportWizardPartialTests(unittest.TestCase):
    """ERR-06: чекбокс allow_partial мастера доходит до воркеров импорта."""

    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls._app = QApplication.instance() or QApplication([])

    def test_url_worker_honors_allow_partial_option(self) -> None:
        from types import SimpleNamespace

        from torr_ai.ui.dialogs import _ImportUrlWorker

        captured: dict = {}

        class Stub:
            def import_model_from_url(self, url, **kwargs):
                captured.update(kwargs)
                captured["url"] = url
                return SimpleNamespace(id="entry")

        worker = _ImportUrlWorker(
            Stub(), {"url": "http://127.0.0.1/model.gguf", "allow_partial": False}
        )
        worker.run()
        self.assertFalse(captured["allow_partial"])

        captured.clear()
        worker_default = _ImportUrlWorker(Stub(), {"url": "http://127.0.0.1/model.gguf"})
        worker_default.run()
        # Самостоятельный диалог без опции — прежнее поведение TEST-11.
        self.assertTrue(captured["allow_partial"])

    def test_local_worker_honors_allow_partial_option(self) -> None:
        from types import SimpleNamespace

        from torr_ai.ui.dialogs import _LocalImportWorker

        captured: dict = {}

        class Stub:
            def import_local_model_file(self, source, **kwargs):
                captured.update(kwargs)
                captured["source"] = source
                return SimpleNamespace(id="entry")

        worker = _LocalImportWorker(
            Stub(), {"source": "model.gguf", "allow_partial": False}
        )
        worker.run()
        self.assertFalse(captured["allow_partial"])

        captured.clear()
        worker_default = _LocalImportWorker(Stub(), {"source": "model.gguf"})
        worker_default.run()
        self.assertTrue(captured["allow_partial"])

    def test_url_dialog_options_carry_preset_allow_partial(self) -> None:
        from types import SimpleNamespace

        from torr_ai.ui.dialogs import ImportModelUrlDialog

        dialog = ImportModelUrlDialog(
            SimpleNamespace(), preset={"allow_partial": False, "source": "http://127.0.0.1/m.gguf"}
        )
        try:
            options = dialog._options()
            self.assertIsNotNone(options)
            self.assertFalse(options["allow_partial"])
        finally:
            dialog.close()


class UiWorkerLifetimeTests(unittest.TestCase):
    """ERR-14: закрытие диалога с фоновым QThread не роняет процесс."""

    def test_closing_dialogs_while_workers_run_does_not_abort(self) -> None:
        import subprocess
        import sys

        root = Path(__file__).resolve().parents[1]
        script = r'''
import os, sys, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, __ROOT__)
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QWidget
from torr_ai.ui import dialogs as dialogs_module
from torr_ai.ui.dialogs import ImportModelUrlDialog, PublicCatalogDialog

class SlowCatalog:
    def __init__(self):
        self.cancelled = False
    def search_public_catalog(self, timeout=2.0, cancel=None):
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if cancel is not None and cancel():
                self.cancelled = True
                return []
            time.sleep(0.02)
        return []

class SlowImport:
    def __init__(self):
        self.cancelled = False
    def import_model_from_url(self, url, **kwargs):
        cancel_cb = kwargs.get("cancel_cb")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if cancel_cb is not None and cancel_cb():
                self.cancelled = True
                raise RuntimeError("cancelled")
            time.sleep(0.02)
        raise RuntimeError("still running")

def pump_until(predicate, timeout=1.5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not predicate():
        app.processEvents()
        time.sleep(0.01)
    return predicate()

app = QApplication([])
parent = QWidget()
catalog_service = SlowCatalog()
catalog = PublicCatalogDialog(catalog_service, parent)
catalog.start_search()
QTimer.singleShot(100, catalog.accept)
assert catalog.exec() == 1
assert pump_until(lambda: catalog_service.cancelled), "catalog search was not cancelled"
assert pump_until(
    lambda: dialogs_module._THREAD_KEEPER is None
    or not dialogs_module._THREAD_KEEPER._workers
), "catalog worker still alive"

import_service = SlowImport()
url_dialog = ImportModelUrlDialog(import_service, parent)
url_dialog.url.setText("http://127.0.0.1/model.gguf")
url_dialog.start()
QTimer.singleShot(100, url_dialog.accept)
assert url_dialog.exec() == 1
assert pump_until(lambda: import_service.cancelled), "url import was not cancelled"
assert pump_until(
    lambda: dialogs_module._THREAD_KEEPER is None
    or not dialogs_module._THREAD_KEEPER._workers
), "url worker still alive"
print("workers-ok")
'''.replace("__ROOT__", repr(str(root)))
        completed = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            cwd=str(root),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
        self.assertIn("workers-ok", completed.stdout)


class SettingsStoreLoadTests(unittest.TestCase):
    """ERR-07: загрузка настроек терпима к устаревшим/лишним ключам."""

    def test_load_ignores_unknown_keys(self) -> None:
        from torr_ai.app.settings_store import SettingsStore

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(
                json.dumps(
                    {
                        "quota_gb": 7,
                        "mesh_secret": "abc",
                        "refresh_hz": 9,
                        "removed_field_xyz": 1,
                    }
                ),
                encoding="utf-8",
            )
            loaded = SettingsStore(path).load()
            self.assertEqual(loaded.quota_gb, 7)
            self.assertEqual(loaded.mesh_secret, "abc")

    def test_dead_settings_fields_removed(self) -> None:
        import dataclasses

        names = {f.name for f in dataclasses.fields(Settings)}
        for dead in ("refresh_hz", "trusted_peers", "banned_peers"):
            self.assertNotIn(dead, names)


class DeadChatParamsTests(unittest.TestCase):
    """ERR-09: мёртвое поле context_policy удалено, старые сессии грузятся."""

    def test_old_session_params_with_removed_field_loads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.sqlite3")
            try:
                session = store.create_session("t", "rel", ChatParams(temperature=0.42))
                raw = json.loads(
                    store.conn.execute(
                        "SELECT params FROM sessions WHERE id=?", (session.id,)
                    ).fetchone()[0]
                )
                raw["context_policy"] = "скользящее окно"
                raw["unknown_removed_field"] = 123
                store.conn.execute(
                    "UPDATE sessions SET params=? WHERE id=?",
                    (json.dumps(raw), session.id),
                )
                store.conn.commit()
                loaded = store.list_sessions()
                self.assertEqual(len(loaded), 1)
                self.assertAlmostEqual(loaded[0].params.temperature, 0.42)
            finally:
                store.close()

    def test_context_policy_field_removed(self) -> None:
        import dataclasses

        names = {f.name for f in dataclasses.fields(ChatParams)}
        self.assertNotIn("context_policy", names)


class VerdictBoolTests(unittest.TestCase):
    """ERR-12: VerificationVerdict.ok всегда bool, даже на легаси-конструкциях."""

    def test_ok_is_strict_bool_on_legacy_construction(self) -> None:
        legacy = VerificationVerdict(False, ["причина"], [])
        self.assertIs(legacy.ok, False)
        good = VerificationVerdict("Verified", "s", True, True)
        self.assertIs(good.ok, True)

    def test_deferred_verdict_from_add_torrent_ok_is_bool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                entry = service.add_torrent(
                    small_manifest(service.signer), defer_verify=True
                )
                self.assertIs(entry.verification.ok, False)
            finally:
                service.store.close()


class StartupLifecycleTests(unittest.TestCase):
    """ERR-13/CHAT-01: старт не создаёт релизов и чатов; сироты кэша видны в логе."""

    def test_startup_with_tiny_quota_has_no_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp, quota_gb=0.0000001)
            try:
                service.start()
                self.assertEqual(service.entries, [])
                self.assertEqual(service.gateway.sessions(), [])
            finally:
                service.shutdown()
                service.store.close()

    def test_orphan_cache_cleanup_keeps_live_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                entry = service.add_torrent(
                    small_manifest(service.signer), defer_verify=True
                )
                live = service.storage.release_dir(entry.manifest.release_id).parent
                stray = service.storage.model_cache / "models--stray" / "snapshots"
                stray.mkdir(parents=True)
                (stray / "x.gguf").write_bytes(b"x" * 4096)
                names = {path.name: size for path, size in service.orphan_cache_dirs()}
                self.assertNotIn(live.name, names)
                self.assertEqual(names.get("models--stray"), 4096)
                removed, freed = service.cleanup_orphan_cache()
                self.assertEqual((removed, freed), (1, 4096))
                self.assertFalse(
                    (service.storage.model_cache / "models--stray").exists()
                )
                self.assertTrue(live.exists())
                self.assertEqual(service.orphan_cache_dirs(), [])
            finally:
                service.store.close()

    def test_startup_warns_about_orphan_cache_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stray = Path(tmp) / "models" / "models--stray" / "snapshots"
            stray.mkdir(parents=True)
            (stray / "x.gguf").write_bytes(b"x" * 1024)
            service = UrlImportTests._service(tmp)
            try:
                service.start()
                rows = service.store.conn.execute(
                    "SELECT payload FROM events WHERE topic = 'log'"
                ).fetchall()
                texts = [str(r[0]) for r in rows]
                self.assertTrue(any("без записей" in t for t in texts), texts[-5:])
            finally:
                service.shutdown()
                service.store.close()


class TrustExportImportTests(unittest.TestCase):
    """TRUST-02: подписанный экспорт/импорт кредитов и репутации."""

    def test_export_import_roundtrip_and_monotonic_balance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = ApplicationService(data_dir=tmp + "/src")
            target = ApplicationService(data_dir=tmp + "/dst")
            try:
                source.ledger.record_success("peer-a:6881")
                source.ledger.record_success("peer-b:6881")
                record = source.ledger.get("peer-a:6881")
                record.credits_earned = 50.0
                source.ledger._save(record, "peer-a:6881", "")
                path = Path(tmp) / "trust.json"
                source.export_trust(path)
                result = target.import_trust(path)
                self.assertGreaterEqual(result["applied"], 1)
                imported = target.ledger.get("peer-a:6881")
                self.assertEqual(imported.credits_earned, 50.0)
                # Повторный импорт не понижает и не дублирует.
                again = target.import_trust(path)
                self.assertEqual(again["applied"], 0)
                self.assertEqual(target.ledger.get("peer-a:6881").credits_earned, 50.0)
            finally:
                source.shutdown()
                target.shutdown()

    def test_tampered_export_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = ApplicationService(data_dir=tmp + "/src2")
            try:
                path = Path(tmp) / "trust-tampered.json"
                source.export_trust(path)
                data = json.loads(path.read_text(encoding="utf-8"))
                data["balance_earned"] = 999999.0
                path.write_text(json.dumps(data), encoding="utf-8")
                target = ApplicationService(data_dir=tmp + "/dst2")
                try:
                    with self.assertRaises(ValueError):
                        target.import_trust(path)
                finally:
                    target.shutdown()
            finally:
                source.shutdown()


class TakedownTests(unittest.TestCase):
    """TRUST-03: takedown-список и журнал лицензионных решений."""

    def test_blocked_release_cannot_publish_or_seed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                manifest = small_manifest(service.signer)
                entry = service.add_torrent(manifest)
                entry.progress = 1.0
                for i in range(len(entry.pieces)):
                    entry.pieces[i] = PieceStatus.VERIFIED
                entry.verification = service.verify(manifest)
                service.block_release(entry.id)
                with self.assertRaises(RuntimeError) as ctx:
                    service.publish_release(entry.id, consent=True)
                self.assertIn("takedown", str(ctx.exception))
                with self.assertRaises(RuntimeError):
                    service.seed_from_cache(entry.id)
                decisions = service.license_decisions(manifest)
                takedown = next(d for d in decisions if d["check"] == "takedown")
                self.assertFalse(takedown["allowed"])
                service.block_release(entry.id, blocked=False)
                decisions = service.license_decisions(manifest)
                takedown = next(d for d in decisions if d["check"] == "takedown")
                self.assertTrue(takedown["allowed"])
            finally:
                service.store.close()

    def test_blocked_by_infohash(self) -> None:
        from torr_ai.core.rules import is_blocked_release

        with tempfile.TemporaryDirectory() as tmp:
            service = UrlImportTests._service(tmp)
            try:
                manifest = small_manifest(service.signer)
                manifest.infohash = "ab" * 20
                service.settings.blocked_releases = ["AB" * 20]
                self.assertTrue(is_blocked_release(manifest, service.settings))
                service.settings.blocked_releases = []
                self.assertFalse(is_blocked_release(manifest, service.settings))
            finally:
                service.store.close()


class OpenApiSchemaTests(unittest.TestCase):
    """OPS-06: OpenAPI-схема локального API."""

    def test_schema_shape_and_paths(self) -> None:
        from torr_ai.inference.api import openapi_schema

        schema = openapi_schema()
        self.assertEqual(schema["openapi"], "3.0.3")
        paths = schema["paths"]
        for path in (
            "/v1/models",
            "/v1/status",
            "/v1/orchestrator/state",
            "/v1/chat/completions",
            "/v1/images/generations",
            "/v1/audio/speech",
            "/openapi.json",
        ):
            self.assertIn(path, paths)

    def test_openapi_endpoint_serves_schema(self) -> None:
        from torr_ai.inference.api import ApiServer

        with tempfile.TemporaryDirectory() as tmp:
            service = ApplicationService(data_dir=tmp)
            try:
                settings = Settings(api_enabled=True, api_host="127.0.0.1", api_port=0)
                server = ApiServer(settings, service.gateway, lambda: service.entries)
                server.start()
                self.assertIsNotNone(server.server)
                port = server.server.server_address[1]  # type: ignore[union-attr]
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/openapi.json", timeout=5
                ) as response:
                    data = json.loads(response.read())
                self.assertEqual(data["info"]["title"], "TorrAi local API")
                self.assertIn("/v1/chat/completions", data["paths"])
            finally:
                server.stop()
                service.shutdown()


class GpuOffloadAndAttachmentLimitTests(unittest.TestCase):
    """INFER-08/09: GPU-offload аргументы llama-server и лимит вложений."""

    def test_llama_server_args_include_gpu_offload(self) -> None:
        from torr_ai.core.autoconfig import llama_server_args

        settings = Settings(gpu_layers=12, gpu_device=1, vram_budget_gb=8.0, tensor_split="0.6,0.4")
        args = llama_server_args(settings, base="-c 4096").split()
        self.assertIn("-ngl", args)
        self.assertEqual(args[args.index("-ngl") + 1], "12")
        self.assertIn("--main-gpu", args)
        self.assertIn("--tensor-split", args)
        self.assertIn("0.6,0.4", args)

    def test_attachment_size_limit_enforced(self) -> None:
        from torr_ai.core.multimodal import load_attachment

        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.png"
            big.write_bytes(b"x" * 2048)
            with self.assertRaises(ValueError):
                load_attachment(big, max_bytes=1024)
            self.assertEqual(load_attachment(big, max_bytes=4096).size, 2048)


class DirectoryJournalTests(unittest.TestCase):
    """TRUST-04: append-only журнал каталога (union свежее индекса)."""

    def test_journal_salt_distinct_per_seq(self) -> None:
        from torr_ai.swarm.dht import directory_journal_salt

        self.assertNotEqual(
            directory_journal_salt("rel", "node-a", 1),
            directory_journal_salt("rel", "node-a", 2),
        )
        self.assertNotEqual(
            directory_journal_salt("rel", "node-a", 1),
            directory_journal_salt("rel", "node-b", 1),
        )

    def test_journal_entry_roundtrip_via_memory_session(self) -> None:
        from torr_ai.core.models import Settings as _S
        from torr_ai.swarm.dht import (
            FakeDhtSession,
            build_directory,
            derive_node_dht_keys,
            directory_journal_salt,
            verify_directory,
        )
        from torr_ai.trust.signing import Signer

        with tempfile.TemporaryDirectory() as tmp:
            settings = _S(mesh_secret="journal-secret")
            signer = Signer(Path(tmp) / "k.key")
            manifest = small_manifest(signer)
            session = FakeDhtSession()
            keys = derive_node_dht_keys(settings.mesh_secret, "node-journal")
            salt = directory_journal_salt(manifest.release_id, "node-journal", 7)
            data = build_directory(
                settings.mesh_secret,
                manifest.release_id,
                [
                    {
                        "node_id": "node-journal",
                        "layers": [0, 1],
                        "ts": int(time.time()),
                        "ver": 7,
                        "pubkey": "",
                    }
                ],
                version=7,
            )
            self.assertTrue(session.put(keys, salt, data, timeout=1.0))
            item = session.get(keys, salt, timeout=1.0)
            self.assertIsNotNone(item)
            parsed = verify_directory(settings.mesh_secret, keys, salt, item)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed[0]["node_id"], "node-journal")
            self.assertEqual(parsed[0]["layers"], [0, 1])


class PublicCatalogTests(unittest.TestCase):
    """PUB-01: публичный каталог опубликованных релизов в DHT."""

    def test_catalog_roundtrip_chunking_and_tamper_rejected(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.swarm.dht import (
            DhtLayerDiscovery,
            FakeDhtSession,
            SignedDhtItem,
            canonical_json,
            catalog_slot_for,
            catalog_slot_salt,
            verify_catalog_slot,
        )
        from torr_ai.swarm.discovery import LayerDiscovery

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "publisher.key")
            manifest = small_manifest(signer)
            # Несжимаемые данные вынуждают несколько чанков манифеста.
            manifest.description = "".join(
                hashlib.sha256(str(i).encode("ascii")).hexdigest() for i in range(120)
            )
            manifest = sign_manifest(manifest, signer)
            settings = Settings(mesh_secret="catalog-secret", layer_node_dht=True)
            bus = EventBus()
            session = FakeDhtSession()
            publisher = DhtLayerDiscovery(
                settings,
                LayerDiscovery(settings, node_id="publisher"),
                bus,
                session=session,
            )
            reader = DhtLayerDiscovery(
                settings,
                LayerDiscovery(settings, node_id="reader"),
                bus,
                session=session,
            )
            self.assertTrue(
                publisher.publish_catalog(manifest.to_dict(), immediate=True, timeout=0.5)
            )
            for item in session._items.values():
                self.assertLessEqual(len(item.value), 1000)
            found = reader.search_catalog(timeout=0.5)
            self.assertEqual(len(found), 1)
            entry = found[0]
            self.assertEqual(entry["release_id"], manifest.release_id)
            self.assertEqual(entry["name"], manifest.name)
            self.assertEqual(entry["signer"], signer.public_hex)
            self.assertGreater(entry["chunks"], 1)

            fetched = reader.fetch_catalog_manifest(manifest.release_id, timeout=0.5)
            self.assertIsNotNone(fetched)
            restored = Manifest.from_dict(fetched)
            self.assertEqual(restored.description, manifest.description)
            self.assertEqual(restored.signature, manifest.signature)
            self.assertTrue(signer.verify(restored, restored.signature))

            # Другой секрет сети не видит каталог.
            other = DhtLayerDiscovery(
                Settings(mesh_secret="other-secret", layer_node_dht=True),
                LayerDiscovery(
                    Settings(mesh_secret="other-secret", layer_node_dht=True),
                    node_id="other",
                ),
                bus,
                session=session,
            )
            self.assertEqual(other.search_catalog(timeout=0.5), [])

            # Подмена значения в слоте ломает HMAC и отклоняется.
            slot = catalog_slot_for(manifest.release_id)
            salt = catalog_slot_salt(slot)
            original = session.get(reader.keys, salt, timeout=0.5)
            self.assertIsNotNone(original)
            payload = json.loads(original.value)
            payload["releases"][0]["n"] = "forged"
            forged = SignedDhtItem(
                canonical_json(payload), original.seq, original.signature
            )
            self.assertIsNone(
                verify_catalog_slot("catalog-secret", reader.keys, slot, forged)
            )

    def test_catalog_does_not_advertise_release_when_chunk_fails(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.swarm.dht import (
            DhtLayerDiscovery,
            FakeDhtSession,
            catalog_manifest_salt,
            catalog_slot_for,
            catalog_slot_salt,
        )
        from torr_ai.swarm.discovery import LayerDiscovery

        with tempfile.TemporaryDirectory() as tmp:
            signer = Signer(Path(tmp) / "publisher.key")
            manifest = small_manifest(signer)
            settings = Settings(mesh_secret="catalog-fail-secret", layer_node_dht=True)
            failed_salt = catalog_manifest_salt(manifest.release_id, 0)

            class FlakySession(FakeDhtSession):
                def put(self, keys, salt, value, timeout=5.0):
                    if salt == failed_salt:
                        return False
                    return super().put(keys, salt, value, timeout)

            session = FlakySession()
            publisher = DhtLayerDiscovery(
                settings,
                LayerDiscovery(settings, node_id="publisher"),
                EventBus(),
                session=session,
            )
            self.assertFalse(
                publisher.publish_catalog(
                    manifest.to_dict(), immediate=True, timeout=0.5
                )
            )
            slot = catalog_slot_for(manifest.release_id)
            self.assertIsNone(session.get(publisher.keys, catalog_slot_salt(slot)))
            self.assertEqual(publisher.search_catalog(timeout=0.5), [])

    def test_search_catalog_cancels_between_slots(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.swarm.dht import DhtLayerDiscovery, FakeDhtSession
        from torr_ai.swarm.discovery import LayerDiscovery

        class CountingSession(FakeDhtSession):
            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            def get(self, keys, salt, timeout=12.0):
                self.calls += 1
                return super().get(keys, salt, timeout)

        settings = Settings(mesh_secret="catalog-cancel", layer_node_dht=True)
        session = CountingSession()
        reader = DhtLayerDiscovery(
            settings,
            LayerDiscovery(settings, node_id="reader"),
            EventBus(),
            session=session,
        )
        def cancel() -> bool:
            return session.calls >= 1

        self.assertEqual(reader.search_catalog(timeout=0.5, cancel=cancel), [])
        self.assertEqual(session.calls, 1)

    def test_service_publish_registers_catalog_and_imports(self) -> None:
        from torr_ai.swarm.dht import FakeDhtSession

        with tempfile.TemporaryDirectory() as tmp:
            dir_a = str(Path(tmp) / "a")
            dir_b = str(Path(tmp) / "b")
            Path(dir_a).mkdir()
            Path(dir_b).mkdir()
            session = FakeDhtSession()
            service_a = BundlePackTests._service(dir_a)
            service_b = BundlePackTests._service(dir_b)
            try:
                service_a.settings.layer_node_dht = True
                service_a.dht.set_session(session)
                service_a.dht.refresh_keys()
                service_b.settings.layer_node_dht = True
                service_b.dht.set_session(session)
                service_b.dht.refresh_keys()

                gguf = Path(dir_a) / "tiny.gguf"
                helper = RealForwardTests("test_real_forward_local_layers_stream_tokens")
                helper._write_real_gguf(gguf)
                entry_a = service_a.import_model(
                    str(gguf), name="Catalog Model", piece_mb=1, layers=3
                )
                manifest_a = service_a.publish_release(entry_a.id, consent=True)
                self.assertTrue(service_a.dht.flush_catalog(timeout=0.5))

                found = service_b.search_public_catalog(timeout=0.5)
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0]["release_id"], manifest_a.release_id)
                self.assertEqual(found[0]["name"], "Catalog Model")
                self.assertFalse(found[0]["local"])

                entry_b = service_b.import_catalog_release(
                    manifest_a.release_id, trust_signer=True, timeout=0.5
                )
                self.assertEqual(entry_b.id, manifest_a.release_id)
                self.assertIn(
                    service_a.signer.public_hex,
                    [key.lower() for key in service_b.settings.pinned_public_keys],
                )
                self.assertTrue(
                    service_b.signer.verify(entry_b.manifest, entry_b.manifest.signature)
                )
                self.assertEqual(
                    service_b.entry(manifest_a.release_id).manifest.name, "Catalog Model"
                )
                # Повторный импорт того же релиза запрещён.
                with self.assertRaises(RuntimeError):
                    service_b.import_catalog_release(
                        manifest_a.release_id, trust_signer=True, timeout=0.5
                    )
            finally:
                service_a.store.close()
                service_b.store.close()


class RealDhtCatalogTests(unittest.TestCase):
    """PUB-02: каталог PUB-01 на настоящем транспорте libtorrent DHT."""

    DHT_LOOPBACK_SETTINGS = {
        "dht_restrict_routing_ips": False,
        "dht_restrict_search_ips": False,
        "allow_multiple_connections_per_ip": True,
        "dht_ignore_dark_internet": False,
        "dht_enforce_node_id": False,
        "dht_prefer_verified_node_ids": False,
    }

    @staticmethod
    def _free_udp_port() -> int:
        import socket

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])
        finally:
            sock.close()

    def _start_loopback_dht(self, count: int):
        import warnings

        from torr_ai.swarm.dht import LibtorrentDhtSession

        ports = [self._free_udp_port() for _ in range(count)]
        sessions: list[LibtorrentDhtSession] = []
        try:
            for port in ports:
                settings = Settings(
                    mesh_secret="real-catalog-secret",
                    layer_node_dht=True,
                    layer_node_dht_port=port,
                    dht_bootstrap_nodes="127.0.0.1:1",
                )
                sessions.append(
                    LibtorrentDhtSession(
                        settings,
                        listen_host="127.0.0.1",
                        extra_settings=self.DHT_LOOPBACK_SETTINGS,
                    )
                )
            time.sleep(0.5)
            for index, session in enumerate(sessions):
                for other_index, port in enumerate(ports):
                    if index != other_index:
                        session.add_node("127.0.0.1", port)
            deadline = time.time() + 10.0
            counts: list[int] = []
            while time.time() < deadline:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", DeprecationWarning)
                    counts = [
                        len(session._session.dht_state().get(b"nodes", []))
                        for session in sessions
                    ]
                if all(value >= count - 1 for value in counts):
                    break
                time.sleep(0.1)
            self.assertTrue(
                all(value >= count - 1 for value in counts),
                f"DHT routing table incomplete: {counts}",
            )
        except Exception:
            for session in sessions:
                session.stop()
            raise
        return sessions

    def test_libtorrent_put_without_peers_reports_failure(self) -> None:
        from torr_ai.swarm.dht import LibtorrentDhtSession, derive_dht_keys

        session = LibtorrentDhtSession(
            Settings(
                mesh_secret="real-catalog-secret",
                layer_node_dht=True,
                layer_node_dht_port=self._free_udp_port(),
                dht_bootstrap_nodes="127.0.0.1:1",
            ),
            listen_host="127.0.0.1",
            extra_settings=self.DHT_LOOPBACK_SETTINGS,
        )
        try:
            self.assertFalse(
                session.put(
                    derive_dht_keys("real-catalog-secret"),
                    b"isolated-salt",
                    b"value",
                    timeout=3.0,
                )
            )
        finally:
            session.stop()

    def test_session_serializes_concurrent_put_and_get(self) -> None:
        from types import SimpleNamespace

        from torr_ai.swarm.dht import LibtorrentDhtSession, derive_dht_keys

        class PutAlert:
            def __init__(self) -> None:
                self.num_success = 1

        class ItemAlert:
            def __init__(self) -> None:
                self.item = b"value"
                self.seq = 1
                self.signature = b"s" * 64

        class Core:
            def __init__(self) -> None:
                self._guard = threading.Lock()
                self.active = 0
                self.max_active = 0
                self.alerts: list = []

            def _enter(self) -> None:
                with self._guard:
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)

            def _leave(self) -> None:
                with self._guard:
                    self.active -= 1

            def _queue(self, alert) -> None:
                with self._guard:
                    self.alerts.append(alert)

            def dht_put_mutable_item(self, secret, public, value, salt) -> None:
                self._enter()
                try:
                    time.sleep(0.15)
                    self._queue(PutAlert())
                finally:
                    self._leave()

            def dht_get_mutable_item(self, public, salt) -> None:
                self._enter()
                try:
                    time.sleep(0.15)
                    self._queue(ItemAlert())
                finally:
                    self._leave()

            def pop_alerts(self):
                with self._guard:
                    items = list(self.alerts)
                    self.alerts.clear()
                    return items

            def stop_dht(self) -> None:
                pass

        core = Core()
        session = object.__new__(LibtorrentDhtSession)
        session._lt = SimpleNamespace(
            dht_put_alert=PutAlert,
            dht_mutable_item_alert=ItemAlert,
        )
        session._session = core
        session._log = lambda *args: None
        session._closed = False
        session._lock = threading.RLock()
        keys = derive_dht_keys("real-catalog-secret")
        results: dict = {}
        barrier = threading.Barrier(3)

        def do_put() -> None:
            barrier.wait()
            results["put"] = session.put(keys, b"salt-put", b"data", timeout=1.0)

        def do_get() -> None:
            barrier.wait()
            results["get"] = session.get(keys, b"salt-get", timeout=1.0)

        put_thread = threading.Thread(target=do_put)
        get_thread = threading.Thread(target=do_get)
        put_thread.start()
        get_thread.start()
        barrier.wait()
        put_thread.join(3.0)
        get_thread.join(3.0)
        self.assertFalse(put_thread.is_alive())
        self.assertFalse(get_thread.is_alive())
        self.assertTrue(results.get("put"))
        self.assertIsNotNone(results.get("get"))
        self.assertEqual(core.max_active, 1)

    def test_public_catalog_roundtrip_over_real_libtorrent_dht(self) -> None:
        from torr_ai.core.events import EventBus
        from torr_ai.storage.cache import build_synthetic_layer_map
        from torr_ai.swarm.dht import DhtLayerDiscovery
        from torr_ai.swarm.discovery import LayerDiscovery

        sessions = self._start_loopback_dht(3)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                signer = Signer(Path(tmp) / "publisher.key")
                manifest = Manifest(
                    release_id="test/real-libtorrent-catalog",
                    name="Real DHT Catalog",
                    total_size=8 * 1024 * 1024,
                    piece_size=1024 * 1024,
                    files=[FileInfo("model.gguf", 8 * 1024 * 1024)],
                    layers=build_synthetic_layer_map(
                        8 * 1024 * 1024, 1024 * 1024, 4
                    ),
                )
                manifest.description = "".join(
                    hashlib.sha256(str(index).encode("ascii")).hexdigest()
                    for index in range(40)
                )
                manifest = sign_manifest(manifest, signer)
                settings = Settings(
                    mesh_secret="real-catalog-secret",
                    layer_node_dht=True,
                    layer_node_host="198.51.100.10",
                )
                bus = EventBus()
                publisher = DhtLayerDiscovery(
                    settings,
                    LayerDiscovery(settings, node_id="publisher"),
                    bus,
                    session=sessions[0],
                )
                reader = DhtLayerDiscovery(
                    settings,
                    LayerDiscovery(settings, node_id="reader"),
                    bus,
                    session=sessions[1],
                )
                published = publisher.publish_catalog(
                    manifest.to_dict(), immediate=True, timeout=20.0
                )
                if not published:
                    import warnings
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", DeprecationWarning)
                        states = [s._session.dht_state() for s in sessions]
                        running = [s._session.is_dht_running() for s in sessions]
                    print(
                        "OPS-15 state: running=%s keys=%s nodes=%s nodes6=%s"
                        % (
                            running,
                            [list(st.keys()) for st in states],
                            [len(st.get(b"nodes", [])) for st in states],
                            [len(st.get(b"nodes6", [])) for st in states],
                        )
                    )
                    import libtorrent as lt

                    for session in sessions:
                        with warnings.catch_warnings():
                            warnings.simplefilter("ignore", DeprecationWarning)
                            session._session.set_alert_mask(lt.alert_category.all)
                        session._session.pop_alerts()
                    sessions[0]._session.dht_put_mutable_item(
                        publisher.keys.secret_key,
                        publisher.keys.public_key,
                        b"probe",
                        b"ops15-diag",
                    )
                    deadline = time.monotonic() + 25.0
                    log_messages: list[str] = []
                    put_messages: list[tuple] = []
                    other_messages: list[tuple[str, str]] = []
                    while time.monotonic() < deadline:
                        for session in sessions:
                            for alert in session._session.pop_alerts():
                                name = type(alert).__name__
                                if isinstance(alert, lt.dht_log_alert):
                                    log_messages.append(alert.message()[:200])
                                elif isinstance(alert, lt.dht_put_alert):
                                    put_messages.append(
                                        (
                                            int(getattr(alert, "num_success", 0) or 0),
                                            alert.message()[:120],
                                        )
                                    )
                                elif len(other_messages) < 60:
                                    other_messages.append((name, alert.message()[:200]))
                        if any(succ > 0 for succ, _ in put_messages):
                            break
                        time.sleep(0.05)
                    print("OPS-15 dht_log: %s" % (log_messages[:40],))
                    print("OPS-15 put alerts: %s" % (put_messages[:5],))
                    print("OPS-15 other alerts: %s" % (other_messages,))
                self.assertTrue(published)
                found = reader.search_catalog(timeout=3.0)
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0]["release_id"], manifest.release_id)
                self.assertEqual(found[0]["name"], manifest.name)
                self.assertGreater(found[0]["chunks"], 1)

                fetched = reader.fetch_catalog_manifest(
                    manifest.release_id, timeout=5.0
                )
                self.assertIsNotNone(fetched)
                restored = Manifest.from_dict(fetched)
                self.assertEqual(restored.description, manifest.description)
                self.assertEqual(restored.signature, manifest.signature)
                self.assertTrue(signer.verify(restored, restored.signature))
        finally:
            for session in sessions:
                session.stop()


if __name__ == "__main__":
    unittest.main()

