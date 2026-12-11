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
from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices

from ..inference.planner import InferencePlan, build_plan, local_ready_layers, model_completeness
from . import i18n
from .theme import human_size, human_speed, human_time, make_scroll_area, set_accessible


def _layer_headers() -> list[str]:
    return [
        "#",
        i18n.t("det.h.layer"),
        i18n.t("det.h.size"),
        i18n.t("det.h.pieces"),
        i18n.t("det.h.holders"),
        i18n.t("det.h.state"),
    ]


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
        self.tabs.addTab(self.general, i18n.t("det.tab.general"))
        self.tabs.addTab(self.layers, i18n.t("det.tab.layers"))
        self.tabs.addTab(self.files, i18n.t("det.tab.files"))
        self.tabs.addTab(self.peers, i18n.t("det.tab.peers"))
        self.tabs.addTab(self.trackers, i18n.t("det.tab.trackers"))
        self.tabs.addTab(self.speed, i18n.t("det.tab.speed"))
        self.tabs.addTab(self.memory, i18n.t("det.tab.memory"))
        self.tabs.addTab(self.inference, i18n.t("det.tab.inference"))
        self.tabs.addTab(self.clones, i18n.t("det.tab.clones"))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.addWidget(self.tabs)
        self._apply_accessible_names()
        i18n.subscribe(self._retranslate)

    def _apply_accessible_names(self) -> None:
        set_accessible(self.layers, "a11y.details_layers")
        set_accessible(self.files, "a11y.details_files")
        set_accessible(self.peers, "a11y.details_peers")
        set_accessible(self.clones, "a11y.details_clones")

    def _retranslate(self) -> None:
        for widget, key in (
            (self.general, "det.tab.general"),
            (self.layers, "det.tab.layers"),
            (self.files, "det.tab.files"),
            (self.peers, "det.tab.peers"),
            (self.trackers, "det.tab.trackers"),
            (self.speed, "det.tab.speed"),
            (self.memory, "det.tab.memory"),
            (self.inference, "det.tab.inference"),
            (self.clones, "det.tab.clones"),
        ):
            index = self.tabs.indexOf(widget)
            if index >= 0:
                self.tabs.setTabText(index, i18n.t(key))
        self.layers.setHorizontalHeaderLabels(_layer_headers())
        self.clones.setHorizontalHeaderLabels(
            [
                "#",
                i18n.t("det.h.layer"),
                i18n.t("orch.h.clones"),
                "RAM/VRAM",
                i18n.t("orch.h.target"),
                i18n.t("orch.h.demand"),
                i18n.t("orch.h.best_clone"),
                i18n.t("orch.h.cost"),
            ]
        )
        self.files.setHorizontalHeaderLabels(
            [i18n.t("det.fh.file"), i18n.t("det.h.size"), i18n.t("det.fh.priority"), i18n.t("det.fh.readiness")]
        )
        self.peers.setHorizontalHeaderLabels(
            [i18n.t("det.ph.address"), i18n.t("det.ph.client"), "↓", "↑", "Ping", i18n.t("det.ph.layers")]
        )
        self._speed_box.setTitle(i18n.t("det.speed.title"))
        self._lbl_down.setText(i18n.t("det.speed.down"))
        self._lbl_up.setText(i18n.t("det.speed.up"))
        self._memory_box.setTitle(i18n.t("det.memory.title"))
        self._btn_memory_help.setToolTip(i18n.t("det.memory.help_tip"))
        self._lbl_step1.setText(i18n.t("det.memory.step1"))
        self._lbl_step2.setText(i18n.t("det.memory.step2"))
        self._lbl_warning.setText(i18n.t("det.memory.warning"))
        self.route_tree.setHeaderLabels(
            [
                i18n.t("det.route.node"),
                i18n.t("det.route.range"),
                "Ping",
                i18n.t("det.route.type"),
                i18n.t("det.route.cost"),
                i18n.t("det.route.reason"),
            ]
        )
        self._inference_hint.setText(i18n.t("det.inference.hint"))
        self.btn_open_folder.setText(i18n.t("det.open_folder"))
        self.btn_recheck.setText(i18n.t("det.recheck"))
        self.btn_heal.setText(i18n.t("det.heal_button"))
        self._apply_accessible_names()
        if self._entry is not None:
            self.update(self._entry, self._plan)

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
        # UI-04: действия с релизом прямо в деталях.
        actions_row = QHBoxLayout()
        self.btn_open_folder = QPushButton(i18n.t("det.open_folder"))
        self.btn_open_folder.clicked.connect(self._open_folder)
        self.btn_recheck = QPushButton(i18n.t("det.recheck"))
        self.btn_recheck.clicked.connect(self._recheck)
        self.btn_heal = QPushButton(i18n.t("det.heal_button"))
        self.btn_heal.clicked.connect(self._heal)
        actions_row.addWidget(self.btn_open_folder)
        actions_row.addWidget(self.btn_recheck)
        actions_row.addWidget(self.btn_heal)
        actions_row.addStretch(1)
        form.addLayout(actions_row)
        form.addStretch(1)
        return make_scroll_area(w)

    def _layers_tab(self) -> QTableWidget:
        headers = _layer_headers()
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setMinimumHeight(100)
        return table

    def _files_tab(self) -> QTableWidget:
        table = QTableWidget(0, 4)
        table.setHorizontalHeaderLabels(
            [i18n.t("det.fh.file"), i18n.t("det.h.size"), i18n.t("det.fh.priority"), i18n.t("det.fh.readiness")]
        )
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setMinimumHeight(100)
        return table

    def _peers_tab(self) -> QTableWidget:
        table = QTableWidget(0, 6)
        table.setHorizontalHeaderLabels(
            [i18n.t("det.ph.address"), i18n.t("det.ph.client"), "↓", "↑", "Ping", i18n.t("det.ph.layers")]
        )
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setMinimumHeight(100)
        return table

    def _speed_tab(self) -> QWidget:
        w = QWidget()
        box = QGroupBox(i18n.t("det.speed.title"))
        self._speed_box = box
        layout = QVBoxLayout(box)
        self.lbl_speed = QLabel("—")
        self.bar_down = QProgressBar()
        self.bar_up = QProgressBar()
        self.bar_down.setMaximum(100)
        self.bar_up.setMaximum(100)
        self.lbl_limits = QLabel("")
        layout.addWidget(self.lbl_speed)
        self._lbl_down = QLabel(i18n.t("det.speed.down"))
        layout.addWidget(self._lbl_down)
        layout.addWidget(self.bar_down)
        self._lbl_up = QLabel(i18n.t("det.speed.up"))
        layout.addWidget(self._lbl_up)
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
        box = QGroupBox(i18n.t("det.memory.title"))
        self._memory_box = box
        layout = QVBoxLayout(box)

        header = QHBoxLayout()
        self.lbl_memory_summary = QLabel("—")
        self.lbl_memory_summary.setStyleSheet("font-weight: bold;")
        btn_help = QPushButton("?")
        self._btn_memory_help = btn_help
        btn_help.setFixedWidth(30)
        btn_help.setToolTip(i18n.t("det.memory.help_tip"))
        btn_help.clicked.connect(self.show_memory_help)
        header.addWidget(self.lbl_memory_summary, 1)
        header.addWidget(btn_help)
        layout.addLayout(header)

        self._lbl_step1 = QLabel(i18n.t("det.memory.step1"))
        layout.addWidget(self._lbl_step1)
        self.lbl_memory_download = QLabel("—")
        self.lbl_memory_download.setWordWrap(True)
        self.bar_memory_download = QProgressBar()
        self.bar_memory_download.setMaximum(100)
        layout.addWidget(self.lbl_memory_download)
        layout.addWidget(self.bar_memory_download)

        self._lbl_step2 = QLabel(i18n.t("det.memory.step2"))
        layout.addWidget(self._lbl_step2)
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

        warning = QLabel(i18n.t("det.memory.warning"))
        self._lbl_warning = warning
        warning.setObjectName("hint")
        warning.setWordWrap(True)
        layout.addWidget(warning)

        outer.addWidget(box)
        outer.addStretch(1)
        return make_scroll_area(w)

    def show_memory_help(self) -> None:
        from .dialogs import HelpDialog

        HelpDialog(i18n.t("det.memory.help.title"), i18n.t("det.memory.help.body"), self).exec()

    def _inference_tab(self) -> QWidget:
        w = QWidget()
        outer = QVBoxLayout(w)
        self.lbl_plan = QLabel(i18n.t("det.plan_none"))
        self.lbl_plan.setWordWrap(True)
        self.lbl_forward_mode = QLabel("")
        self.lbl_forward_mode.setWordWrap(True)
        self.lbl_forward_mode.setObjectName("hint")
        self.route_tree = QTreeWidget()
        self.route_tree.setHeaderLabels(
            [
                i18n.t("det.route.node"),
                i18n.t("det.route.range"),
                "Ping",
                i18n.t("det.route.type"),
                i18n.t("det.route.cost"),
                i18n.t("det.route.reason"),
            ]
        )
        route_header = self.route_tree.header()
        route_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        route_header.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        for column in range(1, 5):
            route_header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.route_tree.setUniformRowHeights(True)
        self.lbl_perf = QLabel("—")
        self.btn_run = QPushButton(i18n.t("det.run.start"))
        self.btn_run.clicked.connect(self._on_run)
        hint = QLabel(i18n.t("det.inference.hint"))
        self._inference_hint = hint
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
                i18n.t("det.h.layer"),
                i18n.t("orch.h.clones"),
                "RAM/VRAM",
                i18n.t("orch.h.target"),
                i18n.t("orch.h.demand"),
                i18n.t("orch.h.best_clone"),
                i18n.t("orch.h.cost"),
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

    def set_entry(self, entry: TorrentEntry | None) -> None:
        """UI-04: выбор релиза извне (контекст/импорт) с построением плана."""
        plan = None
        if entry is not None:
            try:
                plan = build_plan(entry, self.service.peers_for(entry), self.service.settings)
            except Exception:
                plan = None
        self.update(entry, plan)

    def _open_folder(self) -> None:
        if self._entry is None or not self._entry.path:
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(self._entry.path))

    def _recheck(self) -> None:
        if self._entry is None:
            return
        self._entry.verification = self.service.verify(self._entry.manifest)
        self.update(self._entry, self._plan)

    def _heal(self) -> None:
        if self._entry is None:
            return
        try:
            self.service.heal_incomplete(self._entry.id)
        except Exception as exc:
            notify = getattr(self.window(), "notify_error", None)
            if callable(notify):
                notify(i18n.t("tor.heal_help_title"), str(exc))
            return
        self.update(self._entry, self._plan)

    def update(self, entry: TorrentEntry | None, plan: InferencePlan | None = None) -> None:
        self._entry, self._plan = entry, plan
        if not entry:
            # UI-04: честное пустое состояние вместо устаревших данных.
            self.lbl_name.setText(i18n.t("det.no_selection"))
            self.lbl_status.setText("")
            self.lbl_trust.setText("")
            self.lbl_components.setText("")
            self.lbl_info.setText("")
            self.lbl_path.setText("")
            self.btn_open_folder.setEnabled(False)
            self.btn_recheck.setEnabled(False)
            self.btn_heal.setEnabled(False)
            self.layers.setRowCount(0)
            self.files.setRowCount(0)
            self.peers.setRowCount(0)
            self.clones.setRowCount(0)
            self.trackers.clear()
            self.lbl_plan.setText(i18n.t("det.plan_none"))
            self.btn_run.setEnabled(False)
            return
        self.btn_open_folder.setEnabled(bool(entry.path))
        self.btn_recheck.setEnabled(True)
        self.btn_heal.setEnabled(entry.progress < 0.999)
        m = entry.manifest
        self.lbl_name.setText(m.name)
        pieces_note = ""
        if entry.status in (ModelStatus.PARTIAL, ModelStatus.HEALING):
            ready_pieces = sum(1 for p in entry.pieces if p == PieceStatus.VERIFIED)
            pieces_note = i18n.t("det.pieces_note", ready=ready_pieces, total=len(entry.pieces))
        status_text = i18n.t(f"modelstatus.{entry.status.name.lower()}")
        self.lbl_status.setText(
            i18n.t(
                "det.status_line",
                status=status_text,
                pct=entry.progress * 100,
                pieces=pieces_note,
                ready=entry.layers_ready,
                total=len(m.layers),
                health=entry.health,
            )
        )
        # DIST-08: реальный forward или демо-протокол — видно в табе «Инференс».
        mode = str(getattr(self.service.settings, "inference_mode", "") or "")
        if mode == "distributed":
            probe = getattr(self.service.gateway, "real_forward_probe", None)
            try:
                is_real, why = probe(entry) if probe else (False, i18n.t("det.fd_noprobe"))
            except Exception:
                is_real, why = False, i18n.t("det.fd_probe_error")
            self.lbl_forward_mode.setText(
                i18n.t("det.fd_real") if is_real else i18n.t("det.fd_fallback", why=why)
            )
        elif mode == "demo":
            self.lbl_forward_mode.setText(i18n.t("det.fd_demo"))
        else:
            self.lbl_forward_mode.setText(i18n.t("det.fd_mode", mode=mode or "—"))
        verdict = entry.verification
        trust_text = i18n.t(
            "det.trust",
            label=verdict.label if verdict else "—",
            signer=verdict.signer if verdict else "",
            license=m.license,
        )
        # TRUST-03: журнал решений по лицензии/takedown виден прямо в деталях.
        try:
            decisions = self.service.license_decisions(m)
            parts = [
                f"{item['check']}: "
                + i18n.t("det.decision_allowed" if item["allowed"] else "det.decision_blocked")
                + (f" ({item['reason']})" if item.get("reason") else "")
                for item in decisions
            ]
            trust_text += "\n" + i18n.t("det.license_decisions", text="; ".join(parts))
        except Exception:
            pass
        self.lbl_trust.setText(trust_text)
        self.lbl_trust.setObjectName("good" if verdict and verdict.ok else "bad")
        if m.components:
            parts = [
                f"{item.kind}: {item.name} "
                f"({human_size(item.size)}, {i18n.t('det.files_count', n=item.file_count)})"
                for item in m.components
            ]
            self.lbl_components.setText(i18n.t("det.bundle_prefix") + " · " + " · ".join(parts))
        else:
            self.lbl_components.setText("")
        self.lbl_info.setText(
            i18n.t(
                "det.info",
                size=human_size(m.total_size),
                piece=human_size(m.piece_size),
                seeds=entry.seeds,
                peers=entry.peers,
                eta=human_time(entry.eta),
                ratio=f"{entry.ratio:.2f}",
            )
        )
        self.lbl_path.setText(entry.path)

        # ERR-10: пакетная заливка таблиц без промежуточной перерисовки.
        fill_tables = (self.layers, self.files, self.peers, self.clones)
        for table in fill_tables:
            table.setUpdatesEnabled(False)
        try:
            self._fill_layers(entry)
            self._fill_files(entry)
            self._fill_peers(entry)
            self._fill_clones(entry)
            self._fill_memory(entry)
        finally:
            for table in fill_tables:
                table.setUpdatesEnabled(True)

        self.trackers.clear()
        sources = ([m.magnet] if m.magnet else []) + list(
            self.service.webseeds.urls(m, entry)
        )
        for tracker in dict.fromkeys(sources):
            self.trackers.addItem(tracker)

        self.lbl_speed.setText(
            i18n.t(
                "det.speed_line",
                dl=human_speed(entry.dl_speed),
                ul=human_speed(entry.ul_speed),
                down=human_size(entry.downloaded),
                up=human_size(entry.uploaded),
            )
        )
        self.bar_down.setValue(min(100, int(entry.dl_speed / (50 * 1024 * 1024) * 100)))
        self.bar_up.setValue(min(100, int(entry.ul_speed / (20 * 1024 * 1024) * 100)))
        self.lbl_limits.setText(
            i18n.t(
                "det.limits",
                dl=self.service.settings.download_limit_kbps or "∞",
                ul=self.service.settings.upload_limit_kbps or "∞",
            )
        )

        if plan:
            self.btn_run.setEnabled(plan.ready)
            self.btn_run.setText(i18n.t("det.run.stop") if entry.runtime_loaded else i18n.t("det.run.start"))
            self.lbl_plan.setText(
                i18n.t(
                    "det.plan_line",
                    ready=i18n.t("orch.ready_word") if plan.ready else i18n.t("orch.no").upper(),
                    reason=plan.reason or i18n.t("det.plan_default_reason"),
                    local=len(plan.local_layers),
                    remote=len(plan.remote_layers),
                    cost=f"{plan.total_cost_ms:.1f}",
                    route_reason=plan.route_reason,
                )
            )
            self.route_tree.clear()
            for hop in plan.route:
                item = QTreeWidgetItem(
                    [
                        hop.node,
                        hop.layers,
                        i18n.t("orch.ms", v=f"{hop.latency_ms:.1f}"),
                        i18n.t("det.remote_word") if hop.remote else i18n.t("det.local_word"),
                        i18n.t("orch.ms", v=f"{hop.cost_ms:.1f}"),
                        hop.reason,
                    ]
                )
                item.setForeground(3, QColor("#e0a45e" if hop.remote else "#6cc06c"))
                self.route_tree.addTopLevelItem(item)
            self.lbl_perf.setText(i18n.t("det.perf_hint"))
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
            state = (
                i18n.t("det.state.local")
                if done == total
                else (i18n.t("det.state.downloading") if done else i18n.t("det.state.none"))
            )
            holders = ", ".join(layer.holders[:3]) or (
                "—" if done else i18n.t("det.holders_peers", n=len(entry.peer_list))
            )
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
                i18n.t("orch.ms", v=f"{peer.latency_ms:.1f}"),
                i18n.t(
                    "det.peer_line",
                    layers=len(peer.layers),
                    queue=f"{peer.queue_depth:.0f}",
                    load=f"{peer.load * 100:.0f}",
                    alive=i18n.t("det.alive") if peer.alive else i18n.t("det.unavailable"),
                ),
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
            best = (
                f"{state.best_peer} ({i18n.t('orch.ms', v=f'{state.best_ping_ms:.1f}')})"
                if state.best_peer
                else "—"
            )
            values = [
                str(state.index),
                state.name,
                str(state.clones),
                str(state.memory_clones),
                str(state.target),
                f"{state.demand:.2f}",
                best,
                i18n.t("orch.ms", v=f"{state.best_cost_ms:.1f}"),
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
            i18n.t(
                "det.mem_download",
                local=local,
                total=total,
                bytes=human_size(local_bytes),
                total_size=human_size(entry.manifest.total_size),
                pct=download_pct,
            )
        )

        ram_pct = int(round(warm / local * 100)) if local else 0
        self.bar_memory_ram.setValue(max(0, min(100, ram_pct)))
        self.lbl_memory_ram.setText(
            i18n.t("det.mem_ram", warm=warm, local=local, pct=ram_pct)
            + ("" if entry.runtime_loaded else i18n.t("det.mem_not_started"))
        )
        self.lbl_memory_summary.setText(
            i18n.t("det.mem_summary", local=local, total=total, warm=warm)
        )

        disk_ok = bool(completeness.get("complete")) or (
            total > 0 and local == total
        )
        ram_ok = local > 0 and warm == local
        if disk_ok and ram_ok:
            text = i18n.t("det.mem_ok")
            color = "#6cc06c"
        elif disk_ok:
            text = i18n.t("det.mem_disk_ok")
            color = "#e0a45e"
        else:
            text = i18n.t("det.mem_healing", local=local, total=total)
            color = "#e0a45e"
        self.lbl_memory_status.setText(text)
        self.lbl_memory_status.setStyleSheet(f"font-weight: bold; color: {color};")
