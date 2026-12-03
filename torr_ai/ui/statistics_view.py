from __future__ import annotations

from PySide6.QtWidgets import (
    QAbstractItemView,
    QGroupBox,
    QHeaderView,
    QLabel,
    QProgressBar,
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
        self.lbl_total.setWordWrap(True)
        self.lbl_swarm.setWordWrap(True)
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
        blayout.addWidget(self.lbl_total)
        blayout.addWidget(self.lbl_swarm)
        blayout.addWidget(self.bar)
        layout.addWidget(box)
        layout.addWidget(self.table, 1)

    def refresh(self) -> None:
        entries = self.service.entries
        down = sum(e.downloaded for e in entries)
        up = sum(e.uploaded for e in entries)
        dl = sum(e.dl_speed for e in entries)
        ul = sum(e.ul_speed for e in entries)
        completed = sum(1 for e in entries if e.progress >= 0.999)
        self.lbl_total.setText(
            f"Релизов: {len(entries)} · завершено: {completed} · "
            f"скачано: {human_size(down)} · отдано: {human_size(up)} · ratio: {up / max(down, 1):.2f}"
        )
        self.lbl_swarm.setText(f"Суммарно ↓ {human_speed(dl)} · ↑ {human_speed(ul)} · свободно {human_size(self.service.storage.free_bytes())}")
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
