"""Headless UI smoke test: QT_QPA_PLATFORM=offscreen python tests/smoke_ui.py"""
from __future__ import annotations

import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from torr_ai.app.service import ApplicationService
from torr_ai.ui.chat_view import ChatView
from torr_ai.ui.dialogs import IncompleteModelsDialog
from torr_ai.ui.main_window import MainWindow


def main() -> int:
    app = QApplication(sys.argv)
    service = ApplicationService(data_dir=tempfile.mkdtemp(prefix="torrai-ui-"))
    service.start()
    window = MainWindow(service)
    window.show()
    incomplete = IncompleteModelsDialog(service, window)
    incomplete.refresh()
    incomplete.close()
    sessions_before = len(service.gateway.sessions())
    second_chat = ChatView(service)
    assert len(service.gateway.sessions()) == sessions_before, "startup created extra chat session"
    second_chat.close()
    app.processEvents()
    window.chat.input.setPlainText("Привет, TorrAi! Как ты работаешь?")
    window.chat.send()
    QTimer.singleShot(2500, app.quit)
    result = app.exec()
    print("UI smoke ok, tabs:", window.tabs.count(), "messages:", len(window.chat.session.messages))
    service.shutdown()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
