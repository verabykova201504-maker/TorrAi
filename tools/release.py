"""OPS-04: версионирование и релизные заметки одной командой.

Источники версии: ``torr_ai/__init__.py`` (``__version__``) и
``tools/installer.iss`` (``MyAppVersion``) — скрипт держит их синхронными.

Использование:
    python tools/release.py patch          # bump + нарезка CHANGELOG
    python tools/release.py minor | major
    python tools/release.py cut            # нарезать текущую версию как есть
    python tools/release.py patch --dry-run

Скрипт сам правит файлы (или только печатает план при --dry-run) и печатает
следующие git-команды; коммит/пуш/тег выполняет sync_github.ps1 и вручную.
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INIT_PATH = ROOT / "torr_ai" / "__init__.py"
INSTALLER_PATH = ROOT / "tools" / "installer.iss"
CHANGELOG_PATH = ROOT / "CHANGELOG.md"

_VERSION_RE = re.compile(r"__version__\s*=\s*\"([^\"]+)\"")
_INSTALLER_RE = re.compile(r"#define MyAppVersion \"([^\"]+)\"")
_UNRELEASED = "## [Unreleased]"


def parse_version(value: str) -> tuple[int, int, int]:
    parts = str(value).strip().split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError(f"некорректная версия: {value!r} (нужен формат X.Y.Z)")
    return int(parts[0]), int(parts[1]), int(parts[2])


def format_version(version: tuple[int, int, int]) -> str:
    return f"{version[0]}.{version[1]}.{version[2]}"


def bump_version(value: str, part: str) -> str:
    major, minor, patch = parse_version(value)
    if part == "major":
        return format_version((major + 1, 0, 0))
    if part == "minor":
        return format_version((major, minor + 1, 0))
    if part == "patch":
        return format_version((major, minor, patch + 1))
    raise ValueError(f"неизвестная часть версии: {part!r} (patch|minor|major)")


def extract_version(text: str) -> str:
    match = _VERSION_RE.search(text) or _INSTALLER_RE.search(text)
    if match is None:
        raise ValueError("версия не найдена в тексте")
    return match.group(1)


def replace_version(text: str, new_version: str) -> str:
    parse_version(new_version)
    if _VERSION_RE.search(text):
        return _VERSION_RE.sub(f'__version__ = "{new_version}"', text, count=1)
    if _INSTALLER_RE.search(text):
        return _INSTALLER_RE.sub(f'#define MyAppVersion "{new_version}"', text, count=1)
    raise ValueError("версия не найдена в тексте")


def cut_changelog(text: str, version: str, release_date: str) -> str:
    """[Unreleased] -> пустой [Unreleased] + [version] - date поверх старого."""
    parse_version(version)
    if _UNRELEASED not in text:
        raise ValueError("в CHANGELOG нет секции [Unreleased]")
    heading = f"## [{version}] - {release_date}"
    return text.replace(
        _UNRELEASED, f"{_UNRELEASED}\n\n{heading}", 1
    )


def plan_release(action: str, release_date: str) -> dict[str, str]:
    """Чистый расчёт релиза по текущим файлам репозитория (без записи)."""
    init_text = INIT_PATH.read_text(encoding="utf-8")
    installer_text = INSTALLER_PATH.read_text(encoding="utf-8")
    changelog_text = CHANGELOG_PATH.read_text(encoding="utf-8")
    current = extract_version(init_text)
    installer_current = extract_version(installer_text)
    target = current if action == "cut" else bump_version(current, action)
    return {
        "current": current,
        "installer_current": installer_current,
        "target": target,
        "date": release_date,
        "drift": "да" if installer_current != current else "нет",
        "new_init": replace_version(init_text, target),
        "new_installer": replace_version(installer_text, target),
        "new_changelog": cut_changelog(changelog_text, target, release_date),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="TorrAi release cutter (OPS-04)")
    parser.add_argument("action", choices=["patch", "minor", "major", "cut"])
    parser.add_argument("--date", default=date.today().isoformat())
    parser.add_argument("--dry-run", action="store_true", help="только показать план, файлы не трогать")
    args = parser.parse_args()

    plan = plan_release(args.action, args.date)
    print(f"current: {plan['current']} (installer: {plan['installer_current']}, drift: {plan['drift']})")
    print(f"target:  {plan['target']} on {plan['date']} (action: {args.action})")
    if args.dry_run:
        print("dry-run: files unchanged")
        return 0

    INIT_PATH.write_text(plan["new_init"], encoding="utf-8")
    INSTALLER_PATH.write_text(plan["new_installer"], encoding="utf-8")
    CHANGELOG_PATH.write_text(plan["new_changelog"], encoding="utf-8")
    version = plan["target"]
    print("files updated: torr_ai/__init__.py, tools/installer.iss, CHANGELOG.md")
    print("next steps:")
    print(f'  powershell -File tools/sync_github.ps1 -Message "chore: release v{version}"')
    print(f"  git tag v{version} && git push origin v{version}   # если тега ещё нет")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
