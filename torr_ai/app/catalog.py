"""Signed static catalog, compatible with the ossllms idea."""
from __future__ import annotations

import json
from pathlib import Path

from ..core.models import Manifest
from ..trust.signing import Signer, sign_manifest


class Catalog:
    def __init__(self, path: str | Path, signer: Signer) -> None:
        self.path = Path(path)
        self.signer = signer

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
