from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from ..app.service import ApplicationService
from . import i18n
from .dialogs import WelcomeDialog, shutdown_qthread_workers
from .main_window import MainWindow


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("TorrAi")
    service = ApplicationService()
    i18n.install(getattr(service.settings, "ui_language", "ru"))
    if not getattr(service.settings, "onboarding_accepted", False):
        welcome = WelcomeDialog(service)
        if not welcome.exec():
            service.shutdown()
            return 0
    service.start()
    window = MainWindow(service)
    window.show()
    result = app.exec()
    shutdown_qthread_workers()
    service.shutdown()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
