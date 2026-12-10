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

from . import i18n
from .theme import human_size, human_speed, human_time, set_accessible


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
        self.table.setHorizontalHeaderLabels(self._headers())
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setStretchLastSection(True)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        box = QGroupBox(i18n.t("stats.summary"))
        self._box = box
        blayout = QVBoxLayout(box)
        head = QHBoxLayout()
        self.lbl_head = QLabel(i18n.t("stats.total_head"))
        head.addWidget(self.lbl_head, 1)
        btn_help = QPushButton("?")
        self.btn_help = btn_help
        btn_help.setFixedWidth(30)
        btn_help.setToolTip(i18n.t("stats.help_tip"))
        btn_help.clicked.connect(self.show_help)
        head.addWidget(btn_help)
        blayout.addLayout(head)
        blayout.addWidget(self.lbl_total)
        blayout.addWidget(self.lbl_swarm)
        blayout.addWidget(self.lbl_network)
        blayout.addWidget(self.bar)
        layout.addWidget(box)
        layout.addWidget(self.table, 1)
        # UI-12: экспорт статистики в CSV.
        self.btn_export_csv = QPushButton(i18n.t("stats.export_csv"))
        self.btn_export_csv.clicked.connect(self._export_csv)
        layout.addWidget(self.btn_export_csv)
        set_accessible(self.table, "a11y.stats_table")
        i18n.subscribe(self._retranslate)

    @staticmethod
    def _headers() -> list[str]:
        return [
            i18n.t("stats.col.release"),
            i18n.t("stats.col.downloaded"),
            i18n.t("stats.col.uploaded"),
            "Ratio",
            i18n.t("stats.col.speed"),
        ]

    def _export_csv(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        path, _ = QFileDialog.getSaveFileName(
            self, i18n.t("stats.export_csv"), "torrai-stats.csv", "CSV (*.csv)"
        )
        if not path:
            return
        try:
            from pathlib import Path

            Path(path).write_text(self.export_csv_text(), encoding="utf-8-sig")
        except OSError as exc:
            notify = getattr(self.window(), "notify_error", None)
            if callable(notify):
                notify(i18n.t("stats.export_csv"), str(exc))
            return
        notify = getattr(self.window(), "notify", None)
        if callable(notify):
            notify(i18n.t("stats.export_csv"), path, kind="success")

    def export_csv_text(self) -> str:
        """UI-12: CSV по релизам (те же числа, что в таблице)."""
        import csv
        import io

        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(self._headers())
        for entry in self.service.entries:
            writer.writerow(
                [
                    entry.manifest.name,
                    entry.downloaded,
                    entry.uploaded,
                    f"{entry.ratio:.2f}",
                    f"{entry.dl_speed}/{entry.ul_speed}",
                ]
            )
        return buffer.getvalue()

    def _retranslate(self) -> None:
        set_accessible(self.table, "a11y.stats_table")
        self.btn_export_csv.setText(i18n.t("stats.export_csv"))
        self.table.setHorizontalHeaderLabels(self._headers())
        self._box.setTitle(i18n.t("stats.summary"))
        self.lbl_head.setText(i18n.t("stats.total_head"))
        self.btn_help.setToolTip(i18n.t("stats.help_tip"))
        self.refresh()

    def show_help(self) -> None:
        from .dialogs import HelpDialog

        HelpDialog(i18n.t("stats.help.title"), i18n.t("stats.help.body"), self).exec()

    def refresh(self) -> None:
        entries = self.service.entries
        down = sum(e.downloaded for e in entries)
        up = sum(e.uploaded for e in entries)
        dl = sum(e.dl_speed for e in entries)
        ul = sum(e.ul_speed for e in entries)
        completed = sum(1 for e in entries if e.progress >= 0.999)
        tokens = self.service.token_counters()
        self.lbl_total.setText(
            i18n.t(
                "stats.total",
                n=len(entries),
                done=completed,
                down=human_size(down),
                up=human_size(up),
                ratio=f"{up / max(down, 1):.2f}",
            )
        )
        self.lbl_swarm.setText(
            i18n.t(
                "stats.swarm",
                dl=human_speed(dl),
                ul=human_speed(ul),
                free=human_size(self.service.storage.free_bytes()),
            )
        )
        self.lbl_network.setText(
            i18n.t(
                "stats.network",
                mode=self.service.network_mode,
                req=tokens["requested"],
                served=tokens["served"],
            )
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
