from __future__ import annotations

import json
from dataclasses import fields as dataclass_fields
from pathlib import Path

from ..core.models import Settings


class SettingsStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> Settings:
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                return Settings()
            if isinstance(data, dict):
                # ERR-07: ключи удалённых/переименованных полей в старом JSON
                # не должны ронять загрузку в молчаливый откат ко всем
                # дефолтам — фильтруем до известных полей Settings.
                allowed = {field.name for field in dataclass_fields(Settings)}
                filtered = {k: v for k, v in data.items() if k in allowed}
                # Удалённый демо-режим не должен возвращаться из старых
                # settings.json: silent migration на реальный forward.
                if filtered.get("inference_mode") not in (
                    "distributed",
                    "openai",
                    "llama-server",
                ):
                    filtered["inference_mode"] = "distributed"
                return Settings(**filtered)
        return Settings()

    def save(self, settings: Settings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(settings.__dict__, ensure_ascii=False, indent=2), encoding="utf-8")
