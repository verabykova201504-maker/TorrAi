from __future__ import annotations

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QFontMetrics, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QDockWidget,
    QLabel,
    QApplication,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QTabWidget,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from pathlib import Path

from . import i18n
from .chat_view import ChatView
from .orchestrator_view import OrchestratorView
from .settings_view import RulesView, SettingsView
from .statistics_view import StatisticsView
from .theme import apply_theme, expanding, fit_to_screen, human_size, human_speed
from .toasts import ErrorCenterDialog, ErrorLog, ToastHost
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
        self.setWindowTitle(i18n.t("window.title", version=__version__))
        fit_to_screen(self, 1360, 860)
        self.setMinimumSize(520, 340)
        apply_theme(
            getattr(service.settings, "ui_theme", "dark"),
            float(getattr(service.settings, "ui_font_scale", 1.0) or 1.0),
        )

        self.tabs = expanding(QTabWidget())
        self.torrents = TorrentsView(service)
        self.chat = ChatView(service)
        self.stats = StatisticsView(service)
        self.orchestrator = OrchestratorView(service)
        self.settings = SettingsView(service, self)
        self.rules = RulesView()
        self.tabs.addTab(self.torrents, i18n.t("tab.torrents"))
        self.tabs.addTab(self.chat, i18n.t("tab.chat"))
        self.tabs.addTab(self.orchestrator, i18n.t("tab.orchestrator"))
        self.tabs.addTab(self.stats, i18n.t("tab.stats"))
        self.tabs.addTab(self.settings, i18n.t("tab.settings"))
        self.tabs.addTab(self.rules, i18n.t("tab.rules"))
        self.torrents.open_chat_requested.connect(self._goto_chat)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.setCentralWidget(self.tabs)

        self._make_toolbar()
        self._make_status()
        # UI-09: Ctrl+1..6 — вкладки с клавиатуры.
        for index in range(self.tabs.count()):
            shortcut = QShortcut(QKeySequence(f"Ctrl+{index + 1}"), self)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.activated.connect(lambda i=index: self.tabs.setCurrentIndex(i))
        # UI-11: тосты поверх центрального виджета + журнал ошибок.
        self._error_log = ErrorLog()
        self._toasts = ToastHost(self.tabs)
        self._update_error_badge()

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMinimumHeight(70)
        self.log_view.setMaximumHeight(160)
        # UI-13: фильтр по уровню/тексту, копирование, сохранение лога в файл.
        log_panel = QWidget()
        log_layout = QVBoxLayout(log_panel)
        log_layout.setContentsMargins(4, 4, 4, 4)
        log_controls = QHBoxLayout()
        self.log_level_combo = QComboBox()
        self.log_level_combo.addItem(i18n.t("log.filter_level"), "all")
        self.log_level_combo.addItem(i18n.t("log.level_error"), "error")
        self.log_level_combo.addItem(i18n.t("log.level_warn"), "warn")
        self.log_level_combo.currentIndexChanged.connect(lambda _i: self._refilter_log())
        log_controls.addWidget(self.log_level_combo)
        self.log_search = QLineEdit()
        self.log_search.setPlaceholderText(i18n.t("a11y.search"))
        self.log_search.textChanged.connect(lambda _t: self._refilter_log())
        log_controls.addWidget(self.log_search, 1)
        btn_log_copy = QPushButton(i18n.t("log.copy"))
        self._btn_log_copy = btn_log_copy
        btn_log_copy.setMaximumWidth(110)
        btn_log_copy.clicked.connect(
            lambda: QApplication.clipboard().setText(self.log_view.toPlainText())  # type: ignore[union-attr]
        )
        log_controls.addWidget(btn_log_copy)
        btn_log_save = QPushButton(i18n.t("log.save"))
        self._btn_log_save = btn_log_save
        btn_log_save.setMaximumWidth(110)
        btn_log_save.clicked.connect(self._save_log_file)
        log_controls.addWidget(btn_log_save)
        log_layout.addLayout(log_controls)
        log_layout.addWidget(self.log_view, 1)
        self._log_lines: list[str] = []
        dock = QDockWidget(i18n.t("dock.log"), self)
        self._dock = dock
        dock.setWidget(log_panel)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, dock)

        self.log_bridge = LogBridge()
        self.log_bridge.line.connect(self._on_log)
        service.bus.subscribe("log", self.log_bridge.line.emit)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(200)
        self._ticks = 0
        i18n.subscribe(self.retranslate)
        self._tick()

    def retranslate(self) -> None:
        """UI-01: перерисовать строки главного окна при смене языка (без перезапуска)."""
        self.setWindowTitle(i18n.t("window.title", version=__version__))
        for widget, key in (
            (self.torrents, "tab.torrents"),
            (self.chat, "tab.chat"),
            (self.orchestrator, "tab.orchestrator"),
            (self.stats, "tab.stats"),
            (self.settings, "tab.settings"),
            (self.rules, "tab.rules"),
        ):
            index = self.tabs.indexOf(widget)
            if index >= 0:
                self.tabs.setTabText(index, i18n.t(key))
        for action, key in (
            (self._act_chat, "action.chat"),
            (self._act_torrents, "action.torrents"),
            (self._act_nodes, "action.nodes"),
            (self._act_api, "action.api"),
            (self._act_about, "action.about"),
        ):
            action.setText(i18n.t(key))
        self._dock.setWindowTitle(i18n.t("dock.log"))
        self._btn_log_copy.setText(i18n.t("log.copy"))
        self._btn_log_save.setText(i18n.t("log.save"))
        self.log_level_combo.setItemText(0, i18n.t("log.filter_level"))
        self.log_level_combo.setItemText(1, i18n.t("log.level_error"))
        self.log_level_combo.setItemText(2, i18n.t("log.level_warn"))
        self._update_error_badge()
        self._tick()

    def _make_toolbar(self) -> None:
        bar = QToolBar(i18n.t("main.toolbar"))
        self.addToolBar(bar)
        self._act_chat = QAction(i18n.t("action.chat"), self)
        self._act_chat.triggered.connect(lambda: self.tabs.setCurrentWidget(self.chat))
        bar.addAction(self._act_chat)
        self._act_torrents = QAction(i18n.t("action.torrents"), self)
        self._act_torrents.triggered.connect(lambda: self.tabs.setCurrentWidget(self.torrents))
        bar.addAction(self._act_torrents)
        bar.addSeparator()
        self._act_nodes = QAction(i18n.t("action.nodes"), self)
        self._act_nodes.triggered.connect(self._show_nodes)
        bar.addAction(self._act_nodes)
        self._act_api = QAction(i18n.t("action.api"), self)
        self._act_api.triggered.connect(self._show_api)
        bar.addAction(self._act_api)
        self._act_about = QAction(i18n.t("action.about"), self)
        self._act_about.triggered.connect(self._about)
        bar.addAction(self._act_about)

    def _make_status(self) -> None:
        self.lbl_dht = ElidedLabel("DHT: —")
        self.lbl_network = ElidedLabel(i18n.t("status.network", mode="—"))
        self.lbl_tokens = ElidedLabel(i18n.t("status.tokens", requested="—", served="—"))
        self.lbl_disk = ElidedLabel(i18n.t("status.free", size="—"))
        self.lbl_speed = ElidedLabel("↓ — ↑ —")
        self.lbl_api = ElidedLabel(
            f"API: http://{self.service.settings.api_host}:{self.service.settings.api_port}/v1"
        )
        self.lbl_api.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.btn_errors = QPushButton(i18n.t("toasts.button"))
        self.btn_errors.clicked.connect(lambda: self._show_error_center())
        for widget, stretch in (
            (self.lbl_dht, 0),
            (self.lbl_network, 0),
            (self.lbl_tokens, 0),
            (self.lbl_disk, 0),
            (self.lbl_speed, 0),
            (self.lbl_api, 1),
        ):
            self.statusBar().addWidget(widget, stretch)
        self.statusBar().addWidget(self.btn_errors, 0)
        self.statusBar().showMessage(i18n.t("status.ready"))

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
        self.lbl_dht.setText(
            i18n.t(
                "status.dht",
                seeds=sum(e.seeds for e in entries),
                peers=sum(e.peers for e in entries),
            )
        )
        self.lbl_network.setText(i18n.t("status.network", mode=self.service.network_mode))
        self.lbl_tokens.setText(
            i18n.t("status.tokens", requested=tokens["requested"], served=tokens["served"])
        )
        self.lbl_disk.setText(i18n.t("status.free", size=human_size(self.service.storage.free_bytes())))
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

    @staticmethod
    def _log_level(text: str) -> str:
        lowered = text.lower()
        if "ошибк" in lowered or "error" in lowered or "failed" in lowered or "traceback" in lowered:
            return "error"
        if "предупрежд" in lowered or "warning" in lowered or "warn" in lowered:
            return "warn"
        return "info"

    def _log_matches(self, text: str) -> bool:
        level = str(self.log_level_combo.currentData() or "all")
        if level == "error" and self._log_level(text) != "error":
            return False
        if level == "warn" and self._log_level(text) not in ("warn", "error"):
            return False
        needle = self.log_search.text().strip().lower()
        return not needle or needle in text.lower()

    def _refilter_log(self) -> None:
        self.log_view.clear()
        for line in self._log_lines:
            if self._log_matches(line):
                self.log_view.appendPlainText(line)

    def _save_log_file(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, i18n.t("log.save"), "torrai-log.txt", "Text (*.txt)"
        )
        if not path:
            return
        try:
            Path(path).write_text(self.log_view.toPlainText(), encoding="utf-8")
        except OSError as exc:
            self.notify_error(i18n.t("log.save"), str(exc))

    def _on_log(self, text: str) -> None:
        self._log_lines.append(text)
        if len(self._log_lines) > 5000:
            self._log_lines = self._log_lines[-5000:]
        if self._log_matches(text):
            self.log_view.appendPlainText(text)
        self.statusBar().showMessage(text[:120], 4000)
        lowered = text.lower()
        if "ошибк" in lowered or "error" in lowered or "failed" in lowered:
            self._error_log.record("log", text)
            self._update_error_badge()

    def notify(self, title: str, text: str = "", *, kind: str = "info") -> None:
        """UI-11: всплывающее уведомление (тост) без модального диалога."""
        self._toasts.show_toast(title, text, kind=kind)

    def notify_error(self, title: str, text: str = "") -> None:
        """UI-11: ошибка → тост + запись в центр ошибок + бейдж в статус-баре."""
        self._error_log.record(title, text)
        self._update_error_badge()
        self._toasts.show_toast(title, text, kind="error")

    def _update_error_badge(self) -> None:
        count = len(getattr(self, "_error_log", []))
        suffix = f" ({count})" if count else ""
        if hasattr(self, "btn_errors"):
            self.btn_errors.setText(i18n.t("toasts.button") + suffix)

    def _show_error_center(self, *, modal: bool = True) -> ErrorCenterDialog:
        dialog = ErrorCenterDialog(
            self._error_log, self, on_change=self._update_error_badge
        )
        if modal:
            dialog.exec()
        return dialog

    def _show_nodes(self) -> None:
        from .dialogs import NodesDialog

        dialog = NodesDialog(self.service, self)
        dialog.exec()

    def _show_api(self) -> None:
        s = self.service.settings
        QMessageBox.information(
            self,
            i18n.t("main.api_title"),
            i18n.t(
                "main.api_body",
                url=f"http://{s.api_host}:{s.api_port}/v1/chat/completions",
            ),
        )

    def _about(self) -> None:
        QMessageBox.about(
            self,
            "TorrAi",
            i18n.t("main.about_body", version=__version__),
        )

    def closeEvent(self, event) -> None:  # noqa: N802
        self.timer.stop()
        i18n.unsubscribe(self.retranslate)
        self.service.bus.unsubscribe("log", self.log_bridge.line.emit)
        super().closeEvent(event)
