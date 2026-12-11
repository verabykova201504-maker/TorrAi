"""Тосты и центр ошибок (UI-11).

Тосты — всплывающие уведомления поверх главного окна (автоматически
скрываются), центр ошибок — диалог со списком записанных ошибок
(``ErrorLog``): новые сверху, копирование в буфер, очистка.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import i18n

MAX_ERRORS = 100


@dataclass(frozen=True)
class ErrorRecord:
    title: str
    text: str
    timestamp: float


class ErrorLog:
    """Ограниченный журнал ошибок для центра ошибок (без UI-зависимостей)."""

    def __init__(self, capacity: int = MAX_ERRORS) -> None:
        self._capacity = max(1, int(capacity))
        self._items: list[ErrorRecord] = []

    def record(self, title: str, text: str, timestamp: float | None = None) -> ErrorRecord:
        item = ErrorRecord(
            title=str(title or ""),
            text=str(text or ""),
            timestamp=time.time() if timestamp is None else float(timestamp),
        )
        self._items.append(item)
        while len(self._items) > self._capacity:
            self._items.pop(0)
        return item

    def items(self) -> list[ErrorRecord]:
        """Свежие сверху."""
        return list(reversed(self._items))

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)


def format_error_line(record: ErrorRecord) -> str:
    stamp = time.strftime("%H:%M:%S", time.localtime(record.timestamp))
    return f"{stamp} — {record.title}: {record.text}" if record.title else f"{stamp} — {record.text}"


_KIND_STYLES = {
    "error": "#7a2b2b",
    "success": "#256b3a",
    "info": "#2f4a6b",
}


class ToastHost(QWidget):
    """Оверлей тостов в правом нижнем углу родительского виджета."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setStyleSheet("background: transparent;")
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(8, 8, 8, 8)
        self._layout.setSpacing(6)
        self._layout.addStretch(1)
        self._toasts: list[QFrame] = []
        self.hide()
        parent.installEventFilter(self)

    @property
    def toast_count(self) -> int:
        return len(self._toasts)

    def show_toast(
        self, title: str, text: str = "", *, kind: str = "info", timeout_ms: int = 5000
    ) -> QFrame:
        kind = kind if kind in _KIND_STYLES else "info"
        frame = QFrame(self)
        frame.setObjectName(f"toast_{kind}")
        frame.setStyleSheet(
            f"QFrame#toast_{kind} {{ background: {_KIND_STYLES[kind]}; border-radius: 8px; }}"
            " QLabel { color: white; }"
            " QPushButton { color: white; background: transparent; border: 0; }"
        )
        row = QHBoxLayout(frame)
        column = QVBoxLayout()
        if title:
            title_label = QLabel(title)
            title_label.setStyleSheet("font-weight: bold;")
            column.addWidget(title_label)
        if text:
            body = QLabel(text)
            body.setWordWrap(True)
            column.addWidget(body)
        row.addLayout(column, 1)
        close_btn = QPushButton("✕")
        close_btn.setFixedWidth(24)
        close_btn.clicked.connect(lambda: self._dismiss(frame))
        row.addWidget(close_btn)
        self._layout.addWidget(frame)
        self._toasts.append(frame)
        self._resize_to_parent()
        self.show()
        self.raise_()
        if timeout_ms and timeout_ms > 0:
            # ERR-10: контекст=self — таймер не сработает по уничтоженному хосту.
            QTimer.singleShot(timeout_ms, self, lambda: self._dismiss(frame))
        return frame

    def _dismiss(self, frame: QFrame) -> None:
        if frame in self._toasts:
            self._toasts.remove(frame)
        try:
            self._layout.removeWidget(frame)
            frame.deleteLater()
        except RuntimeError:
            pass  # ERR-10: C++-объект уже удалён — не падаем в Qt.
        if not self._toasts:
            self.hide()

    def _resize_to_parent(self) -> None:
        parent = self.parentWidget()
        if parent is not None:
            self.setGeometry(parent.rect())

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt API
        if event.type() == QEvent.Type.Resize:
            self._resize_to_parent()
        return super().eventFilter(watched, event)


class ErrorCenterDialog(QDialog):
    """Центр ошибок: список записей ErrorLog с копированием и очисткой."""

    def __init__(self, error_log: ErrorLog, parent=None, on_change=None) -> None:
        super().__init__(parent)
        self._log = error_log
        self._on_change = on_change
        self.setWindowTitle(i18n.t("toasts.errors_title"))
        self.setMinimumSize(560, 320)
        layout = QVBoxLayout(self)
        self.error_list = QListWidget()
        layout.addWidget(self.error_list, 1)
        self.empty_label = QLabel(i18n.t("toasts.empty"))
        layout.addWidget(self.empty_label)
        row = QHBoxLayout()
        btn_copy = QPushButton(i18n.t("toasts.copy"))
        btn_copy.clicked.connect(self._copy_all)
        btn_clear = QPushButton(i18n.t("toasts.clear"))
        btn_clear.clicked.connect(self._clear_all)
        btn_close = QPushButton(i18n.t("dlg.close"))
        btn_close.clicked.connect(self.accept)
        row.addStretch(1)
        row.addWidget(btn_copy)
        row.addWidget(btn_clear)
        row.addWidget(btn_close)
        layout.addLayout(row)
        self._refresh_list()

    def copy_text(self) -> str:
        return "\n".join(format_error_line(item) for item in self._log.items())

    def _refresh_list(self) -> None:
        self.error_list.clear()
        for item in self._log.items():
            self.error_list.addItem(format_error_line(item))
        self.empty_label.setVisible(len(self._log) == 0)
        self.error_list.setVisible(len(self._log) > 0)

    def _copy_all(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.copy_text())

    def _clear_all(self) -> None:
        self._log.clear()
        self._refresh_list()
        if self._on_change is not None:
            self._on_change()


__all__ = [
    "MAX_ERRORS",
    "ErrorRecord",
    "ErrorLog",
    "ErrorCenterDialog",
    "ToastHost",
    "format_error_line",
]
