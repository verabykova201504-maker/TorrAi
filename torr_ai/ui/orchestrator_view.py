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

from .theme import human_size, human_speed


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

    LAYER_HEADERS = [
        "#",
        "Слой",
        "Клоны",
        "RAM/VRAM",
        "Цель",
        "Дефицит",
        "Спрос",
        "Нагрузка",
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
        "Модель",
        "Репутация",
    ]

    def __init__(self, service) -> None:
        super().__init__()
        self.service = service
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.lbl_summary = QLabel("Оркестратор ещё не собрал телеметрию")
        self.lbl_summary.setWordWrap(True)
        top.addWidget(self.lbl_summary, 1)
        btn_help = QPushButton("?")
        btn_help.setFixedWidth(30)
        btn_help.setToolTip("Как читать клоны, пинги и маршрут")
        btn_help.clicked.connect(self.show_help)
        top.addWidget(btn_help)
        btn_heal = QPushButton("🩹 Докачка")
        btn_heal.clicked.connect(self.show_incomplete)
        top.addWidget(btn_heal)
        layout.addLayout(top)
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
        layout.addWidget(self.tabs, 1)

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
        QMessageBox.information(
            self,
            "Оркестратор: как это работает",
            "Клон — копия слоя модели на другом узле. «Клоны» — сколько живых "
            "копий найдено, «Цель» — сколько нужно для устойчивости, "
            "«Дефицит» — сколько копий не хватает.\n\n"
            "«Спрос» растёт, когда маршрут генерации использует удалённый слой; "
            "горячие слои реплицируются раньше. «Нагрузка» — средняя занятость "
            "держателей: перегруженный узел получает штраф.\n\n"
            "Маршрут строится по пингу, очереди, загрузке, полосе, доле готовой "
            "модели и памяти (RAM/VRAM быстрее диска). Если узел исчезает или "
            "пинг превышает порог, маршрут перестраивается автоматически (R16).",
        )

    def show_incomplete(self) -> None:
        from .dialogs import IncompleteModelsDialog

        dialog = IncompleteModelsDialog(self.service, self)
        dialog.exec()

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
        tokens = snapshot.get("tokens") or {}
        network = snapshot.get("network") or {}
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
            f"сеть: {network.get('mode', 'LAN + Интернет')} · "
            f"пинги {stats.get('probes', 0)} (сбоев {stats.get('probe_failures', 0)}) · "
            f"маршруты {stats.get('routes', 0)} (перестроений {stats.get('reroutes', 0)}) · "
            f"клонов дотянуто {stats.get('replicated_layers', 0)} · "
            f"токены ↓{tokens.get('requested', 0)} ↑{tokens.get('served', 0)} · "
            f"узел: очередь {float(node.get('queue_depth', 0)):.0f}, "
            f"загрузка {float(node.get('load', 0.0)) * 100:.0f}%, "
            f"полоса {human_speed(float(node.get('bandwidth_mbps', 0.0)) * 1_000_000 / 8)} · "
            f"диск {disk} · свободно {human_size(int(storage.get('free_bytes', 0) or 0))}"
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
                (f"{float(layer.get('best_ping_ms', 0.0)):.1f} мс", float(layer.get("best_ping_ms", 0.0))),
                (f"{float(layer.get('best_cost_ms', 0.0)):.1f} мс", float(layer.get("best_cost_ms", 0.0))),
            ]
            for column, (value, sort_value) in enumerate(values):
                item = NumericItem(value, sort_value)
                if column == 5 and float(layer.get("deficit", 0)) > 0:
                    item.setForeground(QColor("#e0a45e"))
                if column == 7 and layer.get("hot"):
                    reason = (
                        "спрос и нагрузка выше порогов"
                        if layer.get("overloaded")
                        else "спрос выше порога"
                    )
                    item.setToolTip(f"Горячий слой: {reason} репликации")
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
                ("да" if peer.get("alive", True) else "нет", 1.0 if peer.get("alive", True) else 0.0),
                (f"{float(peer.get('latency_ms', 0.0)):.1f} мс", float(peer.get("latency_ms", 0.0))),
                (f"{float(peer.get('queue_depth', 0.0)):.0f}", float(peer.get("queue_depth", 0.0))),
                (f"{float(peer.get('load', 0.0)) * 100:.0f}%", float(peer.get("load", 0.0))),
                (f"{float(peer.get('bandwidth_mbps', 0.0)):.1f} Мбит/с", float(peer.get("bandwidth_mbps", 0.0))),
                (str(len(peer.get("layers") or [])), float(len(peer.get("layers") or []))),
                (str(len(memory)), float(len(memory))),
                (f"{share * 100:.0f}%", share),
                (str(peer.get("reputation", 0)), float(peer.get("reputation", 0))),
            ]
            for column, (value, sort_value) in enumerate(values):
                item = NumericItem(value, sort_value)
                if column in (5, 8) and isinstance(peer.get("release_shares"), dict):
                    item.setToolTip(
                        f"Готовность выбранной модели на пире: {share * 100:.1f}%"
                    )
                self.peers.setItem(row, column, item)
        self.peers.setSortingEnabled(True)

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
