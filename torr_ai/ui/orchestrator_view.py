from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import i18n
from .theme import human_size, human_speed, set_accessible


class NumericItem(QTableWidgetItem):
    """Ячейка таблицы с числовым значением для правильной сортировки."""

    def __init__(self, text: str, value: float) -> None:
        super().__init__(text)
        self._value = float(value)

    def __lt__(self, other) -> bool:  # noqa: D105
        if isinstance(other, NumericItem):
            return self._value < other._value
        return super().__lt__(other)


class OrchestratorView(QWidget):
    """Наблюдение за логическим торрент-слоем: клоны, пинги, маршруты, события."""

    @staticmethod
    def _layer_headers() -> list[str]:
        return [
            "#",
            i18n.t("orch.h.layer"),
            i18n.t("orch.h.clones"),
            "RAM/VRAM",
            i18n.t("orch.h.target"),
            i18n.t("orch.h.deficit"),
            i18n.t("orch.h.demand"),
            i18n.t("orch.h.load"),
            i18n.t("orch.h.best_clone"),
            i18n.t("orch.h.ping"),
            i18n.t("orch.h.cost"),
        ]

    @staticmethod
    def _peer_headers() -> list[str]:
        return [
            i18n.t("orch.h.address"),
            i18n.t("orch.h.alive"),
            "Ping",
            i18n.t("orch.h.queue"),
            i18n.t("orch.h.load"),
            i18n.t("orch.h.bandwidth"),
            i18n.t("orch.h.layers"),
            "RAM/VRAM",
            i18n.t("orch.h.model"),
            i18n.t("orch.h.reputation"),
        ]

    def __init__(self, service) -> None:
        super().__init__()
        self.service = service
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.lbl_summary = QLabel(i18n.t("orch.initial"))
        self.lbl_summary.setWordWrap(True)
        top.addWidget(self.lbl_summary, 1)
        btn_help = QPushButton("?")
        self.btn_help = btn_help
        btn_help.setFixedWidth(30)
        btn_help.setToolTip(i18n.t("orch.help_tip"))
        btn_help.clicked.connect(self.show_help)
        top.addWidget(btn_help)
        btn_heal = QPushButton(i18n.t("torrents.heal"))
        self.btn_heal = btn_heal
        btn_heal.clicked.connect(self.show_incomplete)
        top.addWidget(btn_heal)
        layout.addLayout(top)
        self.tabs = QTabWidget()

        self.layers = self._table(self._layer_headers(), stretch=1)
        self.peers = self._table(self._peer_headers(), stretch=0)
        self.routes = QListWidget()
        self.seeds = QListWidget()
        self.events = QListWidget()
        self.tabs.addTab(self.layers, i18n.t("orch.tab.layers"))
        self.tabs.addTab(self.peers, i18n.t("orch.tab.peers"))
        self.tabs.addTab(self.routes, i18n.t("orch.tab.routes"))
        self.tabs.addTab(self.seeds, i18n.t("orch.tab.seeds"))
        self.tabs.addTab(self.events, i18n.t("orch.tab.events"))
        layout.addWidget(self.tabs, 1)
        self._apply_accessible_names()
        i18n.subscribe(self._retranslate)

    def _apply_accessible_names(self) -> None:
        set_accessible(self.layers, "a11y.orch_layers")
        set_accessible(self.peers, "a11y.orch_peers")

    def _retranslate(self) -> None:
        self._apply_accessible_names()
        self.btn_help.setToolTip(i18n.t("orch.help_tip"))
        self.btn_heal.setText(i18n.t("torrents.heal"))
        self.layers.setHorizontalHeaderLabels(self._layer_headers())
        self.peers.setHorizontalHeaderLabels(self._peer_headers())
        for widget, key in (
            (self.layers, "orch.tab.layers"),
            (self.peers, "orch.tab.peers"),
            (self.routes, "orch.tab.routes"),
            (self.seeds, "orch.tab.seeds"),
            (self.events, "orch.tab.events"),
        ):
            index = self.tabs.indexOf(widget)
            if index >= 0:
                self.tabs.setTabText(index, i18n.t(key))
        self.refresh()

    @staticmethod
    def _table(headers: list[str], *, stretch: int) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSortingEnabled(True)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(
            stretch, QHeaderView.ResizeMode.Stretch
        )
        table.setHorizontalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel
        )
        table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        return table

    def _entry(self):
        entries = self.service.entries
        if not entries:
            return None
        selected = str(getattr(self.service, "selected_release_id", "") or "")
        if selected:
            for entry in entries:
                if entry.id == selected:
                    return entry
        return min(
            entries,
            key=lambda item: (
                item.progress >= 0.999,
                -int(item.priority),
                item.manifest.name.lower(),
            ),
        )

    def show_help(self) -> None:
        QMessageBox.information(self, i18n.t("orch.help.title"), i18n.t("orch.help.body"))

    def show_incomplete(self) -> None:
        from .dialogs import IncompleteModelsDialog

        dialog = IncompleteModelsDialog(self.service, self)
        dialog.exec()

    def refresh(self) -> None:
        entry = self._entry()
        if entry is None:
            self.lbl_summary.setText(i18n.t("orch.no_releases"))
            return
        try:
            snapshot = self.service.orchestrator_status(entry.id)
        except Exception as exc:
            self.lbl_summary.setText(i18n.t("orch.unavailable", exc=exc))
            return
        model = snapshot.get("model") or {}
        stats = snapshot.get("stats") or {}
        thresholds = snapshot.get("thresholds") or {}
        node = snapshot.get("node") or {}
        storage = snapshot.get("storage") or {}
        tokens = snapshot.get("tokens") or {}
        network = snapshot.get("network") or {}
        quota = int(storage.get("quota_bytes", 0) or 0)
        used = int(storage.get("used_bytes", 0) or 0)
        disk = (
            f"{human_size(used)} / {human_size(quota)}"
            if quota
            else i18n.t("orch.disk_no_quota", used=human_size(used))
        )
        self.lbl_summary.setText(
            i18n.t(
                "orch.summary",
                name=entry.manifest.name,
                local=model.get("layers_local", 0),
                total=model.get("layers_total", 0),
                warm=model.get("layers_warm", 0),
                mode=network.get("mode", "LAN + Интернет"),
                probes=stats.get("probes", 0),
                failures=stats.get("probe_failures", 0),
                routes=stats.get("routes", 0),
                reroutes=stats.get("reroutes", 0),
                replicated=stats.get("replicated_layers", 0),
                req=tokens.get("requested", 0),
                served=tokens.get("served", 0),
                queue=f"{float(node.get('queue_depth', 0)):.0f}",
                load=f"{float(node.get('load', 0.0)) * 100:.0f}",
                bandwidth=human_speed(float(node.get("bandwidth_mbps", 0.0)) * 1_000_000 / 8),
                disk=disk,
                free=human_size(int(storage.get("free_bytes", 0) or 0)),
            )
        )

        layers = snapshot.get("layers") or []
        self.layers.setSortingEnabled(False)
        self.layers.setRowCount(len(layers))
        for row, layer in enumerate(layers):
            values = [
                (str(layer.get("index", "")), float(layer.get("index", 0))),
                (str(layer.get("name", "")), 0.0),
                (str(layer.get("clones", 0)), float(layer.get("clones", 0))),
                (str(layer.get("memory_clones", 0)), float(layer.get("memory_clones", 0))),
                (str(layer.get("target", 0)), float(layer.get("target", 0))),
                (str(layer.get("deficit", 0)), float(layer.get("deficit", 0))),
                (f"{float(layer.get('demand', 0.0)):.2f}", float(layer.get("demand", 0.0))),
                (f"{float(layer.get('load', 0.0)) * 100:.0f}%", float(layer.get("load", 0.0))),
                (str(layer.get("best_peer", "") or "—"), 0.0),
                (i18n.t("orch.ms", v=f"{float(layer.get('best_ping_ms', 0.0)):.1f}"), float(layer.get("best_ping_ms", 0.0))),
                (i18n.t("orch.ms", v=f"{float(layer.get('best_cost_ms', 0.0)):.1f}"), float(layer.get("best_cost_ms", 0.0))),
            ]
            for column, (value, sort_value) in enumerate(values):
                item = NumericItem(value, sort_value)
                if column == 5 and float(layer.get("deficit", 0)) > 0:
                    item.setForeground(QColor("#e0a45e"))
                if column == 7 and layer.get("hot"):
                    reason = i18n.t(
                        "orch.hot_demand_load" if layer.get("overloaded") else "orch.hot_demand"
                    )
                    item.setToolTip(i18n.t("orch.hot_tip", reason=reason))
                self.layers.setItem(row, column, item)
        self.layers.setSortingEnabled(True)

        peers = snapshot.get("peers") or []
        self.peers.setSortingEnabled(False)
        self.peers.setRowCount(len(peers))
        for row, peer in enumerate(peers):
            memory = peer.get("memory_layers") or []
            shares = peer.get("release_shares") or {}
            share = float(shares.get(entry.id, 0.0) or 0.0)
            values = [
                (str(peer.get("address", "")), 0.0),
                (i18n.t("orch.yes") if peer.get("alive", True) else i18n.t("orch.no"), 1.0 if peer.get("alive", True) else 0.0),
                (i18n.t("orch.ms", v=f"{float(peer.get('latency_ms', 0.0)):.1f}"), float(peer.get("latency_ms", 0.0))),
                (f"{float(peer.get('queue_depth', 0.0)):.0f}", float(peer.get("queue_depth", 0.0))),
                (f"{float(peer.get('load', 0.0)) * 100:.0f}%", float(peer.get("load", 0.0))),
                (f"{float(peer.get('bandwidth_mbps', 0.0)):.1f} {i18n.t('orch.mbps')}", float(peer.get("bandwidth_mbps", 0.0))),
                (str(len(peer.get("layers") or [])), float(len(peer.get("layers") or []))),
                (str(len(memory)), float(len(memory))),
                (f"{share * 100:.0f}%", share),
                (str(peer.get("reputation", 0)), float(peer.get("reputation", 0))),
            ]
            for column, (value, sort_value) in enumerate(values):
                item = NumericItem(value, sort_value)
                if column in (5, 8) and isinstance(peer.get("release_shares"), dict):
                    item.setToolTip(i18n.t("orch.peer_share", pct=f"{share * 100:.1f}"))
                self.peers.setItem(row, column, item)
        self.peers.setSortingEnabled(True)

        self.routes.clear()
        for route in reversed(snapshot.get("routes") or []):
            self.routes.addItem(
                i18n.t(
                    "orch.route_line",
                    ready=i18n.t("orch.ready_word") if route.get("ready") else i18n.t("orch.no"),
                    ping=i18n.t("orch.ms", v=f"{float(route.get('ping_ms', 0.0)):.1f}"),
                    cost=i18n.t("orch.ms", v=f"{float(route.get('cost_ms', 0.0)):.1f}"),
                    reason=route.get("route_reason", ""),
                    why=route.get("reason", ""),
                )
            )
            for hop in route.get("hops") or []:
                self.routes.addItem(
                    f"    {hop.get('node', '')} · {hop.get('layers', '')} · "
                    f"{hop.get('reason', '')}"
                )

        self.seeds.clear()
        for seed in reversed(snapshot.get("seeds") or []):
            self.seeds.addItem(
                i18n.t(
                    "orch.seed_line",
                    purpose=seed.get("purpose", ""),
                    layer=seed.get("layer", ""),
                    address=seed.get("address", ""),
                    reason=seed.get("reason", ""),
                )
            )

        self.events.clear()
        for event in reversed(snapshot.get("events") or []):
            self.events.addItem(
                f"{event.get('kind', '')}: {event.get('message', '')}"
            )

        hint = i18n.t(
            "orch.thresholds",
            ping=thresholds.get("max_hop_latency_ms", 0),
            budget=thresholds.get("route_ping_budget_ms", 0),
            target=thresholds.get("layer_replication_target", 0),
        )
        self.layers.setToolTip(hint)
