from __future__ import annotations

from PySide6.QtWidgets import (
    QAbstractItemView,
    QGroupBox,
    QHeaderView,
    QLabel,
    QListWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .theme import human_size, human_speed


class OrchestratorView(QWidget):
    """Наблюдение за логическим торрент-слоем: клоны, пинги, маршруты, события."""

    LAYER_HEADERS = [
        "#",
        "Слой",
        "Клоны",
        "RAM/VRAM",
        "Цель",
        "Дефицит",
        "Спрос",
        "Лучший клон",
        "Пинг",
        "Стоимость",
    ]
    PEER_HEADERS = [
        "Адрес",
        "Жив",
        "Ping",
        "Очередь",
        "Загрузка",
        "Полоса",
        "Слои",
        "RAM/VRAM",
        "Репутация",
    ]

    def __init__(self, service) -> None:
        super().__init__()
        self.service = service
        layout = QVBoxLayout(self)
        self.lbl_summary = QLabel("Оркестратор ещё не собрал телеметрию")
        self.lbl_summary.setWordWrap(True)
        self.tabs = QTabWidget()

        self.layers = self._table(self.LAYER_HEADERS, stretch=1)
        self.peers = self._table(self.PEER_HEADERS, stretch=0)
        self.routes = QListWidget()
        self.seeds = QListWidget()
        self.events = QListWidget()
        self.tabs.addTab(self.layers, "Клоны слоёв")
        self.tabs.addTab(self.peers, "Клоны / пинги")
        self.tabs.addTab(self.routes, "Маршруты")
        self.tabs.addTab(self.seeds, "Выбор сидов")
        self.tabs.addTab(self.events, "События")
        layout.addWidget(self.lbl_summary)
        layout.addWidget(self.tabs, 1)

    @staticmethod
    def _table(headers: list[str], *, stretch: int) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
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
        return min(
            entries,
            key=lambda item: (
                item.progress >= 0.999,
                -int(item.priority),
                item.manifest.name.lower(),
            ),
        )

    def refresh(self) -> None:
        entry = self._entry()
        if entry is None:
            self.lbl_summary.setText("Нет релизов для наблюдения")
            return
        try:
            snapshot = self.service.orchestrator_status(entry.id)
        except Exception as exc:
            self.lbl_summary.setText(f"Оркестратор недоступен: {exc}")
            return
        model = snapshot.get("model") or {}
        stats = snapshot.get("stats") or {}
        thresholds = snapshot.get("thresholds") or {}
        node = snapshot.get("node") or {}
        storage = snapshot.get("storage") or {}
        quota = int(storage.get("quota_bytes", 0) or 0)
        used = int(storage.get("used_bytes", 0) or 0)
        disk = (
            f"{human_size(used)} / {human_size(quota)}"
            if quota
            else f"{human_size(used)} · квота не задана"
        )
        self.lbl_summary.setText(
            f"Релиз: {entry.manifest.name} · локально слоёв "
            f"{model.get('layers_local', 0)}/{model.get('layers_total', 0)} · "
            f"тёплых {model.get('layers_warm', 0)} · "
            f"пинги {stats.get('probes', 0)} (сбоев {stats.get('probe_failures', 0)}) · "
            f"маршруты {stats.get('routes', 0)} (перестроений {stats.get('reroutes', 0)}) · "
            f"клонов дотянуто {stats.get('replicated_layers', 0)} · "
            f"узел: очередь {node.get('queue_depth', 0):.0f}, "
            f"загрузка {float(node.get('load', 0.0)) * 100:.0f}%, "
            f"полоса {human_speed(float(node.get('bandwidth_mbps', 0.0)) * 1024 * 1024)} · "
            f"диск {disk} · свободно {human_size(int(storage.get('free_bytes', 0) or 0))}"
        )

        layers = snapshot.get("layers") or []
        self.layers.setRowCount(len(layers))
        for row, layer in enumerate(layers):
            values = [
                str(layer.get("index", "")),
                str(layer.get("name", "")),
                str(layer.get("clones", 0)),
                str(layer.get("memory_clones", 0)),
                str(layer.get("target", 0)),
                str(layer.get("deficit", 0)),
                f"{float(layer.get('demand', 0.0)):.2f}",
                str(layer.get("best_peer", "") or "—"),
                f"{float(layer.get('best_ping_ms', 0.0)):.1f} мс",
                f"{float(layer.get('best_cost_ms', 0.0)):.1f} мс",
            ]
            for column, value in enumerate(values):
                self.layers.setItem(row, column, QTableWidgetItem(value))

        peers = snapshot.get("peers") or []
        self.peers.setRowCount(len(peers))
        for row, peer in enumerate(peers):
            memory = peer.get("memory_layers") or []
            values = [
                str(peer.get("address", "")),
                "да" if peer.get("alive", True) else "нет",
                f"{float(peer.get('latency_ms', 0.0)):.1f} мс",
                f"{float(peer.get('queue_depth', 0.0)):.0f}",
                f"{float(peer.get('load', 0.0)) * 100:.0f}%",
                f"{float(peer.get('bandwidth_mbps', 0.0)):.1f} МБ/с",
                str(len(peer.get("layers") or [])),
                str(len(memory)),
                str(peer.get("reputation", 0)),
            ]
            for column, value in enumerate(values):
                self.peers.setItem(row, column, QTableWidgetItem(value))

        self.routes.clear()
        for route in reversed(snapshot.get("routes") or []):
            self.routes.addItem(
                f"{'готов' if route.get('ready') else 'нет'} · "
                f"пинг {float(route.get('ping_ms', 0.0)):.1f} мс · "
                f"стоимость {float(route.get('cost_ms', 0.0)):.1f} мс · "
                f"{route.get('route_reason', '')} · {route.get('reason', '')}"
            )
            for hop in route.get("hops") or []:
                self.routes.addItem(
                    f"    {hop.get('node', '')} · {hop.get('layers', '')} · "
                    f"{hop.get('reason', '')}"
                )

        self.seeds.clear()
        for seed in reversed(snapshot.get("seeds") or []):
            self.seeds.addItem(
                f"{seed.get('purpose', '')} · слой {seed.get('layer', '')} · "
                f"{seed.get('address', '')} · {seed.get('reason', '')}"
            )

        self.events.clear()
        for event in reversed(snapshot.get("events") or []):
            self.events.addItem(
                f"{event.get('kind', '')}: {event.get('message', '')}"
            )

        hint = (
            f"Порог пинга: {thresholds.get('max_hop_latency_ms', 0)} мс · "
            f"бюджет маршрута: {thresholds.get('route_ping_budget_ms', 0)} мс · "
            f"цель репликации: {thresholds.get('layer_replication_target', 0)}"
        )
        self.layers.setToolTip(hint)
