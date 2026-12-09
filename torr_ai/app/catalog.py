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

    @staticmethod
    def dedupe_key(manifest: Manifest) -> str:
        """MODEL-08: ключ дедупликации — infohash, иначе release_id."""
        infohash = str(getattr(manifest, "infohash", "") or "").strip().lower()
        return f"infohash:{infohash}" if infohash else f"release:{manifest.release_id}"

    @classmethod
    def dedupe_manifests(cls, manifests: list[Manifest]) -> list[Manifest]:
        """Убрать дубли по infohash: побеждает последняя версия, порядок — первый встречный."""
        by_key: dict[str, Manifest] = {}
        order: list[str] = []
        for manifest in manifests:
            key = cls.dedupe_key(manifest)
            if key not in by_key:
                order.append(key)
            by_key[key] = manifest
        return [by_key[key] for key in order]

    def upsert(self, manifest: Manifest) -> list[Manifest]:
        """Заменить запись с тем же infohash/release_id и сохранить каталог."""
        kept = [
            item
            for item in self.load()
            if item.release_id != manifest.release_id
            and self.dedupe_key(item) != self.dedupe_key(manifest)
        ]
        manifests = self.dedupe_manifests(kept + [manifest])
        self.save(manifests)
        return manifests

    def save(self, manifests: list[Manifest]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(
                [m.to_dict() for m in self.dedupe_manifests(list(manifests))],
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def load(self) -> list[Manifest]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return self.dedupe_manifests([Manifest.from_dict(item) for item in data])
        except (json.JSONDecodeError, TypeError, ValueError):
            return []

    @staticmethod
    def export_manifest(manifest: Manifest, path: str | Path) -> Path:
        """MODEL-08: выгрузить один подписанный манифест в JSON-файл."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return target

    @staticmethod
    def import_manifest_file(path: str | Path) -> Manifest:
        """MODEL-08: прочитать манифест из JSON (dict или список из одного элемента)."""
        from ..swarm.bep19 import parse_magnet_infohash

        target = Path(path)
        if not target.is_file():
            raise ValueError(f"файл манифеста не найден: {target}")
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"не удалось прочитать манифест {target}: {exc}") from exc
        if isinstance(data, list):
            if len(data) != 1:
                raise ValueError("файл манифеста должен содержать ровно один релиз")
            data = data[0]
        if not isinstance(data, dict):
            raise ValueError("манифест должен быть JSON-объектом")
        try:
            manifest = Manifest.from_dict(data)
        except (TypeError, ValueError, KeyError) as exc:
            raise ValueError(f"некорректный манифест в {target}: {exc}") from exc
        if not str(manifest.release_id or "").strip():
            raise ValueError("манифест без release_id")
        if not str(manifest.infohash or "").strip() and manifest.magnet:
            try:
                manifest.infohash = parse_magnet_infohash(manifest.magnet)
            except ValueError:
                pass
        if not str(manifest.infohash or "").strip():
            raise ValueError("манифест без infohash (и без magnet с infohash)")
        return manifest
