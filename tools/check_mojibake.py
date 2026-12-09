"""Проверка отсутствия mojibake в исходниках (OPS-02, FIX-06 регрессия).

Ловит два маркера битого текста в .py под torr_ai/ и tests/:
- литерал ``?????`` (пять и больше вопросительных знаков подряд);
- символ замены U+FFFD (результат decode с потерями).

Использование: ``python tools/check_mojibake.py``; код выхода 1 при находках.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MARKERS = ("?????", "\ufffd")


def main() -> int:
    bad: list[str] = []
    for folder in ("torr_ai", "tests"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                bad.append(f"{path.relative_to(ROOT)}: не читается как UTF-8 ({exc})")
                continue
            for marker in MARKERS:
                if marker in text:
                    bad.append(
                        f"{path.relative_to(ROOT)}: найден маркер {marker!r}"
                    )
                    break
    if bad:
        print("mojibake check FAILED:")
        for line in bad:
            print(f"  {line}")
        return 1
    print("mojibake check ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
