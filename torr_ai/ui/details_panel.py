from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QProgressBar,
    QPushButton,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.models import PieceStatus, TorrentEntry
from ..inference.planner import InferencePlan
from .theme import human_size, human_speed, human_time, make_scroll_area

HEADERS = ["#", "Слой / тензор", "Размер", "Куски", "Держатели", "Состояние"]


class DetailsPanel(QWidget):
    def __init__(self, service, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self.tabs = QTabWidget()
        self.general = self._general_tab()
        self.layers = self._layers_tab()
        self.files = self._files_tab()
        self.peers = self._peers_tab()
        self.trackers = QListWidget()
        self.trackers.setMinimumHeight(100)
        self.speed = self._speed_tab()
        self.inference = self._inference_tab()
        self.clones = self._clones_tab()
        self.tabs.addTab(self.general, "Общее")
        self.tabs.addTab(self.layers, "Слои")
        self.tabs.addTab(self.files, "Файлы")
        self.tabs.addTab(self.peers, "Пиры")
        self.tabs.addTab(self.trackers, "Трекеры / Web-seeds")
        self.tabs.addTab(self.speed, "Скорость")
        self.tabs.addTab(self.inference, "Инференс")
        self.tabs.addTab(self.clones, "Клоны слоёв")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.addWidget(self.tabs)

    def _general_tab(self) -> QWidget:
        w = QWidget()
        form = QVBoxLayout(w)
        self.lbl_name = QLabel("—")
        self.lbl_name.setStyleSheet("font-weight: bold; font-size: 14px;")
        self.lbl_info = QLabel("")
        self.lbl_status = QLabel("")
        self.lbl_trust = QLabel("")
        self.lbl_components = QLabel("")
        self.lbl_path = QLabel("")
        form.addWidget(self.lbl_name)
        form.addWidget(self.lbl_status)
        form.addWidget(self.lbl_trust)
        form.addWidget(self.lbl_components)
        form.addWidget(self.lbl_info)
        form.addWidget(self.lbl_path)
        form.addStretch(1)
        return make_scroll_area(w)

    def _layers_tab(self) -> QTableWidget:
        table = QTableWidget(0, len(HEADERS))
        table.setHorizontalHeaderLabels(HEADERS)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setMinimumHeight(100)
        return table

    def _files_tab(self) -> QTableWidget:
        table = QTableWidget(0, 4)
        table.setHorizontalHeaderLabels(["Файл", "Размер", "Приоритет", "Готовность"])
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setMinimumHeight(100)
        return table

    def _peers_tab(self) -> QTableWidget:
        table = QTableWidget(0, 6)
        table.setHorizontalHeaderLabels(["Адрес", "Клиент", "↓", "↑", "Ping", "Слои"])
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setMinimumHeight(100)
        return table

    def _speed_tab(self) -> QWidget:
        w = QWidget()
        box = QGroupBox("Текущая скорость")
        layout = QVBoxLayout(box)
        self.lbl_speed = QLabel("—")
        self.bar_down = QProgressBar()
        self.bar_up = QProgressBar()
        self.bar_down.setMaximum(100)
        self.bar_up.setMaximum(100)
        self.lbl_limits = QLabel("")
        layout.addWidget(self.lbl_speed)
        layout.addWidget(QLabel("Загрузка"))
        layout.addWidget(self.bar_down)
        layout.addWidget(QLabel("Отдача"))
        layout.addWidget(self.bar_up)
        layout.addWidget(self.lbl_limits)
        outer = QVBoxLayout(w)
        outer.addWidget(box)
        outer.addStretch(1)
        return make_scroll_area(w)

    def _inference_tab(self) -> QWidget:
        w = QWidget()
        outer = QVBoxLayout(w)
        self.lbl_plan = QLabel("План слоёв ещё не построен")
        self.lbl_plan.setWordWrap(True)
        self.route_tree = QTreeWidget()
        self.route_tree.setHeaderLabels(
            ["Узел", "Диапазон", "Ping", "Тип", "Стоимость", "Причина"]
        )
        route_header = self.route_tree.header()
        route_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        route_header.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        for column in range(1, 5):
            route_header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.route_tree.setUniformRowHeights(True)
        self.lbl_perf = QLabel("—")
        self.btn_run = QPushButton("Запустить модель (Run)")
        self.btn_run.clicked.connect(self._on_run)
        hint = QLabel("R8–R11: критические слои должны быть локальными или у надёжных пиров; KV-cache остаётся на владельце диапазона.")
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        outer.addWidget(self.btn_run)
        outer.addWidget(self.lbl_plan)
        outer.addWidget(self.route_tree)
        outer.addWidget(self.lbl_perf)
        outer.addWidget(hint)
        outer.addStretch(1)
        self._entry: TorrentEntry | None = None
        self._plan: InferencePlan | None = None
        return make_scroll_area(w)

    def _clones_tab(self) -> QTableWidget:
        table = QTableWidget(0, 8)
        table.setHorizontalHeaderLabels(
            [
                "#",
                "Слой",
                "Клоны",
                "RAM/VRAM",
                "Цель",
                "Спрос",
                "Лучший клон",
                "Стоимость",
            ]
        )
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Stretch
        )
        table.setHorizontalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel
        )
        table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setMinimumHeight(100)
        return table

    def _on_run(self) -> None:
        if self._entry:
            self.service.set_runtime_loaded(self._entry.id, not self._entry.runtime_loaded)

    def update(self, entry: TorrentEntry | None, plan: InferencePlan | None = None) -> None:
        self._entry, self._plan = entry, plan
        if not entry:
            return
        m = entry.manifest
        self.lbl_name.setText(m.name)
        self.lbl_status.setText(
            f"Статус: {entry.status.value} · готовность {entry.progress * 100:.1f}% · "
            f"слоёв {entry.layers_ready}/{len(m.layers)} · здоровье: {entry.health}"
        )
        verdict = entry.verification
        self.lbl_trust.setText(
            f"Подпись: {verdict.label if verdict else '—'} ({verdict.signer if verdict else ''}) · лицензия: {m.license}"
        )
        self.lbl_trust.setObjectName("good" if verdict and verdict.ok else "bad")
        if m.components:
            parts = [
                f"{item.kind}: {item.name} "
                f"({human_size(item.size)}, файлов {item.file_count})"
                for item in m.components
            ]
            self.lbl_components.setText("Бандл · " + " · ".join(parts))
        else:
            self.lbl_components.setText("")
        self.lbl_info.setText(
            f"Размер {human_size(m.total_size)} · кусок {human_size(m.piece_size)} · "
            f"сиды {entry.seeds} · пиры {entry.peers} · ETA {human_time(entry.eta)} · ratio {entry.ratio:.2f}"
        )
        self.lbl_path.setText(entry.path)

        self._fill_layers(entry)
        self._fill_files(entry)
        self._fill_peers(entry)
        self._fill_clones(entry)

        self.trackers.clear()
        sources = ([m.magnet] if m.magnet else []) + list(
            self.service.webseeds.urls(m, entry)
        )
        for tracker in dict.fromkeys(sources):
            self.trackers.addItem(tracker)

        self.lbl_speed.setText(
            f"↓ {human_speed(entry.dl_speed)}   ↑ {human_speed(entry.ul_speed)}   "
            f"скачано {human_size(entry.downloaded)}   отдано {human_size(entry.uploaded)}"
        )
        self.bar_down.setValue(min(100, int(entry.dl_speed / (50 * 1024 * 1024) * 100)))
        self.bar_up.setValue(min(100, int(entry.ul_speed / (20 * 1024 * 1024) * 100)))
        self.lbl_limits.setText(
            f"Лимиты: ↓ {self.service.settings.download_limit_kbps or '∞'} КБ/с · ↑ {self.service.settings.upload_limit_kbps or '∞'} КБ/с"
        )

        if plan:
            self.btn_run.setEnabled(plan.ready)
            self.btn_run.setText("Остановить модель" if entry.runtime_loaded else "Запустить модель (Run)")
            self.lbl_plan.setText(
                f"Готовность: {'ДА' if plan.ready else 'НЕТ'} — {plan.reason or 'все критические слои доступны'}\n"
                f"Локальных слоёв: {len(plan.local_layers)} · удалённых: {len(plan.remote_layers)} · "
                f"стоимость: {plan.total_cost_ms:.1f} мс · {plan.route_reason}"
            )
            self.route_tree.clear()
            for hop in plan.route:
                item = QTreeWidgetItem(
                    [
                        hop.node,
                        hop.layers,
                        f"{hop.latency_ms:.1f} мс",
                        "удалённый" if hop.remote else "локальный",
                        f"{hop.cost_ms:.1f} мс",
                        hop.reason,
                    ]
                )
                item.setForeground(3, QColor("#e0a45e" if hop.remote else "#6cc06c"))
                self.route_tree.addTopLevelItem(item)
            self.lbl_perf.setText("R9: удалённые узлы получают только активации; промпты не передаются в каталог.")
        else:
            self.btn_run.setEnabled(False)

    def _fill_layers(self, entry: TorrentEntry) -> None:
        table = self.layers
        table.setRowCount(len(entry.manifest.layers))
        for row, layer in enumerate(entry.manifest.layers):
            done = 0
            total = 0
            for i in range(layer.piece_start, min(layer.piece_end + 1, len(entry.pieces))):
                total += 1
                if entry.pieces[i] == PieceStatus.VERIFIED:
                    done += 1
            state = "локально" if done == total else ("загрузка" if done else "нет данных")
            holders = ", ".join(layer.holders[:3]) or ("—" if done else f"у {len(entry.peer_list)} пиров")
            values = [str(layer.index), layer.name, human_size(layer.size), f"{done}/{total}", holders, state]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                if col == 5:
                    item.setForeground(QColor("#6cc06c" if done == total else "#e0a45e" if done else "#888"))
                table.setItem(row, col, item)

    def _fill_files(self, entry: TorrentEntry) -> None:
        table = self.files
        table.setRowCount(len(entry.manifest.files))
        for row, info in enumerate(entry.manifest.files):
            values = [info.path, human_size(info.size), str(info.priority), f"{entry.progress * 100:.0f}%"]
            for col, value in enumerate(values):
                table.setItem(row, col, QTableWidgetItem(value))

    def _fill_peers(self, entry: TorrentEntry) -> None:
        table = self.peers
        peers = self.service.peers_for(entry)[:100]
        table.setRowCount(len(peers))
        for row, peer in enumerate(peers):
            values = [
                peer.address,
                peer.client,
                human_speed(peer.dl_speed),
                human_speed(peer.ul_speed),
                f"{peer.latency_ms:.1f} мс",
                f"{len(peer.layers)} слоёв · очередь {peer.queue_depth:.0f} · "
                f"загрузка {peer.load * 100:.0f}% · {'жив' if peer.alive else 'недоступен'}",
            ]
            for col, value in enumerate(values):
                table.setItem(row, col, QTableWidgetItem(value))

    def _fill_clones(self, entry: TorrentEntry) -> None:
        table = self.clones
        try:
            states = self.service.orchestrator.clone_states(entry, self.service.peers_for(entry))
        except Exception:
            states = []
        table.setRowCount(len(states))
        for row, state in enumerate(states):
            best = f"{state.best_peer} ({state.best_ping_ms:.1f} мс)" if state.best_peer else "—"
            values = [
                str(state.index),
                state.name,
                str(state.clones),
                str(state.memory_clones),
                str(state.target),
                f"{state.demand:.2f}",
                best,
                f"{state.best_cost_ms:.1f} мс",
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                if col == 2 and state.deficit > 0:
                    item.setForeground(QColor("#e0a45e"))
                table.setItem(row, col, item)
