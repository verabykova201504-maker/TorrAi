from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressDialog,
    QSplitter,
    QTableView,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from ..core.models import TorrentEntry
from ..inference.planner import build_plan
from .details_panel import DetailsPanel
from .dialogs import (
    AddTorrentDialog,
    BundleDialog,
    ConsentDialog,
    ImportModelUrlDialog,
    ImportWizardDialog,
    IncompleteModelsDialog,
    _LocalImportWorker,
)
from . import i18n
from .theme import human_size, human_speed, human_time

# UI-01: ключи словаря вместо литералов — заголовки следуют языку.
COLUMNS = [
    "tor.col.name", "tor.col.size", "tor.col.readiness", "tor.col.layers",
    "tor.col.down", "tor.col.up", "tor.col.seeds_peers", "tor.col.eta",
    "tor.col.priority", "tor.col.status", "tor.col.health", "tor.col.hash",
    "tor.col.license",
]


class TorrentTableModel(QAbstractTableModel):
    def __init__(self, entries_provider, priority_setter=None) -> None:
        super().__init__()
        self.entries_provider = entries_provider
        self.priority_setter = priority_setter

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.entries_provider())

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(COLUMNS)

    def flags(self, index: QModelIndex):
        base = super().flags(index)
        if index.isValid() and index.column() == 8:
            base |= Qt.ItemFlag.ItemIsEditable
        return base

    def setData(self, index: QModelIndex, value, role=Qt.ItemDataRole.EditRole) -> bool:
        if (
            role != Qt.ItemDataRole.EditRole
            or not index.isValid()
            or index.column() != 8
        ):
            return False
        entry = self.entry_at(index.row())
        if not entry:
            return False
        try:
            priority = max(0, min(9, int(value)))
        except (TypeError, ValueError):
            return False
        if self.priority_setter is not None:
            self.priority_setter(entry, priority)
        else:
            entry.priority = priority
        self.dataChanged.emit(
            index, index, [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole]
        )
        return True

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            return i18n.t(COLUMNS[section]) if section < len(COLUMNS) else None
        return section + 1

    def entry_at(self, row: int) -> TorrentEntry | None:
        entries = self.entries_provider()
        return entries[row] if 0 <= row < len(entries) else None

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        entry = self.entry_at(index.row())
        if not entry:
            return None
        m = entry.manifest
        if role == Qt.ItemDataRole.DisplayRole:
            values = [
                m.name,
                human_size(m.total_size),
                f"{entry.progress * 100:.1f}%",
                f"{entry.layers_ready}/{len(m.layers)}",
                human_speed(entry.dl_speed),
                human_speed(entry.ul_speed),
                f"{entry.seeds}/{entry.peers}",
                human_time(entry.eta),
                str(entry.priority),
                i18n.t(f"modelstatus.{entry.status.name.lower()}"),
                entry.health,
                m.infohash[:12],
                m.license,
            ]
            return values[index.column()] if index.column() < len(values) else None
        if role == Qt.ItemDataRole.ToolTipRole and index.column() == 8:
            return i18n.t("tor.priority_tip")
        if role == Qt.ItemDataRole.ForegroundRole:
            from PySide6.QtGui import QColor

            if index.column() == 9:
                return QColor("#6cc06c" if entry.progress >= 1 else "#e0a45e")
            if index.column() == 10:
                return QColor("#6cc06c" if entry.seeds >= 5 else "#e0a45e" if entry.seeds >= 2 else "#e07a7a")
        if role == Qt.ItemDataRole.TextAlignmentRole and index.column() in (1, 2, 3, 4, 5, 6, 7, 8):
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        return None

    def refresh(self) -> None:
        self.layoutChanged.emit()


class TorrentsView(QWidget):
    open_chat_requested = Signal(str)

    def __init__(self, service) -> None:
        super().__init__()
        self.service = service
        self._ready_notified: set[str] = set()
        self._ready_seen: set[str] = set()
        self.model = TorrentTableModel(
            lambda: service.entries,
            lambda entry, value: service.set_torrent_priority(entry.id, value),
        )
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, len(COLUMNS)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setMinimumHeight(120)
        self.table.verticalHeader().setVisible(False)
        self.table.clicked.connect(self._on_select)
        self.table.doubleClicked.connect(self._on_double_click)
        self.details = DetailsPanel(service)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(self.details)
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        self.details.setMinimumHeight(160)

        self.toolbar = QToolBar(i18n.t("tab.torrents"))
        # UI-01: тексты действий — через словарь i18n, смена языка без перезапуска.
        from . import i18n as _i18n

        self._toolbar_actions: dict[str, object] = {}

        def _add_action(key: str, handler) -> None:
            action = self.toolbar.addAction(_i18n.t(key), handler)
            self._toolbar_actions[key] = action

        _add_action("torrents.add", self.import_wizard)
        _add_action("torrents.by_link", self.import_from_url)
        _add_action("torrents.bundle", self.pack_bundle)
        _add_action("torrents.demo", self.add_demo)
        self.toolbar.addSeparator()
        _add_action("torrents.start", self.resume)
        _add_action("torrents.pause", self.pause)
        _add_action("torrents.run_stop", self.toggle_runtime)
        self.toolbar.addSeparator()
        _add_action("torrents.verify", self.reverify)
        _add_action("torrents.webseed", self.download_webseed)
        _add_action("torrents.dht", self.download_dht)
        _add_action("torrents.heal", self.show_incomplete)
        _add_action("torrents.help", self.help_incomplete)
        _add_action("torrents.seed_cache", self.seed_from_cache)
        _add_action("torrents.publish", self.publish)
        _add_action("torrents.chat", self._open_chat)
        _add_action("torrents.remove", self.remove)

        def _retranslate_toolbar() -> None:
            for key, action in self._toolbar_actions.items():
                action.setText(_i18n.t(key))  # type: ignore[attr-defined]

        self._retranslate_toolbar = _retranslate_toolbar
        _i18n.subscribe(_retranslate_toolbar)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.toolbar)
        layout.addWidget(splitter)
        self._selected: str | None = None
        self.refresh()

    @property
    def selected(self) -> TorrentEntry | None:
        if self._selected:
            return self.service.entry(self._selected)
        return None

    def refresh(self) -> None:
        try:
            self.service.poll_waiting_partials()
        except Exception:
            pass
        self.model.refresh()
        entry = self.selected
        if entry is None and self.service.entries:
            entry = self.service.entries[0]
            self._selected = entry.id
        if entry:
            # «Оркестратор» и «Чат» смотрят на выбранный релиз, а не на случайный.
            self.service.set_selected_release(entry.id)
            plan = build_plan(entry, self.service.peers_for(entry), self.service.settings)
            self.details.update(entry, plan)
        self._notify_ready_transitions()

    def _notify_ready_transitions(self) -> None:
        ready_now: set[str] = set()
        for item in self.service.entries:
            is_ready = item.progress >= 1.0 and item.verification is not None and item.verification.ok
            if is_ready:
                ready_now.add(item.id)
        # Первый проход: запоминаем уже готовые релизы, чтобы не открывать чат при старте.
        if not self._ready_seen:
            self._ready_seen = set(ready_now)
            self._ready_notified = set(ready_now)
            return
        for item in self.service.entries:
            if item.id not in ready_now or item.id in self._ready_notified:
                continue
            if item.id in self._ready_seen:
                continue
            self._ready_notified.add(item.id)
            self._ready_seen.add(item.id)
            self._selected = item.id
            self.service.set_selected_release(item.id)
            answer = QMessageBox.question(
                self,
                i18n.t("tor.model_ready_title"),
                i18n.t("tor.release_ready_question", name=item.manifest.name),
            )
            if answer == QMessageBox.StandardButton.Yes:
                self.open_chat_requested.emit(item.id)
            break
        self._ready_seen.update(ready_now)

    def _on_select(self, index: QModelIndex) -> None:
        entry = self.model.entry_at(index.row())
        self._selected = entry.id if entry else None
        if entry:
            self.service.set_selected_release(entry.id)
        self.refresh()

    def _on_double_click(self, index: QModelIndex) -> None:
        if index.column() == 8:
            return
        self._open_chat()

    def selected_id(self) -> str | None:
        if self._selected:
            return self._selected
        entries = self.service.entries
        return entries[0].id if entries else None

    def add_torrent(self) -> None:
        dialog = AddTorrentDialog(self)
        if dialog.exec():
            try:
                manifest = dialog.manifest()
                from ..trust.signing import sign_manifest

                manifest = sign_manifest(manifest, self.service.signer)
                self.service.add_torrent(manifest, torrent_bytes=dialog.torrent_data)
            except Exception as exc:
                QMessageBox.warning(self, i18n.t("tor.error_title"), str(exc))
        self.refresh()

    def _notify_error(self, title: str, text: str) -> None:
        """UI-11: ошибка тостом окна, если доступно; иначе классический диалог."""
        window = self.window()
        notify = getattr(window, "notify_error", None)
        if callable(notify):
            notify(title, text)
        else:
            QMessageBox.warning(self, title, text)

    def _notify_success(self, title: str, text: str) -> None:
        window = self.window()
        notify = getattr(window, "notify", None)
        if callable(notify):
            notify(title, text, kind="success")
        else:
            QMessageBox.information(self, title, text)

    def _select_and_offer_chat(self, entry) -> None:
        self._selected = entry.id
        self.details.set_entry(entry)
        # После полной проверки/публикации предлагаем открыть чат.
        if entry.progress >= 1.0 and entry.verification and entry.verification.ok:
            answer = QMessageBox.question(
                self,
                i18n.t("tor.model_ready_title"),
                i18n.t("tor.model_ready_question"),
            )
            if answer == QMessageBox.StandardButton.Yes:
                self.open_chat_requested.emit(entry.id)

    def import_from_url(self) -> None:
        dialog = ImportModelUrlDialog(self.service, self)
        dialog.exec()
        entry = getattr(dialog, "result_entry", None)
        if entry is not None:
            self._select_and_offer_chat(entry)
        self.refresh()

    def import_wizard(self) -> None:
        """Единый мастер импорта (MODEL-01): URL/.gguf/.torrent/magnet."""
        dialog = ImportWizardDialog(self)
        if not dialog.exec():
            return
        options = dialog.options()
        kind = options["kind"]
        try:
            if kind == "url":
                url_dialog = ImportModelUrlDialog(self.service, self, preset=options)
                url_dialog.exec()
                entry = getattr(url_dialog, "result_entry", None)
                if entry is not None:
                    self._select_and_offer_chat(entry)
            elif kind == "file":
                self._import_local_file(options)
            else:  # torrent / magnet — синхронно через единый диспетчер сервиса
                entry = self.service.import_model(
                    options["source"],
                    kind=kind,
                    name=options["name"],
                    license=options["license"],
                    layers=options["layers"],
                    piece_mb=options["piece_mb"],
                    size_gb=options["size_gb"],
                )
                self._select_and_offer_chat(entry)
        except Exception as exc:
            self._notify_error(i18n.t("tor.import_error_title"), str(exc))
        self.refresh()

    def _import_local_file(self, options: dict) -> None:
        progress = QProgressDialog(i18n.t("tor.importing"), i18n.t("dlg.url.cancel"), 0, 100, self)
        progress.setWindowTitle(i18n.t("dlg.wizard.title"))
        progress.setMinimumDuration(0)
        worker = _LocalImportWorker(self.service, options)
        self._local_import_worker = worker

        def _on_progress(data: dict) -> None:
            downloaded = int(data.get("downloaded", 0) or 0)
            total = int(data.get("total", 0) or 0)
            if total > 0:
                progress.setRange(0, 100)
                progress.setValue(min(100, int(downloaded * 100 / total)))

        def _on_done(entry) -> None:
            progress.close()
            self._select_and_offer_chat(entry)
            self.refresh()

        def _on_failed(message: str) -> None:
            progress.close()
            self._notify_error(i18n.t("tor.import_error_title"), message)
            self.refresh()

        progress.canceled.connect(worker.cancel)
        worker.progress.connect(_on_progress)
        worker.finished_ok.connect(_on_done)
        worker.failed.connect(_on_failed)
        worker.start()

    def pack_bundle(self) -> None:
        dialog = BundleDialog(self)
        if not dialog.exec():
            return
        try:
            entry = self.service.pack_bundle(**dialog.options())
            self._notify_success(
                i18n.t("tor.bundle_done_title"),
                i18n.t(
                    "tor.bundle_done_body",
                    id=entry.id,
                    files=len(entry.manifest.files),
                    components=len(entry.manifest.components),
                ),
            )
        except Exception as exc:
            self._notify_error(i18n.t("tor.bundle_error_title"), str(exc))
        self.refresh()

    def add_demo(self) -> None:
        try:
            self.service.add_demo()
        except Exception as exc:
            QMessageBox.warning(self, i18n.t("tor.error_title"), str(exc))
        self.refresh()

    def pause(self) -> None:
        if rid := self.selected_id():
            self.service.pause(rid)

    def resume(self) -> None:
        if rid := self.selected_id():
            self.service.resume(rid)

    def remove(self) -> None:
        if rid := self.selected_id():
            if QMessageBox.question(self, i18n.t("tor.remove_title"), i18n.t("tor.remove_question")) == QMessageBox.StandardButton.Yes:
                self.service.remove_torrent(rid)
                self._selected = None
                self.refresh()

    def reverify(self) -> None:
        if entry := self.selected:
            try:
                report = self.service.recheck_report(entry.id)
            except Exception as exc:
                self._notify_error(i18n.t("tor.verify_error_title"), str(exc))
                self.refresh()
                return
            verdict = report["verdict"]
            lines = [
                i18n.t(
                    "tor.report.head_ok" if report["ok"] else "tor.report.head_bad",
                    label=verdict["label"],
                )
            ]
            if verdict["reasons"]:
                lines.append(
                    i18n.t(
                        "tor.report.reasons",
                        reasons="; ".join(str(r) for r in verdict["reasons"][:4]),
                    )
                )
            bad_files = [
                str(f["path"])
                for f in report["files"]
                if not f["present"] or not f["size_ok"] or f["sha256_ok"] is False
            ]
            lines.append(
                i18n.t(
                    "tor.report.files",
                    ok=len(report["files"]) - len(bad_files),
                    total=len(report["files"]),
                )
                + (i18n.t("tor.report.files_problems", list=", ".join(bad_files[:3])) if bad_files else "")
            )
            pieces = report["pieces"]
            if pieces["has_hashes"]:
                lines.append(
                    i18n.t(
                        "tor.report.pieces",
                        verified=pieces["verified"],
                        failed=len(pieces["failed"]),
                        missing=pieces["missing"],
                        total=pieces["total"],
                    )
                    + (i18n.t("tor.report.pieces_failed", list=pieces["failed"][:8]) if pieces["failed"] else "")
                )
            layers = report["layers"]
            lines.append(
                i18n.t(
                    "tor.report.layers",
                    verified=layers["verified"],
                    failed=len(layers["failed"]),
                    nohash=layers["missing_hash"],
                    total=layers["total"],
                )
                + (i18n.t("tor.report.pieces_failed", list=layers["failed"][:8]) if layers["failed"] else "")
            )
            QMessageBox.information(self, i18n.t("tor.verify_title"), "\n".join(lines))
        self.refresh()

    def download_webseed(self) -> None:
        if entry := self.selected:
            try:
                fetched = self.service.download_from_webseeds(entry)
                text = (
                    i18n.t("tor.fetched_layers", layers=", ".join(str(i) for i in fetched))
                    if fetched
                    else i18n.t("tor.webseed_none")
                )
                QMessageBox.information(self, "Web-seed", text)
            except Exception as exc:
                QMessageBox.warning(self, "Web-seed", str(exc))
        self.refresh()

    def download_dht(self) -> None:
        if entry := self.selected:
            try:
                fetched = self.service.download_from_dht(entry, refresh=True)
                text = (
                    i18n.t("tor.fetched_layers", layers=", ".join(str(i) for i in fetched))
                    if fetched
                    else i18n.t("tor.dht_none")
                )
                QMessageBox.information(self, "DHT", text)
            except Exception as exc:
                QMessageBox.warning(self, "DHT", str(exc))
        self.refresh()

    def show_incomplete(self) -> None:
        dialog = IncompleteModelsDialog(self.service, self)
        dialog.exec()
        self.refresh()

    def help_incomplete(self) -> None:
        from .dialogs import HelpDialog

        HelpDialog(i18n.t("tor.heal_help_title"), i18n.t("tor.heal_help_body"), self).exec()

    def seed_from_cache(self) -> None:
        if entry := self.selected:
            try:
                path = self.service.seed_from_cache(entry.id)
                self._notify_success(i18n.t("tor.seeding_title"), i18n.t("tor.seed_ready", path=path))
            except RuntimeError as exc:
                self._notify_error(i18n.t("tor.seeding_title"), str(exc))

    def publish(self) -> None:
        if not (entry := self.selected):
            return
        dialog = ConsentDialog(entry.manifest.name, self)
        if dialog.exec() and dialog.agreed:
            try:
                self.service.publish_release(entry.id, consent=dialog.agreed)
                self._notify_success(i18n.t("tor.publish_title"), i18n.t("tor.published"))
            except (PermissionError, RuntimeError) as exc:
                self._notify_error(i18n.t("tor.publish_title"), str(exc))

    def toggle_runtime(self) -> None:
        if entry := self.selected:
            self.service.set_runtime_loaded(entry.id, not entry.runtime_loaded)
        self.refresh()

    def _open_chat(self) -> None:
        if rid := self.selected_id():
            self.open_chat_requested.emit(rid)
