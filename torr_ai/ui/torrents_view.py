from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressDialog,
    QSplitter,
    QTableView,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pathlib import Path

from ..core.models import ModelStatus, TorrentEntry
from ..inference.planner import build_plan
from .details_panel import DetailsPanel
from .dialogs import (
    AddTorrentDialog,
    BundleDialog,
    ConsentDialog,
    ImportModelUrlDialog,
    ImportWizardDialog,
    IncompleteModelsDialog,
    PublicCatalogDialog,
    _LocalImportWorker,
    keep_qthread_alive,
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
        self._signature: tuple[str, ...] | None = None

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
            try:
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
            except Exception:
                # ERR-10: исключение из data() не должно лететь в C++-рендер.
                return None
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
        # ERR-11: голый layoutChanged каждые 200 мс из таймера при сменах
        # выделения приводил к нативному AV в Qt6Core. Корректные пути:
        # изменился состав/порядок строк — reset модели, те же строки —
        # dataChanged по диапазону (перерисовка значений без layout-смены).
        entries = self.entries_provider()
        signature = tuple(entry.id for entry in entries)
        if signature != self._signature:
            self.beginResetModel()
            self._signature = signature
            self.endResetModel()
            return
        if entries:
            top = self.index(0, 0)
            bottom = self.index(len(entries) - 1, len(COLUMNS) - 1)
            self.dataChanged.emit(top, bottom)


def entry_matches_filter(entry: TorrentEntry, text: str = "", status_name: str | None = None) -> bool:
    """UI-03: чистая проверка строки поиска/фильтра по статусу."""
    if status_name and entry.status.name != status_name:
        return False
    needle = str(text or "").strip().lower()
    if not needle:
        return True
    haystacks = (
        entry.manifest.name or "",
        entry.id or "",
        entry.manifest.license or "",
        entry.status.value or "",
        entry.manifest.infohash or "",
    )
    return any(needle in value.lower() for value in haystacks)


def torrent_sort_key(entry: TorrentEntry, column: int):
    """UI-03: числовой ключ сортировки вместо лексикографического по строкам."""
    m = entry.manifest
    keys = {
        0: (m.name or "").lower(),
        1: float(m.total_size or 0),
        2: float(entry.progress or 0),
        3: float(entry.layers_ready or 0),
        4: float(entry.dl_speed or 0),
        5: float(entry.ul_speed or 0),
        6: float((entry.seeds or 0) + (entry.peers or 0)),
        7: float(entry.eta if entry.eta and entry.eta >= 0 else 10**18),
        8: float(entry.priority or 0),
        9: entry.status.name,
        10: str(entry.health or ""),
        11: (m.infohash or "").lower(),
        12: (m.license or "").lower(),
    }
    return keys.get(column, "")


class TorrentFilterProxy(QSortFilterProxyModel):
    """UI-03: поиск + фильтр по статусу + сортировка по ключам колонок."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._text = ""
        self._status: str | None = None
        self.setSortCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)

    def set_text_filter(self, text: str) -> None:
        self._text = str(text or "")
        self.invalidateFilter()

    def set_status_filter(self, status_name: str | None) -> None:
        self._status = status_name or None
        self.invalidateFilter()

    def _entry_at(self, source_row: int) -> TorrentEntry | None:
        source = self.sourceModel()
        if source is None or not hasattr(source, "entry_at"):
            return None
        return source.entry_at(source_row)  # type: ignore[attr-defined]

    def filterAcceptsRow(self, row: int, parent: QModelIndex) -> bool:  # noqa: N802 - Qt API
        entry = self._entry_at(row)
        if entry is None:
            return False
        return entry_matches_filter(entry, self._text, self._status)

    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:  # noqa: N802 - Qt API
        try:
            column = left.column()
            # Индексы proxy мапятся в source через mapToSource.
            left_source = self.mapToSource(left)
            right_source = self.mapToSource(right)
            source_model = self.sourceModel()
            left_entry = source_model.entry_at(left_source.row())  # type: ignore[attr-defined]
            right_entry = source_model.entry_at(right_source.row())  # type: ignore[attr-defined]
            if left_entry is None or right_entry is None:
                return super().lessThan(left, right)
            return torrent_sort_key(left_entry, column) < torrent_sort_key(right_entry, column)
        except Exception:
            # ERR-10: исключение из lessThan в C++-сортировке недопустимо.
            return False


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
        self.proxy = TorrentFilterProxy(self)
        self.proxy.setSourceModel(self.model)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        header = self.table.horizontalHeader()
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, len(COLUMNS)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.proxy.sort(2, Qt.SortOrder.DescendingOrder)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setMinimumHeight(120)
        self.table.verticalHeader().setVisible(False)
        self.table.clicked.connect(self._on_select)
        self.table.doubleClicked.connect(self._on_double_click)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        # UI-09: доступные имена + горячие клавиши таблицы.
        from .theme import set_accessible

        set_accessible(self.table, "a11y.torrents_table", "a11y.torrents_table_desc")
        self._table_accessible = (self.table, "a11y.torrents_table", "a11y.torrents_table_desc")
        self.details = DetailsPanel(service)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(self.details)
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        self.details.setMinimumHeight(120)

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
        _add_action("torrents.catalog", self.open_public_catalog)
        _add_action("torrents.chat", self._open_chat)
        _add_action("torrents.remove", self.remove)

        def _retranslate_toolbar() -> None:
            for key, action in self._toolbar_actions.items():
                action.setText(_i18n.t(key))  # type: ignore[attr-defined]
            self._retranslate_filters()

        self._retranslate_toolbar = _retranslate_toolbar
        _i18n.subscribe(_retranslate_toolbar)

        # UI-03: поиск, фильтр по статусу, выбор видимых колонок.
        filter_row = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText(i18n.t("tor.search_placeholder"))
        self.search_edit.textChanged.connect(self.proxy.set_text_filter)
        filter_row.addWidget(self.search_edit, 1)
        self.status_combo = QComboBox()
        self._rebuild_status_combo()
        self.status_combo.currentIndexChanged.connect(
            lambda _i: self.proxy.set_status_filter(self.status_combo.currentData() or None)
        )
        filter_row.addWidget(self.status_combo)
        self.btn_columns = QToolButton()
        self.btn_columns.setText(i18n.t("tor.columns_button"))
        self._column_actions: list[tuple[int, QAction]] = []
        columns_menu = QMenu(self.btn_columns)
        for column in range(1, len(COLUMNS)):
            action = QAction(i18n.t(COLUMNS[column]), self.btn_columns)
            action.setCheckable(True)
            action.setChecked(True)
            action.toggled.connect(
                lambda checked, col=column: self.table.setColumnHidden(col, not checked)
            )
            columns_menu.addAction(action)
            self._column_actions.append((column, action))
        self.btn_columns.setMenu(columns_menu)
        filter_row.addWidget(self.btn_columns)
        set_accessible(self.search_edit, "a11y.search")
        find_shortcut = QShortcut(QKeySequence("Ctrl+F"), self.table)
        find_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        find_shortcut.activated.connect(lambda: self.search_edit.setFocus())
        delete_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.table)
        delete_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        delete_shortcut.activated.connect(self.remove)
        filter_widget = QWidget()
        filter_widget.setLayout(filter_row)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.toolbar)
        layout.addWidget(filter_widget)
        layout.addWidget(splitter)
        self._selected: str | None = None
        self._details_id: str | None = None
        self._refresh_count = 0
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
            # ERR-10: тяжёлое перестроение деталей — по смене выбора или раз
            # в 5 тиков (~1 с), а не на каждом 200-мс тике: полные заливки
            # таблиц на каждом тике гонялись с рендером и приводили к
            # нативному краху Qt6Core при кликах по вкладкам.
            self._refresh_count += 1
            if entry.id != self._details_id or self._refresh_count % 5 == 0:
                self._details_id = entry.id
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
            # ERR-10: модальный вопрос из таймера запрещён — только тост.
            self._notify_success(
                i18n.t("tor.model_ready_title"),
                i18n.t("tor.model_ready_text", name=item.manifest.name),
            )
            break
        self._ready_seen.update(ready_now)

    def _entry_at_view_index(self, index: QModelIndex) -> TorrentEntry | None:
        """UI-03: proxy-индекс → запись исходной модели (фильтр/сортировка)."""
        if not index.isValid():
            return None
        source_index = self.proxy.mapToSource(index)
        return self.model.entry_at(source_index.row())

    def _rebuild_status_combo(self) -> None:
        current = self.status_combo.currentData() if hasattr(self, "status_combo") else ""
        if hasattr(self, "status_combo"):
            self.status_combo.blockSignals(True)
            self.status_combo.clear()
        else:
            self.status_combo = QComboBox()
        self.status_combo.addItem(i18n.t("tor.all_statuses"), "")
        for status in ModelStatus:
            self.status_combo.addItem(i18n.t(f"modelstatus.{status.name.lower()}"), status.name)
        index = self.status_combo.findData(current or "")
        self.status_combo.setCurrentIndex(index if index >= 0 else 0)
        self.status_combo.blockSignals(False)

    def _retranslate_filters(self) -> None:
        if not hasattr(self, "search_edit"):
            return
        from .theme import set_accessible

        set_accessible(self.table, "a11y.torrents_table", "a11y.torrents_table_desc")
        set_accessible(self.search_edit, "a11y.search")
        self.search_edit.setPlaceholderText(i18n.t("tor.search_placeholder"))
        self.btn_columns.setText(i18n.t("tor.columns_button"))
        self._rebuild_status_combo()
        for column, action in self._column_actions:
            action.setText(i18n.t(COLUMNS[column]))

    def _show_context_menu(self, pos) -> None:
        """UI-03: контекстные действия по строке таблицы."""
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        self._on_select(index)
        entry = self._entry_at_view_index(index)
        if entry is None:
            return
        menu = QMenu(self)
        menu.addAction(i18n.t("tor.ctx.chat"), self._open_chat)
        if entry.status == ModelStatus.PAUSED:
            menu.addAction(i18n.t("tor.ctx.resume"), self.resume)
        else:
            menu.addAction(i18n.t("tor.ctx.pause"), self.pause)
        menu.addAction(i18n.t("tor.ctx.verify"), self.reverify)
        menu.addAction(i18n.t("tor.ctx.seed"), self.seed_from_cache)
        menu.addAction(i18n.t("tor.ctx.publish"), self.publish)
        menu.addSeparator()
        open_folder = menu.addAction(i18n.t("tor.ctx.open_folder"))
        folder = Path(entry.path) if entry.path else None
        open_folder.setEnabled(bool(folder and folder.exists()))
        if folder is not None and folder.exists():
            open_folder.triggered.connect(
                lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
            )
        magnet_action = menu.addAction(i18n.t("tor.ctx.copy_magnet"))
        magnet_action.setEnabled(bool(entry.manifest.magnet))
        if entry.manifest.magnet:
            magnet_action.triggered.connect(
                lambda: QApplication.clipboard().setText(entry.manifest.magnet)  # type: ignore[union-attr]
            )
        id_action = menu.addAction(i18n.t("tor.ctx.copy_id"))
        id_action.triggered.connect(lambda: QApplication.clipboard().setText(entry.id))  # type: ignore[union-attr]
        menu.addSeparator()
        menu.addAction(i18n.t("tor.ctx.remove"), self.remove)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _on_select(self, index: QModelIndex) -> None:
        entry = self._entry_at_view_index(index)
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
        # После полной проверки/публикации сообщаем тостом (ERR-10: без модалки).
        if entry.progress >= 1.0 and entry.verification and entry.verification.ok:
            self._notify_success(
                i18n.t("tor.model_ready_title"),
                i18n.t("tor.model_ready_text", name=entry.manifest.name),
            )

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
        keep_qthread_alive(worker)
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

    def pause(self) -> None:
        if rid := self.selected_id():
            self.service.pause(rid)

    def resume(self) -> None:
        if rid := self.selected_id():
            self.service.resume(rid)

    def remove(self) -> None:
        if rid := self.selected_id():
            # UI-10/MODEL-10: подтверждение с опцией полного удаления файлов.
            from PySide6.QtWidgets import QCheckBox

            box = QMessageBox(
                QMessageBox.Icon.Question,
                i18n.t("tor.remove_title"),
                i18n.t("tor.remove_question"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                self,
            )
            delete_files_box = QCheckBox(i18n.t("tor.delete_files_too"))
            box.setCheckBox(delete_files_box)
            if box.exec() == QMessageBox.StandardButton.Yes:
                result = self.service.remove_torrent(rid, delete_files=delete_files_box.isChecked())
                self._selected = None
                if result.get("files_deleted"):
                    self._notify_success(
                        i18n.t("tor.remove_title"),
                        i18n.t("tor.removed_with_files", bytes=human_size(int(result.get("bytes_freed", 0) or 0))),
                    )
                else:
                    self._notify_success(i18n.t("tor.remove_title"), i18n.t("tor.removed"))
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

    def open_public_catalog(self) -> None:
        dialog = PublicCatalogDialog(self.service, self)
        dialog.start_search()
        dialog.exec()
        self.refresh()

    def toggle_runtime(self) -> None:
        if entry := self.selected:
            self.service.set_runtime_loaded(entry.id, not entry.runtime_loaded)
        self.refresh()

    def _open_chat(self) -> None:
        if rid := self.selected_id():
            self.open_chat_requested.emit(rid)
