from __future__ import annotations

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QFontMetrics, QIcon
from PySide6.QtWidgets import (
    QDockWidget,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QSizePolicy,
    QTabWidget,
    QToolBar,
)

from .. import __version__
from .chat_view import ChatView
from .orchestrator_view import OrchestratorView
from .settings_view import RulesView, SettingsView
from .statistics_view import StatisticsView
from .theme import STYLESHEET, expanding, fit_to_screen, human_size, human_speed
from .torrents_view import TorrentsView


class LogBridge(QObject):
    line = Signal(str)


class ElidedLabel(QLabel):
    """QLabel, который укорачивает текст многоточием вместо переполнения панели."""

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(text, parent)
        self._text = str(text)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)

    def setText(self, text: str) -> None:  # noqa: N802
        self._text = str(text)
        super().setText(self._elided())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        super().setText(self._elided())

    def _elided(self) -> str:
        if not self._text:
            return ""
        metrics = QFontMetrics(self.font())
        width = max(1, self.contentsRect().width())
        return metrics.elidedText(self._text, Qt.TextElideMode.ElideRight, width)


class MainWindow(QMainWindow):
    def __init__(self, service) -> None:
        super().__init__()
        self.service = service
        self.setWindowTitle(f"TorrAi {__version__} — распределённые модели, BitTorrent-стиль")
        fit_to_screen(self, 1360, 860)
        self.setMinimumSize(560, 360)
        self.setStyleSheet(STYLESHEET)

        self.tabs = expanding(QTabWidget())
        self.torrents = TorrentsView(service)
        self.chat = ChatView(service)
        self.stats = StatisticsView(service)
        self.orchestrator = OrchestratorView(service)
        self.settings = SettingsView(service, self)
        self.rules = RulesView()
        self.tabs.addTab(self.torrents, "Торренты")
        self.tabs.addTab(self.chat, "Чат")
        self.tabs.addTab(self.orchestrator, "Оркестратор")
        self.tabs.addTab(self.stats, "Статистика")
        self.tabs.addTab(self.settings, "Настройки")
        self.tabs.addTab(self.rules, "Правила R1–R33")
        self.torrents.open_chat_requested.connect(self._goto_chat)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.setCentralWidget(self.tabs)

        self._make_toolbar()
        self._make_status()

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMinimumHeight(70)
        self.log_view.setMaximumHeight(160)
        dock = QDockWidget("Лог", self)
        dock.setWidget(self.log_view)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, dock)

        self.log_bridge = LogBridge()
        self.log_bridge.line.connect(self._on_log)
        service.bus.subscribe("log", self.log_bridge.line.emit)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(200)
        self._ticks = 0
        self._tick()

    def _make_toolbar(self) -> None:
        bar = QToolBar("Главная")
        self.addToolBar(bar)
        act_chat = QAction("💬 Чат", self)
        act_chat.triggered.connect(lambda: self.tabs.setCurrentWidget(self.chat))
        bar.addAction(act_chat)
        act_torrents = QAction("📦 Торренты", self)
        act_torrents.triggered.connect(lambda: self.tabs.setCurrentWidget(self.torrents))
        bar.addAction(act_torrents)
        bar.addSeparator()
        act_nodes = QAction("🌐 Узлы слоёв", self)
        act_nodes.triggered.connect(self._show_nodes)
        bar.addAction(act_nodes)
        act_api = QAction("API", self)
        act_api.triggered.connect(self._show_api)
        bar.addAction(act_api)
        act_about = QAction("О программе", self)
        act_about.triggered.connect(self._about)
        bar.addAction(act_about)

    def _make_status(self) -> None:
        self.lbl_dht = ElidedLabel("DHT: —")
        self.lbl_network = ElidedLabel("Сеть: —")
        self.lbl_tokens = ElidedLabel("Токены: —")
        self.lbl_disk = ElidedLabel("Свободно: —")
        self.lbl_speed = ElidedLabel("↓ — ↑ —")
        self.lbl_api = ElidedLabel(
            f"API: http://{self.service.settings.api_host}:{self.service.settings.api_port}/v1"
        )
        self.lbl_api.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        for widget, stretch in (
            (self.lbl_dht, 0),
            (self.lbl_network, 0),
            (self.lbl_tokens, 0),
            (self.lbl_disk, 0),
            (self.lbl_speed, 0),
            (self.lbl_api, 1),
        ):
            self.statusBar().addWidget(widget, stretch)
        self.statusBar().showMessage("Готово")

    def _tick(self) -> None:
        entries = self.service.entries
        self.torrents.refresh()
        self._ticks += 1
        if self._ticks % 5 == 0:
            self.stats.refresh()
            self.chat.refresh()
            if self.tabs.currentWidget() is self.orchestrator:
                self.orchestrator.refresh()
            for entry in entries:
                if self.service.gateway.maybe_unload_idle(entry):
                    self.service.log(f"R19: модель {entry.id} выгружена после простоя")
        dl = sum(e.dl_speed for e in entries)
        ul = sum(e.ul_speed for e in entries)
        tokens = self.service.token_counters()
        self.lbl_dht.setText(f"DHT: {sum(e.seeds for e in entries)} сидов · {sum(e.peers for e in entries)} пиров")
        self.lbl_network.setText(f"Сеть: {self.service.network_mode}")
        self.lbl_tokens.setText(
            f"Запрошено из сети (токенов): {tokens['requested']} · "
            f"Отдано в сеть (токенов): {tokens['served']}"
        )
        self.lbl_disk.setText(f"Свободно: {human_size(self.service.storage.free_bytes())}")
        self.lbl_speed.setText(f"↓ {human_speed(dl)}   ↑ {human_speed(ul)}")

    def _on_tab_changed(self, index: int) -> None:
        if self.tabs.widget(index) is self.orchestrator:
            self.orchestrator.refresh()

    def _goto_chat(self, release_id: str) -> None:
        entry = self.service.entry(release_id)
        if entry:
            idx = self.chat.model_combo.findData(release_id)
            if idx >= 0:
                # Не блокируем сигнал: _on_model_changed создаст новую сессию
                # для выбранного релиза и обновит доступность чата (R17).
                self.chat.model_combo.setCurrentIndex(idx)
            self.chat.reload_models()
        self.tabs.setCurrentWidget(self.chat)

    def _on_log(self, text: str) -> None:
        self.log_view.appendPlainText(text)
        self.statusBar().showMessage(text[:120], 4000)

    def _show_nodes(self) -> None:
        from .dialogs import NodesDialog

        dialog = NodesDialog(self.service, self)
        dialog.exec()

    def _show_api(self) -> None:
        s = self.service.settings
        QMessageBox.information(
            self,
            "Локальный API",
            f"OpenAI-совместимый endpoint:\nhttp://{s.api_host}:{s.api_port}/v1/chat/completions\n\n"
            "GET /v1/models · GET /v1/status · GET /v1/orchestrator/state\n"
            "POST /v1/images/generations · POST /v1/audio/speech\n"
            "Потоковый режим: stream: true; вложения — content parts image_url/input_audio",
        )

    def _about(self) -> None:
        QMessageBox.about(
            self,
            "TorrAi",
            f"TorrAi {__version__}\n\nРаспределённое хранение и запуск локальных ИИ-моделей в стиле BitTorrent.\n"
            "Интерфейс uTorrent-стиля: список релизов, куски/слои, пиры, скорости, доверие.\n"
            "Вкладка «Чат» — потоковое общение с запущенной моделью и маршрутом слоёв.\n\n"
            "R1–R33: подписи, хеши, квота, критические слои, приватность активаций, "
            "репутация и кредиты.",
        )

    def closeEvent(self, event) -> None:  # noqa: N802
        self.timer.stop()
        self.service.bus.unsubscribe("log", self.log_bridge.line.emit)
        super().closeEvent(event)
