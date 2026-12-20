from __future__ import annotations

import hashlib
import json
from pathlib import Path

import inspect
import threading
import time

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QWizard,
    QWizardPage,
)

from ..core.models import FileInfo, Manifest, PieceStatus
from ..core.paths import model_relative_path
from ..storage.cache import build_synthetic_layer_map
from . import i18n
from .theme import fit_to_screen, human_size, human_time, make_scroll_area


class _ThreadKeeper(QObject):
    """ERR-14: держать запущенный QThread живым до реального finished.

    Диалог может закрыться раньше фонового поиска/импорта. Если Python
    уничтожит объект QThread до остановки потока, Qt аварийно завершит
    процесс (``QThread: Destroyed while thread is still running``).
    """

    def __init__(self) -> None:
        super().__init__()
        self._workers: set[QThread] = set()

    def track(self, worker: QThread) -> None:
        if worker in self._workers:
            return
        if worker.isFinished():
            worker.deleteLater()
            return
        self._workers.add(worker)
        worker.finished.connect(self._release)

    @Slot()
    def _release(self) -> None:
        worker = self.sender()
        if isinstance(worker, QThread):
            self._workers.discard(worker)
            worker.deleteLater()


_THREAD_KEEPER: _ThreadKeeper | None = None


def keep_qthread_alive(worker: QThread) -> None:
    """Удерживать UI-воркер до завершения потока (см. ``_ThreadKeeper``)."""
    global _THREAD_KEEPER
    if _THREAD_KEEPER is None:
        _THREAD_KEEPER = _ThreadKeeper()
    _THREAD_KEEPER.track(worker)


def shutdown_qthread_workers(timeout_ms: int = 5000) -> None:
    """ERR-14: отменить и дождаться UI-воркеров перед выходом процесса."""
    keeper = _THREAD_KEEPER
    if keeper is None:
        return
    workers = list(keeper._workers)
    for worker in workers:
        cancel = getattr(worker, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:
                pass
    deadline = time.monotonic() + max(0.0, timeout_ms / 1000.0)
    for worker in workers:
        remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
        try:
            worker.wait(remaining_ms)
        except RuntimeError:
            pass


class AddTorrentDialog(QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.torrent_data: bytes | None = None
        self.setWindowTitle(i18n.t("dlg.add_torrent.title"))
        fit_to_screen(self, 620, 620)
        self.setMinimumSize(420, 380)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        content = QWidget()
        layout = QFormLayout(content)
        layout.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)

        self.magnet = QLineEdit()
        self.magnet.setPlaceholderText(i18n.t("dlg.magnet_placeholder"))
        self.name = QLineEdit(i18n.t("dlg.local_model"))
        self.family = QLineEdit("llama")
        self.license = QLineEdit("Apache-2.0")
        self.size = QSpinBox()
        self.size.setRange(1, 4096)
        self.size.setValue(2)
        self.size.setSuffix(i18n.t("dlg.gb_suffix"))
        self.layers = QSpinBox()
        self.layers.setRange(1, 256)
        self.layers.setValue(32)
        self.piece_mb = QSpinBox()
        self.piece_mb.setRange(1, 128)
        self.piece_mb.setValue(16)
        self.piece_mb.setSuffix(i18n.t("dlg.mb_suffix"))
        self.local_only = QCheckBox(i18n.t("dlg.local_only"))

        layout.addRow(i18n.t("dlg.magnet_file"), self.magnet)
        layout.addRow(i18n.t("dlg.name"), self.name)
        layout.addRow(i18n.t("dlg.family"), self.family)
        layout.addRow(i18n.t("dlg.license"), self.license)
        layout.addRow(i18n.t("dlg.size"), self.size)
        layout.addRow(i18n.t("dlg.layers"), self.layers)
        layout.addRow(i18n.t("dlg.piece_size"), self.piece_mb)
        layout.addRow("", self.local_only)

        root.addWidget(make_scroll_area(content), 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        footer = QHBoxLayout()
        footer.addStretch(1)
        footer.addWidget(buttons)
        root.addLayout(footer)

    def manifest(self) -> Manifest:
        """Манифест собирает сервисный слой (MODEL-01, единая валидация)."""
        from ..app.service import build_manifest_from_magnet, build_manifest_from_torrent_bytes
        from ..swarm.bep19 import MAX_TORRENT_BYTES

        self.torrent_data = None
        raw = self.magnet.text().strip() or self.name.text()
        torrent_path = Path(raw).expanduser()
        if torrent_path.is_file():
            if torrent_path.suffix.lower() != ".torrent":
                raise ValueError(i18n.t("dlg.only_torrent_hint"))
            if torrent_path.stat().st_size > MAX_TORRENT_BYTES:
                raise ValueError(i18n.t("dlg.torrent_too_big"))
            self.torrent_data = torrent_path.read_bytes()
            return build_manifest_from_torrent_bytes(
                self.torrent_data,
                name=self.name.text().strip(),
                family=self.family.text().strip(),
                license=self.license.text().strip(),
                layers=self.layers.value(),
            )
        return build_manifest_from_magnet(
            raw,
            name=self.name.text().strip(),
            family=self.family.text().strip(),
            license=self.license.text().strip(),
            size_gb=float(self.size.value()),
            layers=self.layers.value(),
            piece_mb=self.piece_mb.value(),
        )


class _ImportUrlWorker(QThread):
    progress = Signal(dict)
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(self, service, options: dict) -> None:
        super().__init__()
        self.service = service
        self.options = options
        self._cancel_event = threading.Event()
        self._paused = False

    def cancel(self) -> None:
        self._cancel_event.set()
        self._paused = False

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def set_paused(self, paused: bool) -> None:
        """UI-02: пауза/возобновление между чанками загрузки."""
        self._paused = bool(paused)

    @property
    def paused(self) -> bool:
        return self._paused

    def run(self) -> None:
        try:
            entry = self.service.import_model_from_url(
                self.options["url"],
                name=self.options.get("name", ""),
                max_size_gb=float(self.options.get("max_size_gb", 0.0) or 0.0),
                quantization=self.options.get("quantization", "Q4_K_M"),
                piece_mb=int(self.options.get("piece_mb", 16) or 16),
                layers=int(self.options.get("layers", 24) or 24),
                auto_publish=bool(self.options.get("auto_publish", False)),
                # ERR-06: значение из мастера/пресета, не хардкод (standalone
                # диалог без опции — прежнее TEST-11 поведение True).
                allow_partial=bool(self.options.get("allow_partial", True)),
                progress_cb=lambda data: self.progress.emit(data),
                cancel_cb=self._cancel_event.is_set,
                pause_cb=lambda: self._paused,
            )
            if not self.cancelled:
                self.finished_ok.emit(entry)
        except Exception as exc:  # pragma: no cover - UI thread boundary
            if not self.cancelled:
                self.failed.emit(str(exc))


class ImportModelUrlDialog(QDialog):
    """Упрощённый импорт модели по ссылке с лимитом места и прогрессом."""

    def __init__(self, service, parent=None, preset: dict | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self._preset = dict(preset or {})
        self.worker: _ImportUrlWorker | None = None
        self.result_entry = None
        self.setWindowTitle(i18n.t("dlg.url.title"))
        fit_to_screen(self, 760, 520)
        self.setMinimumSize(520, 380)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)

        content = QWidget()
        layout = QFormLayout(content)
        layout.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)

        self.url = QLineEdit()
        self.url.setPlaceholderText(i18n.t("dlg.url.placeholder"))
        self.name = QLineEdit()
        self.name.setPlaceholderText(i18n.t("dlg.url.name_placeholder"))
        self.space_gb = QSpinBox()
        self.space_gb.setRange(1, 4096)
        self.space_gb.setValue(16)
        self.space_gb.setSuffix(i18n.t("dlg.gb_suffix"))
        self.quantization = QLineEdit("Q4_K_M")
        self.piece_mb = QSpinBox()
        self.piece_mb.setRange(1, 128)
        self.piece_mb.setValue(16)
        self.piece_mb.setSuffix(i18n.t("dlg.mb_suffix"))
        self.layers = QSpinBox()
        self.layers.setRange(1, 256)
        self.layers.setValue(24)
        self.auto_publish = QCheckBox(i18n.t("dlg.url.auto_publish"))
        self.auto_publish.setChecked(True)

        layout.addRow(i18n.t("dlg.url.url_label"), self.url)
        layout.addRow(i18n.t("dlg.name"), self.name)
        layout.addRow(i18n.t("dlg.url.space_label"), self.space_gb)
        layout.addRow(i18n.t("dlg.url.quantization"), self.quantization)
        layout.addRow(i18n.t("dlg.piece_size"), self.piece_mb)
        layout.addRow(i18n.t("dlg.layers"), self.layers)
        layout.addRow("", self.auto_publish)

        # Пресет из мастера импорта (MODEL-01): поля уже заполнены пользователем.
        preset = self._preset
        if preset:
            self.url.setText(str(preset.get("source", "") or preset.get("url", "")))
            self.name.setText(str(preset.get("name", "") or ""))
            if preset.get("max_size_gb"):
                self.space_gb.setValue(max(1, int(float(preset["max_size_gb"]))))
            self.quantization.setText(str(preset.get("quantization", "") or "Q4_K_M"))
            if preset.get("piece_mb"):
                self.piece_mb.setValue(int(preset["piece_mb"]))
            if preset.get("layers"):
                self.layers.setValue(int(preset["layers"]))
            if "auto_publish" in preset:
                self.auto_publish.setChecked(bool(preset["auto_publish"]))

        hint = QLabel(i18n.t("dlg.url.hint"))
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        layout.addRow("", hint)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.status = QLabel(i18n.t("dlg.url.waiting"))
        self.status.setWordWrap(True)
        layout.addRow(i18n.t("dlg.url.progress_label"), self.progress)
        layout.addRow(i18n.t("dlg.url.status_label"), self.status)

        root.addWidget(make_scroll_area(content), 1)

        buttons = QHBoxLayout()
        self.start_btn = QPushButton(i18n.t("dlg.url.download_prepare"))
        self.bg_btn = QPushButton(i18n.t("dlg.url.download_background"))
        self.pause_btn = QPushButton(i18n.t("dlg.url.pause"))
        self.pause_btn.setEnabled(False)
        self.pause_btn.clicked.connect(self._toggle_pause)
        self.cancel_btn = QPushButton(i18n.t("dlg.url.cancel"))
        self.close_btn = QPushButton(i18n.t("dlg.url.close"))
        self.close_btn.setEnabled(False)
        self.start_btn.clicked.connect(self.start)
        self.bg_btn.clicked.connect(self.start_background)
        self.cancel_btn.clicked.connect(self.cancel)
        self.close_btn.clicked.connect(self.accept)
        buttons.addStretch(1)
        buttons.addWidget(self.start_btn)
        buttons.addWidget(self.bg_btn)
        buttons.addWidget(self.pause_btn)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.close_btn)
        root.addLayout(buttons)

    def _detach_worker(self) -> None:
        """ERR-14: отменить импорт и отвязать сигналы при закрытии диалога."""
        worker = self.worker
        self.worker = None
        if worker is None:
            return
        worker.cancel()
        for signal, slot in (
            (worker.progress, self._on_progress),
            (worker.finished_ok, self._on_done),
            (worker.failed, self._on_failed),
        ):
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass

    def _is_worker_running(self) -> bool:
        """ERR-15: не проверять QThread, у которого C++-объект уже удалён."""
        worker = self.worker
        if worker is None:
            return False
        try:
            return bool(worker.isRunning())
        except RuntimeError:
            self.worker = None
            return False

    def done(self, result: int) -> None:
        self._detach_worker()
        super().done(result)

    def closeEvent(self, event) -> None:
        self._detach_worker()
        super().closeEvent(event)

    def _options(self) -> dict | None:
        url = self.url.text().strip()
        if not url:
            QMessageBox.warning(self, "TorrAi", i18n.t("dlg.url.need_url"))
            return None
        return {
            "url": url,
            "name": self.name.text().strip(),
            "max_size_gb": float(self.space_gb.value()),
            "quantization": self.quantization.text().strip() or "Q4_K_M",
            "piece_mb": int(self.piece_mb.value()),
            "layers": int(self.layers.value()),
            "auto_publish": self.auto_publish.isChecked(),
            # ERR-06: проброс чекбокса мастера через preset (URL-диалог
            # самостоятельный — default True, поведение TEST-11).
            "allow_partial": bool(self._preset.get("allow_partial", True)),
        }

    def start(self) -> None:
        options = self._options()
        if options is None:
            return
        self.start_btn.setEnabled(False)
        self.bg_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.pause_btn.setEnabled(True)
        self.pause_btn.setText(i18n.t("dlg.url.pause"))
        self.close_btn.setEnabled(False)
        self.status.setText(i18n.t("dlg.url.downloading"))
        self.progress.setValue(0)
        self.worker = _ImportUrlWorker(self.service, options)
        self.worker.progress.connect(self._on_progress)
        self.worker.finished_ok.connect(self._on_done)
        self.worker.failed.connect(self._on_failed)
        keep_qthread_alive(self.worker)
        self.worker.start()

    def start_background(self) -> None:
        options = self._options()
        if options is None:
            return
        self.service.start_url_import_background(
            options["url"],
            name=options.get("name", ""),
            max_size_gb=float(options.get("max_size_gb", 0.0) or 0.0),
            quantization=options.get("quantization", "Q4_K_M"),
            piece_mb=int(options.get("piece_mb", 16) or 16),
            layers=int(options.get("layers", 24) or 24),
            auto_publish=bool(options.get("auto_publish", False)),
            allow_partial=bool(options.get("allow_partial", True)),
        )
        self.result_entry = None
        QMessageBox.information(
            self,
            "TorrAi",
            i18n.t("dlg.url.background_started"),
        )
        self.accept()

    def _toggle_pause(self) -> None:
        """UI-02: пауза/возобновление загрузки между чанками."""
        if not self._is_worker_running():
            return
        paused = not self.worker.paused
        self.worker.set_paused(paused)
        self.pause_btn.setText(i18n.t("dlg.url.resume") if paused else i18n.t("dlg.url.pause"))
        if paused:
            self.status.setText(i18n.t("dlg.url.paused"))

    def cancel(self) -> None:
        if self._is_worker_running():
            self.worker.cancel()
            self.status.setText(i18n.t("dlg.url.canceling"))
            self.cancel_btn.setEnabled(False)
            self.pause_btn.setEnabled(False)

    def _on_progress(self, data: dict) -> None:
        downloaded = int(data.get("downloaded", 0) or 0)
        total = int(data.get("total", 0) or 0)
        speed = float(data.get("speed", 0.0) or 0.0)
        eta_text = ""
        if total > downloaded and speed > 0:
            eta_text = f" · ETA {human_time((total - downloaded) / speed)}"
        if total > 0:
            self.progress.setRange(0, 100)
            self.progress.setValue(min(100, int(downloaded * 100 / total)))
            self.status.setText(
                i18n.t(
                    "dlg.url.downloaded",
                    down=human_size(downloaded),
                    total=human_size(total),
                    speed=human_size(speed),
                )
                + eta_text
            )
        else:
            self.progress.setRange(0, 0)
            self.status.setText(
                i18n.t("dlg.url.downloaded", down=human_size(downloaded), total="", speed=human_size(speed)).replace("  ", " ")
            )

    def _on_done(self, entry) -> None:
        self.result_entry = entry
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        magnet = getattr(getattr(entry, "manifest", None), "magnet", "")
        self.status.setText(i18n.t("dlg.url.done"))
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.pause_btn.setEnabled(False)
        self.pause_btn.setText(i18n.t("dlg.url.pause"))
        self.close_btn.setEnabled(True)
        if magnet:
            # Magnet остаётся в логе/деталях релиза; окно закрываем после успешного импорта.
            try:
                self.service.log(i18n.t("dlg.url.magnet_log", magnet=magnet))
            except Exception:
                pass
        self.accept()

    def _on_failed(self, message: str) -> None:
        self.progress.setRange(0, 100)
        self.status.setText(i18n.t("dlg.url.error_prefix", message=message))
        self.start_btn.setEnabled(True)
        self.bg_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.pause_btn.setEnabled(False)
        self.pause_btn.setText(i18n.t("dlg.url.pause"))
        self.close_btn.setEnabled(True)
        QMessageBox.critical(self, "TorrAi", message)


class _LocalImportWorker(QThread):
    progress = Signal(dict)
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(self, service, options: dict) -> None:
        super().__init__()
        self.service = service
        self.options = options
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self) -> None:
        try:
            entry = self.service.import_local_model_file(
                self.options["source"],
                name=self.options.get("name", ""),
                license=self.options.get("license", "unknown"),
                quantization=self.options.get("quantization", "Q4_K_M"),
                piece_mb=int(self.options.get("piece_mb", 16) or 16),
                layers=int(self.options.get("layers", 24) or 24),
                auto_publish=bool(self.options.get("auto_publish", False)),
                progress_cb=lambda data: self.progress.emit(data),
                cancel_cb=self._cancel_event.is_set,
                max_size_gb=float(self.options.get("max_size_gb", 0.0) or 0.0),
                allow_partial=bool(self.options.get("allow_partial", True)),
            )
            if not self.cancelled:
                self.finished_ok.emit(entry)
        except Exception as exc:  # pragma: no cover - UI thread boundary
            if not self.cancelled:
                self.failed.emit(str(exc))


class _ImportSourcePage(QWizardPage):
    """Шаг 1 мастера: тип и источник с живой валидацией (MODEL-01)."""

    @staticmethod
    def _kinds() -> list[tuple[str, str]]:
        return [
            (i18n.t("dlg.wizard.kind_url"), "url"),
            (i18n.t("dlg.wizard.kind_file"), "file"),
            (i18n.t("dlg.wizard.kind_torrent"), "torrent"),
            (i18n.t("dlg.wizard.kind_magnet"), "magnet"),
        ]

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setTitle(i18n.t("dlg.wizard.source_title"))
        self.setSubTitle(i18n.t("dlg.wizard.source_subtitle"))
        layout = QFormLayout(self)
        self.kind = QComboBox()
        for label, value in self._kinds():
            self.kind.addItem(label, value)
        self.source = QLineEdit()
        self.source.setPlaceholderText(i18n.t("dlg.wizard.source_placeholder"))
        self.browse = QPushButton(i18n.t("dlg.wizard.browse"))
        self.browse.clicked.connect(self._browse)
        self.hint = QLabel(i18n.t("dlg.wizard.enter_source"))
        self.hint.setWordWrap(True)
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.addWidget(self.source, 1)
        row_layout.addWidget(self.browse)
        layout.addRow(i18n.t("dlg.wizard.type_label"), self.kind)
        layout.addRow(i18n.t("dlg.wizard.source_label"), row)
        layout.addRow("", self.hint)
        self._valid = False
        self.kind.currentIndexChanged.connect(self._validate)
        self.source.textChanged.connect(self._validate)
        self._validate()

    def _apply_recommended_params(self, total_size: int) -> None:
        """MODEL-09: подставить рекомендации по размеру, если пользователь не трогал параметры."""
        from ..storage.cache import import_recommendations

        wizard = self.window()
        if wizard is None or getattr(wizard, "_params_touched", False):
            return
        if not hasattr(wizard, "layers") or not hasattr(wizard, "piece_mb"):
            return
        rec = import_recommendations(total_size)
        wizard.layers.blockSignals(True)
        wizard.piece_mb.blockSignals(True)
        try:
            wizard.layers.setValue(rec["layers"])
            wizard.piece_mb.setValue(rec["piece_mb"])
        finally:
            wizard.layers.blockSignals(False)
            wizard.piece_mb.blockSignals(False)

    def kind_value(self) -> str:
        return str(self.kind.currentData() or "url")

    def _browse(self) -> None:
        kind = self.kind_value()
        caption = i18n.t("dlg.wizard.browse_model")
        filt = "GGUF (*.gguf)"
        if kind == "torrent":
            caption = i18n.t("dlg.wizard.browse_torrent")
            filt = "Torrent (*.torrent)"
        elif kind == "file":
            filt = "GGUF (*.gguf)"
        else:
            return
        path, _selected = QFileDialog.getOpenFileName(self, caption, "", filt)
        if path:
            self.source.setText(path)

    def _validate(self) -> None:
        from ..app.service import validate_import_source

        self.browse.setVisible(self.kind_value() in ("file", "torrent"))
        try:
            detected, _value = validate_import_source(self.source.text(), self.kind_value())
        except ValueError as exc:
            self._valid = False
            self.hint.setText(str(exc))
        else:
            self._valid = True
            kinds = self._kinds()
            label = next((text for text, value in kinds if value == detected), detected)
            self.hint.setText(i18n.t("dlg.wizard.recognized", label=label))
            # MODEL-09: для локальных источников размер известен сразу.
            try:
                if detected == "file":
                    self._apply_recommended_params(Path(self.source.text().strip()).expanduser().stat().st_size)
                elif detected == "torrent":
                    from ..swarm.bep19 import torrent_summary

                    summary = torrent_summary(
                        Path(self.source.text().strip()).expanduser().read_bytes()
                    )
                    self._apply_recommended_params(summary.total_size)
            except (OSError, ValueError):
                pass
        self.completeChanged.emit()

    def isComplete(self) -> bool:  # noqa: N802 - Qt API
        return self._valid


class _ImportReviewPage(QWizardPage):
    """Шаг 3 мастера: сводка перед импортом."""

    def __init__(self, wizard: "ImportWizardDialog", parent=None) -> None:
        super().__init__(parent)
        self._wizard = wizard
        self.setTitle(i18n.t("dlg.wizard.review_title"))
        self.setSubTitle(i18n.t("dlg.wizard.review_subtitle"))
        layout = QVBoxLayout(self)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

    def initializePage(self) -> None:  # noqa: N802 - Qt API
        wizard = self._wizard
        options = wizard.options()
        lines = [
            i18n.t("dlg.wizard.rev_type", kind=options["kind"]),
            i18n.t("dlg.wizard.rev_source", source=options["source"]),
        ]
        try:
            path = Path(options["source"]).expanduser()
            if path.is_file():
                lines.append(i18n.t("dlg.wizard.rev_size", size=human_size(path.stat().st_size)))
            if options["kind"] == "torrent" and path.is_file():
                from ..swarm.bep19 import torrent_summary

                summary = torrent_summary(path.read_bytes())
                lines.append(
                    i18n.t("dlg.wizard.rev_torrent", name=summary.name, n=len(summary.files))
                )
        except Exception as exc:
            lines.append(i18n.t("dlg.wizard.rev_warning", exc=exc))
        lines.extend(
            [
                i18n.t(
                    "dlg.wizard.rev_name",
                    name=options["name"] or i18n.t("dlg.wizard.rev_auto"),
                ),
                i18n.t("dlg.wizard.rev_license", license=options["license"]),
                i18n.t("dlg.wizard.rev_quantization", quantization=options["quantization"]),
                i18n.t(
                    "dlg.wizard.rev_layers",
                    layers=options["layers"],
                    piece_mb=options["piece_mb"],
                ),
            ]
        )
        if options["kind"] == "url":
            lines.append(i18n.t("dlg.wizard.rev_limit", gb=options["max_size_gb"]))
        self.summary.setText("\n".join(lines))


class ImportWizardDialog(QWizard):
    """Единый мастер импорта: URL / .gguf / .torrent / magnet (MODEL-01)."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(i18n.t("dlg.wizard.title"))
        fit_to_screen(self, 680, 520)
        self.setMinimumSize(520, 400)

        self.source_page = _ImportSourcePage(self)
        self.addPage(self.source_page)

        details = QWizardPage(self)
        details.setTitle(i18n.t("dlg.wizard.details_title"))
        details.setSubTitle(i18n.t("dlg.wizard.details_subtitle"))
        form = QFormLayout(details)
        self.name = QLineEdit()
        self.name.setPlaceholderText(i18n.t("dlg.wizard.name_placeholder"))
        self.license = QLineEdit("Apache-2.0")
        self.quantization = QComboBox()
        self.quantization.setEditable(True)
        self.quantization.addItems(["Q4_K_M", "Q5_K_M", "Q6_K_M", "Q8_0", "F16", "Q4_0"])
        self.layers = QSpinBox()
        self.layers.setRange(1, 256)
        self.layers.setValue(24)
        self.piece_mb = QSpinBox()
        self.piece_mb.setRange(1, 128)
        self.piece_mb.setValue(16)
        self.piece_mb.setSuffix(i18n.t("dlg.mb_suffix"))
        self.size_gb = QDoubleSpinBox()
        self.size_gb.setRange(0.01, 4096.0)
        self.size_gb.setValue(2.0)
        self.size_gb.setSuffix(i18n.t("dlg.gb_suffix"))
        self.max_size_gb = QDoubleSpinBox()
        self.max_size_gb.setRange(0.0, 4096.0)
        self.max_size_gb.setValue(16.0)
        self.max_size_gb.setSuffix(i18n.t("dlg.gb_suffix"))
        self.max_size_gb.setSpecialValueText(i18n.t("dlg.wizard.no_limit"))
        self.allow_partial = QCheckBox(i18n.t("dlg.wizard.allow_partial"))
        self.allow_partial.setChecked(True)
        self.auto_publish = QCheckBox(i18n.t("dlg.url.auto_publish"))
        self.auto_publish.setChecked(True)
        form.addRow(i18n.t("dlg.name"), self.name)
        form.addRow(i18n.t("dlg.license"), self.license)
        form.addRow(i18n.t("dlg.url.quantization"), self.quantization)
        form.addRow(i18n.t("dlg.layers"), self.layers)
        form.addRow(i18n.t("dlg.wizard.piece_label"), self.piece_mb)
        form.addRow(i18n.t("dlg.wizard.model_size_label"), self.size_gb)
        form.addRow(i18n.t("dlg.wizard.limit_label"), self.max_size_gb)
        self._params_touched = False
        self.layers.valueChanged.connect(lambda _v: setattr(self, "_params_touched", True))
        self.piece_mb.valueChanged.connect(lambda _v: setattr(self, "_params_touched", True))
        form.addRow("", self.allow_partial)
        form.addRow("", self.auto_publish)
        self.addPage(details)

        self.review_page = _ImportReviewPage(self, self)
        self.addPage(self.review_page)

    def options(self) -> dict:
        return {
            "kind": self.source_page.kind_value(),
            "source": self.source_page.source.text().strip(),
            "name": self.name.text().strip(),
            "license": self.license.text().strip() or "unknown",
            "quantization": self.quantization.currentText().strip() or "Q4_K_M",
            "layers": int(self.layers.value()),
            "piece_mb": int(self.piece_mb.value()),
            "size_gb": float(self.size_gb.value()),
            "max_size_gb": float(self.max_size_gb.value()),
            "allow_partial": bool(self.allow_partial.isChecked()),
            "auto_publish": bool(self.auto_publish.isChecked()),
        }


class BundleDialog(QDialog):
    # Simple by default; advanced fields are optional.

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(i18n.t("dlg.bundle.title"))
        fit_to_screen(self, 700, 560)
        self.setMinimumSize(480, 360)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        content = QWidget()
        layout = QFormLayout(content)
        layout.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)

        self.model_path = QLineEdit()
        self.model_path.setPlaceholderText(i18n.t("dlg.bundle.model_placeholder"))
        btn_model = QPushButton("…")
        btn_model.setMaximumWidth(32)
        btn_model.clicked.connect(self._pick_model)
        model_row = QHBoxLayout()
        model_row.addWidget(self.model_path)
        model_row.addWidget(btn_model)

        self.agent_path = QLineEdit()
        self.agent_path.setPlaceholderText(i18n.t("dlg.bundle.agent_placeholder"))
        btn_agent = QPushButton("…")
        btn_agent.setMaximumWidth(32)
        btn_agent.clicked.connect(self._pick_agent)
        agent_row = QHBoxLayout()
        agent_row.addWidget(self.agent_path)
        agent_row.addWidget(btn_agent)

        self.agent_url = QLineEdit()
        self.agent_url.setPlaceholderText(i18n.t("dlg.bundle.agent_url_placeholder"))
        self.agent_sha256 = QLineEdit()
        self.agent_sha256.setPlaceholderText(i18n.t("dlg.bundle.agent_sha_placeholder"))

        self.release_id = QLineEdit()
        self.release_id.setPlaceholderText(i18n.t("dlg.bundle.release_placeholder"))
        self.name = QLineEdit(i18n.t("dlg.bundle.local_name"))
        self.family = QLineEdit("bundle")
        self.license = QLineEdit("Apache-2.0")
        self.version = QLineEdit("1")
        self.agent_version = QLineEdit("1")
        self.quantization = QLineEdit("Q4_K_M")
        self.piece_mb = QSpinBox()
        self.piece_mb.setRange(1, 128)
        self.piece_mb.setValue(16)
        self.piece_mb.setSuffix(i18n.t("dlg.mb_suffix"))
        self.layers = QSpinBox()
        self.layers.setRange(1, 256)
        self.layers.setValue(24)
        self.description = QLineEdit()

        layout.addRow(i18n.t("dlg.bundle.model_file"), model_row)
        layout.addRow(i18n.t("dlg.bundle.agent_dir"), agent_row)
        layout.addRow(i18n.t("dlg.name"), self.name)
        layout.addRow(i18n.t("dlg.bundle.description"), self.description)

        self.btn_advanced = QPushButton(i18n.t("dlg.bundle.advanced_show"))
        self.btn_advanced.setCheckable(True)
        self.btn_advanced.toggled.connect(self._toggle_advanced)
        layout.addRow("", self.btn_advanced)

        self.advanced_box = QWidget()
        adv = QFormLayout(self.advanced_box)
        adv.setContentsMargins(0, 0, 0, 0)
        adv.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        adv.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        adv.addRow(i18n.t("dlg.bundle.agent_link"), self.agent_url)
        adv.addRow(i18n.t("dlg.bundle.agent_sha"), self.agent_sha256)
        adv.addRow(i18n.t("dlg.bundle.release_id"), self.release_id)
        adv.addRow(i18n.t("dlg.family"), self.family)
        adv.addRow(i18n.t("dlg.license"), self.license)
        adv.addRow(i18n.t("dlg.bundle.version_model"), self.version)
        adv.addRow(i18n.t("dlg.bundle.version_agent"), self.agent_version)
        adv.addRow(i18n.t("dlg.url.quantization"), self.quantization)
        adv.addRow(i18n.t("dlg.piece_size"), self.piece_mb)
        adv.addRow(i18n.t("dlg.layers"), self.layers)
        self.advanced_box.setVisible(False)
        layout.addRow(self.advanced_box)

        hint = QLabel(i18n.t("dlg.bundle.hint"))
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        layout.addRow("", hint)

        root.addWidget(make_scroll_area(content), 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        footer = QHBoxLayout()
        footer.addStretch(1)
        footer.addWidget(buttons)
        root.addLayout(footer)

    def _toggle_advanced(self, checked: bool) -> None:
        self.advanced_box.setVisible(checked)
        self.btn_advanced.setText(
            i18n.t("dlg.bundle.advanced_hide") if checked else i18n.t("dlg.bundle.advanced_show")
        )

    def _pick_model(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            i18n.t("dlg.bundle.pick_model"),
            "",
            f"GGUF (*.gguf);;{i18n.t('dlg.bundle.all_files')}",
        )
        if path:
            self.model_path.setText(path)
            # Simplify: auto-fill name from file when user hasn't typed a custom one.
            current = self.name.text().strip()
            if not current or current == i18n.t("dlg.bundle.local_name"):
                self.name.setText(Path(path).stem)

    def _pick_agent(self) -> None:
        path = QFileDialog.getExistingDirectory(self, i18n.t("dlg.bundle.pick_agent"))
        if path:
            self.agent_path.setText(path)

    def options(self) -> dict:
        model_path = self.model_path.text().strip()
        agent_path = self.agent_path.text().strip()
        agent_url = self.agent_url.text().strip()
        agent_sha256 = self.agent_sha256.text().strip().lower()
        if not model_path:
            raise ValueError(i18n.t("dlg.bundle.err_model"))
        if not Path(model_path).exists():
            raise ValueError(i18n.t("dlg.bundle.err_model_missing", path=model_path))
        if agent_url:
            if not agent_sha256:
                raise ValueError(i18n.t("dlg.bundle.err_agent_sha_required"))
            if len(agent_sha256) != 64 or any(c not in "0123456789abcdef" for c in agent_sha256):
                raise ValueError(i18n.t("dlg.bundle.err_agent_sha_format"))
        elif not agent_path:
            raise ValueError(i18n.t("dlg.bundle.err_agent_required"))
        elif not Path(agent_path).is_dir():
            raise ValueError(i18n.t("dlg.bundle.err_agent_missing", path=agent_path))
        name = self.name.text().strip() or Path(model_path).stem
        release_id = self.release_id.text().strip()
        if not release_id:
            seed = f"{model_path}|{agent_path}|{agent_url}|{agent_sha256}|{name}"
            release_id = "local/bundle-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        return {
            "release_id": release_id,
            "name": name,
            "model_path": model_path,
            "agent_path": agent_path,
            "agent_url": agent_url,
            "agent_sha256": agent_sha256,
            "family": self.family.text().strip() or "bundle",
            "license": self.license.text().strip() or "Apache-2.0",
            "version": self.version.text().strip() or "1",
            "agent_version": self.agent_version.text().strip() or "1",
            "quantization": self.quantization.text().strip() or "Q4_K_M",
            "piece_mb": self.piece_mb.value(),
            "layers": self.layers.value(),
            "description": self.description.text().strip(),
        }


class NodesDialog(QDialog):
    """R9/R12: discovered authenticated layer nodes and local node control."""

    def __init__(self, service, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self.setWindowTitle(i18n.t("dlg.nodes.title"))
        fit_to_screen(self, 900, 640)
        self.setMinimumSize(560, 380)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        info = QLabel(
            i18n.t(
                "dlg.nodes.local",
                address=service.layer_node.address or i18n.t("dlg.nodes.not_running"),
                mc=service.settings.discovery_multicast,
                port=service.settings.discovery_port,
                dht=i18n.t("dlg.nodes.on") if service.settings.layer_node_dht else i18n.t("dlg.nodes.off"),
                trust=getattr(service.settings, "attestation_trust_mode", "secret"),
                pub=str(getattr(service.settings, "local_observer_pubkey", ""))[:12] or "—",
                credits=service.credit_balance,
            )
        )
        info.setWordWrap(True)
        layout.addWidget(info)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            [
                i18n.t("dlg.nodes.h.address"),
                i18n.t("dlg.nodes.h.release"),
                i18n.t("dlg.nodes.h.layers"),
                i18n.t("dlg.nodes.h.seen"),
                i18n.t("dlg.nodes.h.source"),
                i18n.t("dlg.nodes.h.reputation"),
                "TLS",
            ]
        )
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, 7):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setMinimumHeight(180)
        layout.addWidget(self.table)
        grid = QGridLayout()
        btn_refresh = QPushButton(i18n.t("dlg.nodes.refresh"))
        btn_refresh.clicked.connect(self.refresh)
        btn_probe = QPushButton(i18n.t("dlg.nodes.probe"))
        btn_probe.clicked.connect(self.probe)
        btn_forward = QPushButton(i18n.t("dlg.nodes.forward"))
        btn_forward.clicked.connect(self.forward)
        btn_gossip = QPushButton(i18n.t("dlg.nodes.gossip"))
        btn_gossip.clicked.connect(self.gossip)
        btn_verify = QPushButton(i18n.t("dlg.nodes.verify_observer"))
        btn_verify.clicked.connect(self.verify_observer_challenge)
        btn_pin = QPushButton(i18n.t("dlg.nodes.pin"))
        btn_pin.clicked.connect(self.pin_observer)
        btn_block = QPushButton(i18n.t("dlg.nodes.block"))
        btn_block.clicked.connect(self.block_observer)
        self.btn_toggle = QPushButton(
            i18n.t("dlg.nodes.stop_own") if service.layer_node.server else i18n.t("dlg.nodes.start_own")
        )
        self.btn_toggle.clicked.connect(self.toggle_node)
        buttons = (
            btn_refresh,
            btn_probe,
            btn_forward,
            btn_gossip,
            btn_verify,
            btn_pin,
            btn_block,
            self.btn_toggle,
        )
        for index, button in enumerate(buttons):
            grid.addWidget(button, index // 2, index % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)
        root.addWidget(make_scroll_area(content), 1)
        self.refresh()

    def refresh(self) -> None:
        nodes = self.service.node_status()
        self.table.setRowCount(len(nodes))
        for row, info in enumerate(nodes):
            values = [
                info["address"],
                info["release"],
                info["layers"],
                str(info["last_seen"]),
                info.get("source", "lan"),
                str(info.get("reputation", 3)),
                i18n.t("orch.yes") if info.get("tls") else i18n.t("orch.no"),
            ]
            for col, value in enumerate(values):
                self.table.setItem(row, col, QTableWidgetItem(value))

    def probe(self) -> None:
        selected = self.table.currentRow()
        nodes = [info["address"] for info in self.service.node_status()]
        if selected < 0 or selected >= len(nodes):
            QMessageBox.information(self, i18n.t("dlg.nodes.check_title"), i18n.t("dlg.nodes.select_node"))
            return
        try:
            meta = self.service.remote_layers.probe(nodes[selected])
            QMessageBox.information(
                self,
                i18n.t("dlg.nodes.check_title"),
                i18n.t(
                    "dlg.nodes.probe_ok",
                    node_id=meta.get("node_id"),
                    pub=meta.get("observer_pubkey") or "—",
                    sha=str(meta.get("sha256", ""))[:16],
                ),
            )
        except Exception as exc:
            QMessageBox.warning(
                self, i18n.t("dlg.nodes.check_title"), i18n.t("dlg.nodes.rejected", exc=exc)
            )

    def forward(self) -> None:
        """Send a signed test activation to the selected node and verify its answer."""
        selected = self.table.currentRow()
        nodes = self.service.node_status()
        if selected < 0 or selected >= len(nodes):
            QMessageBox.information(self, i18n.t("dlg.nodes.rpc_title"), i18n.t("dlg.nodes.select_node"))
            return
        info = nodes[selected]
        try:
            index = int(info["layers"].split(",")[0].strip())
        except (ValueError, IndexError):
            QMessageBox.warning(self, i18n.t("dlg.nodes.rpc_title"), i18n.t("dlg.nodes.no_layers"))
            return
        try:
            result = self.service.remote_layers.forward(info["address"], info["release"], index, [0.25, -0.5, 0.75])
            digest = hashlib.sha256(json.dumps(result).encode("utf-8")).hexdigest()[:16]
            QMessageBox.information(
                self,
                i18n.t("dlg.nodes.rpc_title"),
                i18n.t("dlg.nodes.forward_ok", index=index, result=result, digest=digest),
            )
        except Exception as exc:
            QMessageBox.warning(
                self, i18n.t("dlg.nodes.rpc_title"), i18n.t("dlg.nodes.forward_rejected", exc=exc)
            )

    def gossip(self) -> None:
        """Забрать подписанные оценки репутации с известных узлов."""
        try:
            accepted = self.service.gossip_reputation()
            QMessageBox.information(
                self,
                i18n.t("dlg.nodes.rep_title"),
                i18n.t(
                    "dlg.nodes.gossip_ok",
                    n=accepted,
                    mode=getattr(self.service.settings, "attestation_trust_mode", "secret"),
                    quorum=getattr(self.service.settings, "attestation_quorum", 0),
                ),
            )
        except Exception as exc:
            QMessageBox.warning(
                self, i18n.t("dlg.nodes.rep_title"), i18n.t("dlg.nodes.gossip_failed", exc=exc)
            )
        self.refresh()

    def _selected_address(self) -> str | None:
        nodes = [info["address"] for info in self.service.node_status()]
        selected = self.table.currentRow()
        if 0 <= selected < len(nodes):
            return nodes[selected]
        QMessageBox.information(self, i18n.t("dlg.nodes.observers_title"), i18n.t("dlg.nodes.select_node"))
        return None

    def verify_observer_challenge(self) -> None:
        """R20: живая проверка контроля над ключом выбранного наблюдателя."""
        address = self._selected_address()
        if not address:
            return
        try:
            release_id = ""
            if getattr(
                self.service.settings, "attestation_min_release_service_mb", 0.0
            ) > 0:
                # R23: вручную подтверждаем раздачу сразу всего подписанного релиза.
                release_id, _ = self.service._release_layer_proof()
            ok = self.service.remote_layers.verify_observer(
                address, release_id=release_id, layer_index=-1
            )
            if ok:
                QMessageBox.information(
                    self,
                    i18n.t("dlg.nodes.observers_title"),
                    i18n.t("dlg.nodes.observer_ok", extra=i18n.t("dlg.nodes.observer_ok_release") if release_id else ""),
                )
            else:
                QMessageBox.warning(
                    self, i18n.t("dlg.nodes.observers_title"), i18n.t("dlg.nodes.observer_no")
                )
        except Exception as exc:
            QMessageBox.warning(
                self, i18n.t("dlg.nodes.observers_title"), i18n.t("dlg.nodes.check_failed", exc=exc)
            )
        self.refresh()

    def pin_observer(self) -> None:
        """R12: закрепить node_id выбранного узла как доверенного наблюдателя."""
        from ..trust.observer_key import is_public_hex
        from ..trust.reputation import node_key

        address = self._selected_address()
        if not address:
            return
        try:
            meta = self.service.remote_layers.probe(address)
            node_id = str(meta.get("node_id", "")).strip()
            pubkey = str(meta.get("observer_pubkey", "") or "").strip().lower()
            if not node_id:
                raise ValueError(i18n.t("dlg.nodes.no_node_id"))
            if not is_public_hex(pubkey):
                raise ValueError(i18n.t("dlg.nodes.no_pubkey"))
            settings = self.service.settings
            trusted = [str(item) for item in getattr(settings, "trusted_observers", [])]
            blocked = [str(item) for item in getattr(settings, "blocked_observers", [])]
            pins = [str(item) for item in getattr(settings, "pinned_observer_keys", [])]
            if node_id not in trusted:
                trusted.append(node_id)
            key = node_key(address)
            blocked = [item for item in blocked if item != key]
            pin = f"{node_id}={pubkey}"
            pins = [
                item
                for item in pins
                if item.split("=", 1)[0].strip() != node_id
            ]
            pins.append(pin)
            settings.trusted_observers = trusted
            settings.blocked_observers = blocked
            settings.pinned_observer_keys = pins
            if getattr(settings, "attestation_trust_mode", "") != "pinned":
                settings.attestation_trust_mode = "pinned"
            self.service.save_settings()
            QMessageBox.information(
                self,
                i18n.t("dlg.nodes.observers_title"),
                i18n.t("dlg.nodes.pinned", node_id=node_id, pub=pubkey[:16]),
            )
        except Exception as exc:
            QMessageBox.warning(
                self, i18n.t("dlg.nodes.observers_title"), i18n.t("dlg.nodes.pin_failed", exc=exc)
            )
        self.refresh()

    def block_observer(self) -> None:
        """R12: добавить адрес узла в репутационный бан-лист наблюдателей."""
        from ..trust.reputation import node_key

        address = self._selected_address()
        if not address:
            return
        settings = self.service.settings
        key = node_key(address)
        trusted = [str(item) for item in getattr(settings, "trusted_observers", [])]
        blocked = [str(item) for item in getattr(settings, "blocked_observers", [])]
        trusted = [item for item in trusted if item != address and item != key]
        if key not in blocked:
            blocked.append(key)
        settings.trusted_observers = trusted
        settings.blocked_observers = blocked
        self.service.save_settings()
        QMessageBox.information(
            self, i18n.t("dlg.nodes.observers_title"), i18n.t("dlg.nodes.blocked", key=key)
        )
        self.refresh()

    def toggle_node(self) -> None:
        if self.service.layer_node.server:
            self.service.layer_node.stop()
        else:
            self.service.layer_node.start(port=self.service.settings.layer_node_port)
        self.btn_toggle.setText(
            i18n.t("dlg.nodes.stop_own") if self.service.layer_node.server else i18n.t("dlg.nodes.start_own")
        )


class HelpDialog(QDialog):
    """Небольшое окно справки с прокручиваемым текстом."""

    def __init__(self, title: str, text: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        fit_to_screen(self, 620, 480)
        self.setMinimumSize(420, 300)
        layout = QVBoxLayout(self)
        label = QLabel(text)
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(make_scroll_area(label), 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        buttons.clicked.connect(self.accept)
        layout.addWidget(buttons)


class WelcomeDialog(QDialog):
    """Первый запуск: компактно объясняет нагрузку и хранение данных.

    Продолжить можно только после явного согласия: TorrAi использует CPU, GPU,
    VRAM, ОЗУ, диск и сеть, а проверенные слои хранятся в ОЗУ и на HDD.
    """


    def __init__(self, service, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self.setWindowTitle(i18n.t("dlg.welcome.title"))
        fit_to_screen(self, 640, 460)
        self.setMinimumSize(460, 320)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        title = QLabel(i18n.t("dlg.welcome.heading"))
        title.setStyleSheet("font-weight: bold; font-size: 16px;")
        layout.addWidget(title)

        intro = QLabel(i18n.t("dlg.welcome.intro"))
        intro.setWordWrap(True)
        intro.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(intro)

        brief = QLabel(i18n.t("dlg.welcome.brief"))
        brief.setWordWrap(True)
        brief.setObjectName("hint")
        layout.addWidget(brief)

        quota_row = QHBoxLayout()
        quota_row.addWidget(QLabel(i18n.t("dlg.welcome.quota")))
        self.quota_spin = QSpinBox()
        self.quota_spin.setRange(1, 4096)
        self.quota_spin.setValue(int(float(getattr(service.settings, "quota_gb", 200) or 200)))
        self.quota_spin.setSuffix(i18n.t("dlg.gb_suffix"))
        quota_row.addWidget(self.quota_spin)
        quota_row.addStretch(1)
        layout.addLayout(quota_row)

        buttons_row = QHBoxLayout()
        btn_more = QPushButton(i18n.t("dlg.welcome.more"))
        btn_more.clicked.connect(self.show_details)
        buttons_row.addWidget(btn_more)
        buttons_row.addStretch(1)
        layout.addLayout(buttons_row)

        self.consent = QCheckBox(i18n.t("dlg.welcome.consent"))
        layout.addWidget(self.consent)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(i18n.t("dlg.welcome.continue"))
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(i18n.t("dlg.welcome.exit"))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.consent.toggled.connect(self._sync)
        self._sync(False)

    def _sync(self, checked: bool) -> None:
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(bool(checked))

    def show_details(self) -> None:
        HelpDialog(i18n.t("dlg.welcome.details_title"), i18n.t("dlg.welcome.details"), self).exec()

    @property
    def agreed(self) -> bool:
        return self.consent.isChecked()

    def accept(self) -> None:  # noqa: D102
        if not self.consent.isChecked():
            return
        settings = self.service.settings
        settings.quota_gb = float(self.quota_spin.value())
        settings.onboarding_accepted = True
        settings.hybrid_network = True
        settings.remote_nodes_allowed = True
        settings.discovery_enabled = True
        settings.layer_node_dht = True
        settings.webseeds_enabled = True
        try:
            self.service.save_settings()
        except Exception:
            pass
        super().accept()


class ConsentDialog(QDialog):
    """R3: explicit consent before public redistribution."""

    def __init__(self, name: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(i18n.t("dlg.consent.title"))
        fit_to_screen(self, 520, 260)
        self.setMinimumWidth(380)
        layout = QVBoxLayout(self)
        label = QLabel(i18n.t("dlg.consent.question", name=name))
        label.setWordWrap(True)
        layout.addWidget(label)
        self.consent = QCheckBox(i18n.t("dlg.consent.checkbox"))
        layout.addWidget(self.consent)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @property
    def agreed(self) -> bool:
        return self.consent.isChecked()


class IncompleteModelsDialog(QDialog):
    """Список недокаченных моделей и быстрые действия для докачки."""

    def __init__(self, service, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self.setWindowTitle(i18n.t("dlg.incomplete.title"))
        fit_to_screen(self, 980, 560)
        self.setMinimumSize(640, 360)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)

        hint = QLabel(i18n.t("dlg.incomplete.hint"))
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        root.addWidget(hint)

        self.table = QTableWidget(0, 10)
        self.table.setHorizontalHeaderLabels(
            [
                i18n.t("dlg.incomplete.h.name"),
                i18n.t("dlg.incomplete.h.readiness"),
                i18n.t("dlg.incomplete.h.missing"),
                i18n.t("dlg.incomplete.h.layers"),
                i18n.t("dlg.incomplete.h.network"),
                i18n.t("dlg.incomplete.h.status"),
                i18n.t("dlg.incomplete.h.priority"),
                i18n.t("dlg.incomplete.h.sources"),
                i18n.t("dlg.incomplete.h.tokens"),
                "Release ID",
            ]
        )
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, 10):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.table.doubleClicked.connect(self.heal_selected)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        root.addWidget(self.table, 1)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        buttons = QHBoxLayout()
        btn_help = QPushButton("?")
        btn_help.setFixedWidth(30)
        btn_help.setToolTip(i18n.t("dlg.incomplete.help_tip"))
        btn_help.clicked.connect(self.show_help)
        btn_refresh = QPushButton(i18n.t("dlg.incomplete.refresh"))
        btn_refresh.clicked.connect(self.refresh)
        btn_heal = QPushButton(i18n.t("dlg.incomplete.heal_selected"))
        btn_heal.clicked.connect(self.heal_selected)
        btn_heal_all = QPushButton(i18n.t("dlg.incomplete.heal_all"))
        btn_heal_all.clicked.connect(self.heal_all)
        btn_close = QPushButton(i18n.t("dlg.close"))
        btn_close.clicked.connect(self.accept)
        buttons.addWidget(btn_help)
        buttons.addWidget(btn_refresh)
        buttons.addWidget(btn_heal)
        buttons.addWidget(btn_heal_all)
        buttons.addStretch(1)
        buttons.addWidget(btn_close)
        root.addLayout(buttons)
        self.refresh()

    def show_help(self) -> None:
        QMessageBox.information(
            self, i18n.t("dlg.incomplete.help_title"), i18n.t("dlg.incomplete.help_body")
        )

    def _network_layers(self, entry) -> tuple[int, str, int, int]:
        try:
            peers = self.service.peers_for(entry)
        except Exception:
            peers = []
        layers: set[int] = set()
        sources: set[str] = set()
        for peer in peers:
            if not getattr(peer, "alive", True):
                continue
            layers.update(int(value) for value in peer.layers)
            layers.update(int(value) for value in peer.layers_memory)
            if peer.source:
                sources.add(str(peer.source))
        tokens = self.service.token_counters()
        return len(layers), ", ".join(sorted(sources)) or "—", tokens["requested"], tokens["served"]

    def _selected_release_id(self) -> str | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 9)
        return item.text().strip() if item else None

    def refresh(self) -> None:
        entries = self.service.incomplete_entries()
        self.table.setRowCount(len(entries))
        tokens = self.service.token_counters()
        local_layers = 0
        network_layers = 0
        for row, entry in enumerate(entries):
            missing = sum(1 for p in entry.pieces if p != PieceStatus.VERIFIED)
            remote, remote_sources, _, _ = self._network_layers(entry)
            network_layers += remote
            local_layers += entry.layers_ready
            sources = []
            if getattr(self.service.settings, "webseeds_enabled", True) and (
                entry.manifest.webseeds or getattr(self.service.settings, "webseed_urls", [])
            ):
                sources.append("web-seed")
            if getattr(self.service.settings, "layer_node_dht", False):
                sources.append("DHT")
            if remote:
                sources.append(i18n.t("dlg.incomplete.lan_clones"))
            sources.append("swarm")
            values = [
                entry.manifest.name,
                f"{entry.progress * 100:.1f}% ({human_size(entry.downloaded)} / {human_size(entry.manifest.total_size)})",
                str(missing),
                f"{entry.layers_ready}/{len(entry.manifest.layers)}",
                str(remote),
                entry.status.value,
                str(entry.priority),
                ", ".join(dict.fromkeys(sources)),
                f"{tokens['requested']}/{tokens['served']}",
                entry.id,
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                if col in (1, 2, 3, 4, 6, 8):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(row, col, item)
        if entries:
            self.status.setText(
                i18n.t(
                    "dlg.incomplete.status_some",
                    n=len(entries),
                    local=local_layers,
                    network=network_layers,
                    req=tokens["requested"],
                    served=tokens["served"],
                )
            )
            if self.table.currentRow() < 0:
                self.table.selectRow(0)
        else:
            self.status.setText(
                i18n.t(
                    "dlg.incomplete.status_none",
                    req=tokens["requested"],
                    served=tokens["served"],
                )
            )

    def _report_heal(self, result: dict[str, object]) -> str:
        fetched = list(result.get("webseed_layers", [])) + list(result.get("dht_layers", []))
        unique = ", ".join(str(i) for i in dict.fromkeys(fetched)) or i18n.t("dlg.incomplete.none_word")
        errors = result.get("errors") or []
        err_text = (
            f"; {i18n.t('dlg.incomplete.errors_word')}: {'; '.join(str(e) for e in errors)}"
            if errors
            else ""
        )
        return i18n.t(
            "dlg.incomplete.heal_report",
            release=result.get("release_id"),
            layers=unique,
            pct=float(result.get("progress", 0.0)) * 100,
            missing=result.get("missing_pieces", "?"),
            status=result.get("status", "?"),
            errors=err_text,
        )

    def heal_selected(self) -> None:
        release_id = self._selected_release_id()
        if not release_id:
            QMessageBox.information(self, i18n.t("dlg.incomplete.heal_title"), i18n.t("dlg.incomplete.select_model"))
            return
        try:
            result = self.service.heal_incomplete(release_id)
            self.status.setText(self._report_heal(result))
        except Exception as exc:
            QMessageBox.warning(self, i18n.t("dlg.incomplete.heal_title"), str(exc))
        self.refresh()

    def heal_all(self) -> None:
        entries = self.service.incomplete_entries()
        if not entries:
            self.refresh()
            return
        lines: list[str] = []
        for entry in entries:
            try:
                result = self.service.heal_incomplete(entry.id)
                lines.append(self._report_heal(result))
            except Exception as exc:
                lines.append(i18n.t("dlg.incomplete.error_line", release=entry.id, exc=exc))
        self.status.setText(i18n.t("dlg.incomplete.processed", n=len(lines)))
        QMessageBox.information(
            self,
            i18n.t("dlg.incomplete.heal_title"),
            "\n".join(lines[:12]) + ("\n…" if len(lines) > 12 else ""),
        )
        self.refresh()


class _CatalogSearchWorker(QThread):
    done = Signal(list)
    failed = Signal(str)

    def __init__(self, service, timeout: float = 2.0) -> None:
        super().__init__()
        self.service = service
        self.timeout = timeout
        self._cancel_event = threading.Event()
        self._supports_cancel = True
        try:
            parameters = inspect.signature(
                service.search_public_catalog
            ).parameters.values()
            self._supports_cancel = any(
                parameter.name == "cancel"
                or parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in parameters
            )
        except (TypeError, ValueError):
            pass

    def cancel(self) -> None:
        self._cancel_event.set()

    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self) -> None:  # pragma: no cover - UI thread boundary
        try:
            if self.cancelled():
                return
            if self._supports_cancel:
                entries = self.service.search_public_catalog(
                    timeout=self.timeout, cancel=self.cancelled
                )
            else:
                entries = self.service.search_public_catalog(timeout=self.timeout)
            if not self.cancelled():
                self.done.emit(entries)
        except Exception as exc:
            if not self.cancelled():
                self.failed.emit(str(exc))


class PublicCatalogDialog(QDialog):
    """PUB-01: поиск релизов, опубликованных в публичном каталоге DHT."""

    def __init__(self, service, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self._entries: list[dict] = []
        self._worker: _CatalogSearchWorker | None = None
        self.setWindowTitle(i18n.t("dlg.catalog.title"))
        fit_to_screen(self, 980, 560)
        self.setMinimumSize(640, 360)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)

        hint = QLabel(i18n.t("dlg.catalog.hint"))
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        root.addWidget(hint)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            [
                i18n.t("dlg.catalog.h.name"),
                i18n.t("dlg.catalog.h.size"),
                i18n.t("dlg.catalog.h.layers"),
                i18n.t("dlg.catalog.h.license"),
                i18n.t("dlg.catalog.h.signer"),
                i18n.t("dlg.catalog.h.status"),
            ]
        )
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, 6):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.table.doubleClicked.connect(self.add_selected)
        root.addWidget(self.table, 1)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        buttons = QHBoxLayout()
        self.btn_refresh = QPushButton(i18n.t("dlg.catalog.refresh"))
        self.btn_refresh.clicked.connect(self.start_search)
        self.btn_add = QPushButton(i18n.t("dlg.catalog.add"))
        self.btn_add.setEnabled(False)
        self.btn_add.clicked.connect(self.add_selected)
        btn_close = QPushButton(i18n.t("dlg.close"))
        btn_close.clicked.connect(self.accept)
        buttons.addWidget(self.btn_refresh)
        buttons.addWidget(self.btn_add)
        buttons.addStretch(1)
        buttons.addWidget(btn_close)
        root.addLayout(buttons)

    def _detach_worker(self) -> None:
        """ERR-14: отменить поиск и отвязать сигналы при закрытии диалога."""
        worker = self._worker
        self._worker = None
        if worker is None:
            return
        worker.cancel()
        for signal, slot in (
            (worker.done, self._on_results),
            (worker.failed, self._on_failed),
        ):
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass

    def done(self, result: int) -> None:
        self._detach_worker()
        super().done(result)

    def closeEvent(self, event) -> None:
        self._detach_worker()
        super().closeEvent(event)

    def _is_worker_running(self) -> bool:
        worker = self._worker
        if worker is None:
            return False
        try:
            return bool(worker.isRunning())
        except RuntimeError:
            # ERR-15: C++-объект QThread уже удалён после завершения потока.
            self._worker = None
            return False

    def start_search(self) -> None:
        if self._is_worker_running():
            return
        self.btn_refresh.setEnabled(False)
        self.btn_add.setEnabled(False)
        self.status.setText(i18n.t("dlg.catalog.searching"))
        worker = _CatalogSearchWorker(self.service)
        self._worker = worker
        worker.done.connect(self._on_results)
        worker.failed.connect(self._on_failed)
        keep_qthread_alive(worker)
        worker.start()

    def _on_failed(self, error: str) -> None:
        self._worker = None
        self._entries = []
        self.table.setRowCount(0)
        self.btn_refresh.setEnabled(True)
        self.status.setText(i18n.t("dlg.catalog.failed", exc=error))

    def _on_results(self, entries: list) -> None:
        self._worker = None
        self._entries = [dict(item) for item in entries if isinstance(item, dict)]
        self.table.setRowCount(len(self._entries))
        if not self._entries:
            self.status.setText(i18n.t("dlg.catalog.empty"))
        else:
            self.status.setText(i18n.t("dlg.catalog.found", n=len(self._entries)))
        self._fill_table()
        self.btn_refresh.setEnabled(True)
        self.btn_add.setEnabled(bool(self._entries))
        if self._entries:
            self.table.selectRow(0)

    def _fill_table(self) -> None:
        for row, entry in enumerate(self._entries):
            values = [
                str(entry.get("name", "")),
                human_size(int(entry.get("size", 0) or 0)),
                str(entry.get("layers", 0)),
                str(entry.get("license", "")),
                str(entry.get("signer", ""))[:16],
                i18n.t(
                    "dlg.catalog.status.local"
                    if entry.get("local")
                    else "dlg.catalog.status.remote"
                ),
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                if col in (1, 2):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(row, col, item)

    def _selected_entry(self) -> dict | None:
        row = self.table.currentRow()
        if 0 <= row < len(self._entries):
            return self._entries[row]
        return None

    def add_selected(self) -> None:
        entry = self._selected_entry()
        if entry is None:
            return
        release_id = str(entry.get("release_id", ""))
        if entry.get("local"):
            QMessageBox.information(
                self, i18n.t("dlg.catalog.title"), i18n.t("dlg.catalog.status.local")
            )
            return
        reply = QMessageBox.question(
            self,
            i18n.t("dlg.catalog.add"),
            i18n.t(
                "dlg.catalog.confirm",
                name=entry.get("name", release_id),
                signer=entry.get("signer", ""),
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            imported = self.service.import_catalog_release(release_id, trust_signer=True)
            fetched = self.service.download_from_dht(imported, max_layers=8, refresh=True)
            entry["local"] = True
            self._fill_table()
            QMessageBox.information(
                self,
                i18n.t("dlg.catalog.title"),
                i18n.t("dlg.catalog.added", layers=len(fetched)),
            )
        except Exception as exc:
            QMessageBox.warning(self, i18n.t("dlg.catalog.title"), str(exc))
