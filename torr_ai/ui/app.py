from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from ..app.service import ApplicationService
from .main_window import MainWindow


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("TorrAi")
    service = ApplicationService()
    service.start()
    window = MainWindow(service)
    window.show()
    result = app.exec()
    service.shutdown()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
