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

from ..core.models import ModelStatus, PieceStatus, TorrentEntry
from ..inference.planner import InferencePlan, local_ready_layers, model_completeness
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
        self.memory = self._memory_tab()
        self.inference = self._inference_tab()
        self.clones = self._clones_tab()
        self.tabs.addTab(self.general, "Общее")
        self.tabs.addTab(self.layers, "Слои")
        self.tabs.addTab(self.files, "Файлы")
        self.tabs.addTab(self.peers, "Пиры")
        self.tabs.addTab(self.trackers, "Трекеры / Web-seeds")
        self.tabs.addTab(self.speed, "Скорость")
        self.tabs.addTab(self.memory, "ОЗУ + HDD")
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

    def _memory_tab(self) -> QWidget:
        """Визуальный цикл ОЗУ + HDD: сеть → проверенный кэш → RAM/VRAM."""
        w = QWidget()
        outer = QVBoxLayout(w)
        box = QGroupBox("ОЗУ + HDD: цикл проверенных слоёв")
        layout = QVBoxLayout(box)

        header = QHBoxLayout()
        self.lbl_memory_summary = QLabel("—")
        self.lbl_memory_summary.setStyleSheet("font-weight: bold;")
        btn_help = QPushButton("?")
        btn_help.setFixedWidth(30)
        btn_help.setToolTip("Зачем ОЗУ и HDD работают вместе")
        btn_help.clicked.connect(self.show_memory_help)
        header.addWidget(self.lbl_memory_summary, 1)
        header.addWidget(btn_help)
        layout.addLayout(header)

        layout.addWidget(QLabel("1. Скачивание проверенных слоёв в лимите ОЗУ"))
        self.lbl_memory_download = QLabel("—")
        self.lbl_memory_download.setWordWrap(True)
        self.bar_memory_download = QProgressBar()
        self.bar_memory_download.setMaximum(100)
        layout.addWidget(self.lbl_memory_download)
        layout.addWidget(self.bar_memory_download)

        layout.addWidget(QLabel("2. Загрузка проверенных слоёв в ОЗУ / VRAM"))
        self.lbl_memory_ram = QLabel("—")
        self.lbl_memory_ram.setWordWrap(True)
        self.bar_memory_ram = QProgressBar()
        self.bar_memory_ram.setMaximum(100)
        layout.addWidget(self.lbl_memory_ram)
        layout.addWidget(self.bar_memory_ram)

        self.lbl_memory_status = QLabel("—")
        self.lbl_memory_status.setWordWrap(True)
        self.lbl_memory_status.setStyleSheet("font-weight: bold;")
        layout.addWidget(self.lbl_memory_status)

        warning = QLabel(
            "ОЗУ ускоряет работу, но стирается при выключении или перезагрузке. "
            "Параллельно на HDD остаётся проверенная копия, поэтому после "
            "перезапуска слои не скачиваются заново — они снова загружаются в ОЗУ "
            "с диска. Если места мало, сначала освободите квоту в настройках."
        )
        warning.setObjectName("hint")
        warning.setWordWrap(True)
        layout.addWidget(warning)

        outer.addWidget(box)
        outer.addStretch(1)
        return make_scroll_area(w)

    def show_memory_help(self) -> None:
        from .dialogs import HelpDialog

        HelpDialog(
            "ОЗУ + HDD: как читать цикл",
            "<b>1. Скачивание в лимите ОЗУ</b><br>"
            "Сначала слой приходит из сети (LAN, DHT, web-seeds, пиры) и "
            "проверяется по SHA-256 из подписанного манифеста (R1). Только после "
            "успешной проверки он попадает в кэш — непроверенные байты не "
            "хранятся и не раздаются.<br><br>"
            "<b>2. Загрузка в ОЗУ / VRAM</b><br>"
            "Проверенные слои загружаются в память для быстрого запуска. "
            "Пока модель не запущена (Run), прогресс второго шага равен нулю: "
            "слои лежат на HDD и готовы к загрузке.<br><br>"
            "<b>Готовность ОК</b><br>"
            "Статус появляется, когда все слои проверены, копия на HDD "
            "подтверждена и модель загружена в ОЗУ. После этого чат и запуск "
            "модели доступны без повторного скачивания.<br><br>"
            "<b>Почему ОЗУ нужно подтверждать</b><br>"
            "ОЗУ очищается при выключении или перезагрузке. HDD хранит "
            "проверенную копию, поэтому TorrAi не теряет скачанные слои и при "
            "следующем запуске быстро поднимает их обратно в память.",
            self,
        ).exec()

    def _inference_tab(self) -> QWidget:
        w = QWidget()
        outer = QVBoxLayout(w)
        self.lbl_plan = QLabel("План слоёв ещё не построен")
        self.lbl_plan.setWordWrap(True)
        self.lbl_forward_mode = QLabel("")
        self.lbl_forward_mode.setWordWrap(True)
        self.lbl_forward_mode.setObjectName("hint")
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
        outer.addWidget(self.lbl_forward_mode)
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
        pieces_note = ""
        if entry.status in (ModelStatus.PARTIAL, ModelStatus.HEALING):
            ready_pieces = sum(1 for p in entry.pieces if p == PieceStatus.VERIFIED)
            pieces_note = f" · кусков {ready_pieces}/{len(entry.pieces)}"
        self.lbl_status.setText(
            f"Статус: {entry.status.value} · готовность {entry.progress * 100:.1f}%{pieces_note} · "
            f"слоёв {entry.layers_ready}/{len(m.layers)} · здоровье: {entry.health}"
        )
        # DIST-08: реальный forward или демо-протокол — видно в табе «Инференс».
        mode = str(getattr(self.service.settings, "inference_mode", "") or "")
        if mode == "distributed":
            probe = getattr(self.service.gateway, "real_forward_probe", None)
            try:
                is_real, why = probe(entry) if probe else (False, "нет пробы")
            except Exception:
                is_real, why = False, "ошибка пробы"
            self.lbl_forward_mode.setText(
                "Распределённый forward: реальный"
                if is_real
                else f"Распределённый forward: демо-протокол (fallback): {why}"
            )
        elif mode == "demo":
            self.lbl_forward_mode.setText("Режим: демо-генератор (диагностика, не модель)")
        else:
            self.lbl_forward_mode.setText(f"Режим инференса: {mode or '—'}")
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
        self._fill_memory(entry)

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

    def _fill_memory(self, entry: TorrentEntry) -> None:
        """Показать два шага цикла: сеть → проверенный кэш на HDD → RAM/VRAM."""
        completeness = model_completeness(entry)
        total = int(completeness.get("layers_total", 0) or 0)
        local = int(completeness.get("layers_local", 0) or 0)
        warm = int(completeness.get("layers_warm", 0) or 0)
        local_set = set(local_ready_layers(entry))
        local_bytes = sum(
            layer.size for layer in entry.manifest.layers if layer.index in local_set
        )
        download_pct = (
            int(round(local / total * 100))
            if total
            else int(round(float(entry.progress) * 100))
        )
        self.bar_memory_download.setValue(max(0, min(100, download_pct)))
        self.lbl_memory_download.setText(
            f"Проверено {local}/{total} слоёв · {human_size(local_bytes)} из "
            f"{human_size(entry.manifest.total_size)} · {download_pct}%"
        )

        ram_pct = int(round(warm / local * 100)) if local else 0
        self.bar_memory_ram.setValue(max(0, min(100, ram_pct)))
        self.lbl_memory_ram.setText(
            f"В ОЗУ/VRAM {warm}/{local} проверенных слоёв · {ram_pct}%"
            + ("" if entry.runtime_loaded else " · модель ещё не запущена (Run)")
        )
        self.lbl_memory_summary.setText(
            f"Готовность модели: {local}/{total} слоёв на HDD · "
            f"{warm}/{total} в ОЗУ/VRAM"
        )

        disk_ok = bool(completeness.get("complete")) or (
            total > 0 and local == total
        )
        ram_ok = local > 0 and warm == local
        if disk_ok and ram_ok:
            text = (
                "Готовность ОК: все слои проверены, копия на HDD подтверждена, "
                "модель загружена в ОЗУ/VRAM. Можно открывать чат."
            )
            color = "#6cc06c"
        elif disk_ok:
            text = (
                "Копия на HDD подтверждена. Нажмите «Запустить модель (Run)», "
                "чтобы загрузить проверенные слои в ОЗУ/VRAM."
            )
            color = "#e0a45e"
        else:
            text = (
                f"Идёт докачка: проверено {local}/{total} слоёв. "
                "Проверенные слои уже лежат на HDD, непроверенные не раздаются."
            )
            color = "#e0a45e"
        self.lbl_memory_status.setText(text)
        self.lbl_memory_status.setStyleSheet(f"font-weight: bold; color: {color};")
