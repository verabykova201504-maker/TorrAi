"""Signed static catalog plus a demo release, compatible with the ossllms idea."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..core.models import FileInfo, Manifest
from ..core.paths import model_relative_path
from ..inference.node import layer_sha256
from ..storage.cache import build_synthetic_layer_map
from ..trust.signing import Signer, sign_manifest


class Catalog:
    def __init__(self, path: str | Path, signer: Signer) -> None:
        self.path = Path(path)
        self.signer = signer

    def sample_manifest(self, release_id: str = "hf/meta-llama/Llama-3.2-3B-Instruct-Q4_K_M") -> Manifest:
        size = int(2.1 * 1024**3)
        piece_size = 16 * 1024 * 1024
        file_name = "Llama-3.2-3B-Instruct-Q4_K_M.gguf"
        layers = build_synthetic_layer_map(size, piece_size, 24)
        for layer in layers:
            layer.sha256 = layer_sha256(release_id, layer)
        manifest = Manifest(
            release_id=release_id,
            name="Llama 3.2 3B Instruct (демо-релиз)",
            family="llama",
            version="0.0.1+demo",
            license="LLAMA-3.2",
            quantization="Q4_K_M",
            total_size=size,
            piece_size=piece_size,
            files=[FileInfo(model_relative_path(file_name), size, 5, 0, size // piece_size - 1)],
            layers=layers,
            infohash=hashlib.sha256(release_id.encode()).hexdigest()[:40],
            magnet=f"magnet:?xt=urn:btih:{hashlib.sha256(release_id.encode()).hexdigest()[:40]}&dn=TorrAi-demo",
            webseeds=[],  # синтетические веса не раздаются наружу; web-seeds задаёт пользователь
            publisher="TorrAi demo catalog",
            description="Демо-манифест: слои синтетические, данные не являются настоящими весами.",
        )
        return sign_manifest(manifest, self.signer)

    def publish(self, manifest: Manifest, *, consent: bool) -> Manifest:
        """R3: public redistribution requires explicit consent."""
        if not consent:
            raise PermissionError("R3: требуется явное согласие на публикацию")
        return sign_manifest(manifest, self.signer)

    def save(self, manifests: list[Manifest]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps([m.to_dict() for m in manifests], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def load(self) -> list[Manifest]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return [Manifest.from_dict(item) for item in data]
        except (json.JSONDecodeError, TypeError, ValueError):
            return []
