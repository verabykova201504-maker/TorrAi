"""Validate repository documentation links, fences and RU/EN pairs.

Exit code 0 means the documentation is ready to commit; 1 means issues were found.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".idea", ".vscode"}
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
REQUIRED = [
    "README.md",
    "docs/README.md",
    "docs/README.ru.md",
    "docs/README.en.md",
    "docs/ARCHITECTURE.ru.md",
    "docs/ARCHITECTURE.en.md",
    "docs/RULES.md",
    "docs/RULES.en.md",
    "docs/PLAN.md",
    "docs/PLAN.en.md",
    "docs/index.md",
    "AGENTS.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "LICENSE",
]


def markdown_files() -> list[Path]:
    return sorted(
        p
        for p in ROOT.rglob("*.md")
        if not any(part in SKIP_DIRS for part in p.relative_to(ROOT).parts)
    )


def check() -> list[str]:
    issues: list[str] = []

    for name in REQUIRED:
        if not (ROOT / name).exists():
            issues.append(f"missing required file: {name}")

    for path in markdown_files():
        rel = path.relative_to(ROOT)
        text = path.read_text(encoding="utf-8")
        if text.count("```") % 2:
            issues.append(f"{rel}: unbalanced code fence")
        for match in LINK_RE.finditer(text):
            target = match.group(1).split("#", 1)[0]
            if not target or "://" in target or target.startswith(("mailto:", "tel:")):
                continue
            resolved = (path.parent / target).resolve()
            try:
                resolved.relative_to(ROOT.resolve())
            except ValueError:
                issues.append(f"{rel}: link escapes repository: {target}")
                continue
            if not resolved.exists():
                issues.append(f"{rel}: broken link: {target}")

    return issues


def main() -> int:
    files = markdown_files()
    issues = check()
    print(f"checked {len(files)} markdown files")
    for issue in issues:
        print(f"ISSUE: {issue}")
    if issues:
        print(f"failed with {len(issues)} issue(s)")
        return 1
    print("docs ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
