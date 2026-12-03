from __future__ import annotations

import json
from pathlib import Path

from ..core.models import Settings


class SettingsStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> Settings:
        if self.path.exists():
            try:
                return Settings(**json.loads(self.path.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, TypeError):
                pass
        return Settings()

    def save(self, settings: Settings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(settings.__dict__, ensure_ascii=False, indent=2), encoding="utf-8")
