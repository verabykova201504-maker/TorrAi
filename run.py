"""Entry point: python run.py"""
import os
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


def _wait_for_qt_dirs() -> None:
    """Frozen-старт сразу после установки: дождаться доступности Qt-каталогов.

    Свежеустановленные DLL на Windows могут несколько секунд сканироваться
    антивирусом; PySide6 в этом случае падает на импорте с «shiboken6/...
    does not exist». Ждём (до 15 с), пока каталог не станет читаемым.
    """
    if not getattr(sys, "frozen", False):
        return
    exe_dir = os.path.dirname(sys.executable)
    candidates = [
        os.path.join(exe_dir, "_internal", "shiboken6"),
        os.path.join(exe_dir, "shiboken6"),
    ]
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        for candidate in candidates:
            try:
                if os.path.isdir(candidate) and os.listdir(candidate):
                    return
            except OSError:
                continue
        time.sleep(0.25)


_wait_for_qt_dirs()

from torr_ai.ui.app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
