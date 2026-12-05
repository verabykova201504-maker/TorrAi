from __future__ import annotations

from PySide6.QtWidgets import (
    QAbstractItemView,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .theme import human_size, human_speed, human_time


class StatisticsView(QWidget):
    def __init__(self, service) -> None:
        super().__init__()
        self.service = service
        layout = QVBoxLayout(self)
        self.lbl_total = QLabel("—")
        self.lbl_swarm = QLabel("—")
        self.lbl_network = QLabel("—")
        self.lbl_total.setWordWrap(True)
        self.lbl_swarm.setWordWrap(True)
        self.lbl_network.setWordWrap(True)
        self.bar = QProgressBar()
        self.bar.setMaximum(100)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Релиз", "Скачано", "Отдано", "Ratio", "Скорость"])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setStretchLastSection(True)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        box = QGroupBox("Сводка")
        blayout = QVBoxLayout(box)
        head = QHBoxLayout()
        head.addWidget(QLabel("Общий обмен и токены"), 1)
        btn_help = QPushButton("?")
        btn_help.setFixedWidth(30)
        btn_help.setToolTip("Что значат счётчики токенов и сети")
        btn_help.clicked.connect(self.show_help)
        head.addWidget(btn_help)
        blayout.addLayout(head)
        blayout.addWidget(self.lbl_total)
        blayout.addWidget(self.lbl_swarm)
        blayout.addWidget(self.lbl_network)
        blayout.addWidget(self.bar)
        layout.addWidget(box)
        layout.addWidget(self.table, 1)

    def show_help(self) -> None:
        from .dialogs import HelpDialog

        HelpDialog(
            "Статистика: токены и сеть",
            "<b>Запрошено из сети (токенов)</b><br>"
            "Сколько раз ваш компьютер обратился к удалённым слоям модели. "
            "Каждый такой запрос — это один токен, обработанный на чужом узле.<br><br>"
            "<b>Отдано в сеть (токенов)</b><br>"
            "Сколько запросов обслужил ваш узел для других участников. "
            "Раздача повышает репутацию и кредиты сидинга (R12/R31).<br><br>"
            "<b>Режим сети</b><br>"
            "LAN и Интернет (DHT, пиры, web-seeds) работают вместе. TorrAi сам "
            "выбирает доступный источник и перестраивает маршрут без ручного "
            "переключения режимов.<br><br>"
            "<b>Скачано / Отдано</b><br>"
            "Это объём данных по релизам. Ratio — отношение отданного к "
            "скачанному; учитывается в репутации и кредитах.",
            self,
        ).exec()

    def refresh(self) -> None:
        entries = self.service.entries
        down = sum(e.downloaded for e in entries)
        up = sum(e.uploaded for e in entries)
        dl = sum(e.dl_speed for e in entries)
        ul = sum(e.ul_speed for e in entries)
        completed = sum(1 for e in entries if e.progress >= 0.999)
        tokens = self.service.token_counters()
        self.lbl_total.setText(
            f"Релизов: {len(entries)} · завершено: {completed} · "
            f"скачано: {human_size(down)} · отдано: {human_size(up)} · ratio: {up / max(down, 1):.2f}"
        )
        self.lbl_swarm.setText(f"Суммарно ↓ {human_speed(dl)} · ↑ {human_speed(ul)} · свободно {human_size(self.service.storage.free_bytes())}")
        self.lbl_network.setText(
            f"Сеть: {self.service.network_mode} · "
            f"запрошено из сети (токенов): {tokens['requested']} · "
            f"отдано в сеть (токенов): {tokens['served']}"
        )

        self.bar.setValue(min(100, int(dl / (50 * 1024 * 1024) * 100)))
        self.table.setRowCount(len(entries))
        for row, entry in enumerate(entries):
            values = [
                entry.manifest.name,
                human_size(entry.downloaded),
                human_size(entry.uploaded),
                f"{entry.ratio:.2f}",
                f"↓ {human_speed(entry.dl_speed)} · ↑ {human_speed(entry.ul_speed)}",
            ]
            for col, value in enumerate(values):
                self.table.setItem(row, col, QTableWidgetItem(value))
