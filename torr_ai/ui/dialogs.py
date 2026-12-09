from __future__ import annotations

import hashlib
import json
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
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
from .theme import fit_to_screen, human_size, make_scroll_area


class AddTorrentDialog(QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.torrent_data: bytes | None = None
        self.setWindowTitle("Добавить модель-торрент")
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
        self.magnet.setPlaceholderText("magnet:?xt=urn:btih:... ([A-Za-z0-9]{40}) или путь к .torrent")
        self.name = QLineEdit("Локальная модель")
        self.family = QLineEdit("llama")
        self.license = QLineEdit("Apache-2.0")
        self.size = QSpinBox()
        self.size.setRange(1, 4096)
        self.size.setValue(2)
        self.size.setSuffix(" ГБ")
        self.layers = QSpinBox()
        self.layers.setRange(1, 256)
        self.layers.setValue(32)
        self.piece_mb = QSpinBox()
        self.piece_mb.setRange(1, 128)
        self.piece_mb.setValue(16)
        self.piece_mb.setSuffix(" МБ")
        self.local_only = QCheckBox("Только локальные слои (R9)")

        layout.addRow("Magnet / файл:", self.magnet)
        layout.addRow("Название:", self.name)
        layout.addRow("Семейство:", self.family)
        layout.addRow("Лицензия:", self.license)
        layout.addRow("Размер:", self.size)
        layout.addRow("Слоёв:", self.layers)
        layout.addRow("Размер куска:", self.piece_mb)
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
                raise ValueError(
                    "Этот диалог принимает .torrent или magnet. "
                    "Для локального .gguf используйте мастер импорта («Добавить»)."
                )
            if torrent_path.stat().st_size > MAX_TORRENT_BYTES:
                raise ValueError("торрент-файл слишком большой")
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
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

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
                progress_cb=lambda data: self.progress.emit(data),
                cancel_cb=lambda: self._cancelled,
            )
            self.finished_ok.emit(entry)
        except Exception as exc:  # pragma: no cover - UI thread boundary
            self.failed.emit(str(exc))


class ImportModelUrlDialog(QDialog):
    """Упрощённый импорт модели по ссылке с лимитом места и прогрессом."""

    def __init__(self, service, parent=None, preset: dict | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self._preset = dict(preset or {})
        self.worker: _ImportUrlWorker | None = None
        self.result_entry = None
        self.setWindowTitle("Добавить модель по ссылке")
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
        self.url.setPlaceholderText("https://.../model.gguf")
        self.name = QLineEdit()
        self.name.setPlaceholderText("Например: Qwen2.5-7B-Instruct")
        self.space_gb = QSpinBox()
        self.space_gb.setRange(1, 4096)
        self.space_gb.setValue(16)
        self.space_gb.setSuffix(" ГБ")
        self.quantization = QLineEdit("Q4_K_M")
        self.piece_mb = QSpinBox()
        self.piece_mb.setRange(1, 128)
        self.piece_mb.setValue(16)
        self.piece_mb.setSuffix(" МБ")
        self.layers = QSpinBox()
        self.layers.setRange(1, 256)
        self.layers.setValue(24)
        self.auto_publish = QCheckBox("Опубликовать после загрузки и проверки")
        self.auto_publish.setChecked(True)

        layout.addRow("Ссылка на модель:", self.url)
        layout.addRow("Название:", self.name)
        layout.addRow("Лимит места:", self.space_gb)
        layout.addRow("Квантование:", self.quantization)
        layout.addRow("Размер куска:", self.piece_mb)
        layout.addRow("Слои:", self.layers)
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

        hint = QLabel(
            "Упрощённый сценарий: TorrAi скачает GGUF по ссылке, проверит лимит места, "
            "соберёт подписанный бандл, проверит куски и (по желанию) опубликует релиз. "
            "После публикации поделитесь magnet/.torrent со вторым ПК — он сможет докачать "
            "недостающие части и продолжить загрузку с того места, где остановился."
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        layout.addRow("", hint)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.status = QLabel("Ожидание")
        self.status.setWordWrap(True)
        layout.addRow("Прогресс:", self.progress)
        layout.addRow("Статус:", self.status)

        root.addWidget(make_scroll_area(content), 1)

        buttons = QHBoxLayout()
        self.start_btn = QPushButton("Скачать и подготовить")
        self.bg_btn = QPushButton("Загрузить в фоне")
        self.cancel_btn = QPushButton("Отмена")
        self.close_btn = QPushButton("Закрыть")
        self.close_btn.setEnabled(False)
        self.start_btn.clicked.connect(self.start)
        self.bg_btn.clicked.connect(self.start_background)
        self.cancel_btn.clicked.connect(self.cancel)
        self.close_btn.clicked.connect(self.accept)
        buttons.addStretch(1)
        buttons.addWidget(self.start_btn)
        buttons.addWidget(self.bg_btn)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.close_btn)
        root.addLayout(buttons)

    def _options(self) -> dict | None:
        url = self.url.text().strip()
        if not url:
            QMessageBox.warning(self, "TorrAi", "Укажите ссылку на модель")
            return None
        return {
            "url": url,
            "name": self.name.text().strip(),
            "max_size_gb": float(self.space_gb.value()),
            "quantization": self.quantization.text().strip() or "Q4_K_M",
            "piece_mb": int(self.piece_mb.value()),
            "layers": int(self.layers.value()),
            "auto_publish": self.auto_publish.isChecked(),
        }

    def start(self) -> None:
        options = self._options()
        if options is None:
            return
        self.start_btn.setEnabled(False)
        self.bg_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.close_btn.setEnabled(False)
        self.status.setText("Загрузка модели...")
        self.progress.setValue(0)
        self.worker = _ImportUrlWorker(self.service, options)
        self.worker.progress.connect(self._on_progress)
        self.worker.finished_ok.connect(self._on_done)
        self.worker.failed.connect(self._on_failed)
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
            allow_partial=True,
        )
        self.result_entry = None
        QMessageBox.information(
            self,
            "TorrAi",
            "Загрузка запущена в фоне. Модель появится в списке торрентов со статусом загрузки.",
        )
        self.accept()

    def cancel(self) -> None:
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            self.status.setText("Отмена...")
            self.cancel_btn.setEnabled(False)

    def _on_progress(self, data: dict) -> None:
        downloaded = int(data.get("downloaded", 0) or 0)
        total = int(data.get("total", 0) or 0)
        speed = float(data.get("speed", 0.0) or 0.0)
        if total > 0:
            self.progress.setRange(0, 100)
            self.progress.setValue(min(100, int(downloaded * 100 / total)))
            self.status.setText(
                f"Скачано {human_size(downloaded)} из {human_size(total)} ({human_size(speed)}/с)"
            )
        else:
            self.progress.setRange(0, 0)
            self.status.setText(f"Скачано {human_size(downloaded)} ({human_size(speed)}/с)")

    def _on_done(self, entry) -> None:
        self.result_entry = entry
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        magnet = getattr(getattr(entry, "manifest", None), "magnet", "")
        self.status.setText("Готово. Релиз добавлен в список моделей.")
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.close_btn.setEnabled(True)
        if magnet:
            # Magnet остаётся в логе/деталях релиза; окно закрываем после успешного импорта.
            try:
                self.service.log(f"Magnet для шаринга: {magnet}")
            except Exception:
                pass
        self.accept()

    def _on_failed(self, message: str) -> None:
        self.progress.setRange(0, 100)
        self.status.setText(f"Ошибка: {message}")
        self.start_btn.setEnabled(True)
        self.bg_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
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
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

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
                cancel_cb=lambda: self._cancelled,
            )
            self.finished_ok.emit(entry)
        except Exception as exc:  # pragma: no cover - UI thread boundary
            self.failed.emit(str(exc))


class _ImportSourcePage(QWizardPage):
    """Шаг 1 мастера: тип и источник с живой валидацией (MODEL-01)."""

    KINDS = [
        ("Ссылка (URL на .gguf)", "url"),
        ("Файл .gguf на диске", "file"),
        ("Файл .torrent", "torrent"),
        ("Magnet-ссылка", "magnet"),
    ]

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setTitle("Источник модели")
        self.setSubTitle("Выберите тип источника и укажите ссылку или путь к файлу.")
        layout = QFormLayout(self)
        self.kind = QComboBox()
        for label, value in self.KINDS:
            self.kind.addItem(label, value)
        self.source = QLineEdit()
        self.source.setPlaceholderText("https://…/model.gguf, путь к файлу или magnet:?xt=…")
        self.browse = QPushButton("Выбрать файл…")
        self.browse.clicked.connect(self._browse)
        self.hint = QLabel("Укажите источник")
        self.hint.setWordWrap(True)
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.addWidget(self.source, 1)
        row_layout.addWidget(self.browse)
        layout.addRow("Тип:", self.kind)
        layout.addRow("Источник:", row)
        layout.addRow("", self.hint)
        self._valid = False
        self.kind.currentIndexChanged.connect(self._validate)
        self.source.textChanged.connect(self._validate)
        self._validate()

    def kind_value(self) -> str:
        return str(self.kind.currentData() or "url")

    def _browse(self) -> None:
        kind = self.kind_value()
        caption = "Выберите файл модели"
        filt = "GGUF (*.gguf)"
        if kind == "torrent":
            caption = "Выберите .torrent файл"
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
            labels = dict(self.KINDS)
            label = next((text for text, value in self.KINDS if value == detected), detected)
            self.hint.setText(f"✓ Распознан тип: {label}")
        self.completeChanged.emit()

    def isComplete(self) -> bool:  # noqa: N802 - Qt API
        return self._valid


class _ImportReviewPage(QWizardPage):
    """Шаг 3 мастера: сводка перед импортом."""

    def __init__(self, wizard: "ImportWizardDialog", parent=None) -> None:
        super().__init__(parent)
        self._wizard = wizard
        self.setTitle("Проверка")
        self.setSubTitle("Проверьте параметры и нажмите «Готово».")
        layout = QVBoxLayout(self)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

    def initializePage(self) -> None:  # noqa: N802 - Qt API
        wizard = self._wizard
        options = wizard.options()
        lines = [
            f"Тип: {options['kind']}",
            f"Источник: {options['source']}",
        ]
        try:
            path = Path(options["source"]).expanduser()
            if path.is_file():
                lines.append(f"Размер: {human_size(path.stat().st_size)}")
            if options["kind"] == "torrent" and path.is_file():
                from ..swarm.bep19 import torrent_summary

                summary = torrent_summary(path.read_bytes())
                lines.append(f"Торрент: {summary.name}, файлов: {len(summary.files)}")
        except Exception as exc:
            lines.append(f"Предупреждение: {exc}")
        lines.extend(
            [
                f"Название: {options['name'] or '(автоматически)'}",
                f"Лицензия: {options['license']}",
                f"Квантование: {options['quantization']}",
                f"Слоёв: {options['layers']}, кусок: {options['piece_mb']} МБ",
            ]
        )
        if options["kind"] == "url":
            lines.append(f"Лимит места: {options['max_size_gb']:.1f} ГБ")
        self.summary.setText("\n".join(lines))


class ImportWizardDialog(QWizard):
    """Единый мастер импорта: URL / .gguf / .torrent / magnet (MODEL-01)."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Импорт модели")
        fit_to_screen(self, 680, 520)
        self.setMinimumSize(520, 400)

        self.source_page = _ImportSourcePage(self)
        self.addPage(self.source_page)

        details = QWizardPage(self)
        details.setTitle("Параметры")
        details.setSubTitle("Название, лицензия и нарезка модели.")
        form = QFormLayout(details)
        self.name = QLineEdit()
        self.name.setPlaceholderText("Например: TinyLlama-1.1B-Q4_K_M")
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
        self.piece_mb.setSuffix(" МБ")
        self.size_gb = QDoubleSpinBox()
        self.size_gb.setRange(0.01, 4096.0)
        self.size_gb.setValue(2.0)
        self.size_gb.setSuffix(" ГБ")
        self.max_size_gb = QDoubleSpinBox()
        self.max_size_gb.setRange(0.0, 4096.0)
        self.max_size_gb.setValue(16.0)
        self.max_size_gb.setSuffix(" ГБ")
        self.max_size_gb.setSpecialValueText("(без лимита)")
        self.allow_partial = QCheckBox("Разрешить частичную загрузку в пределах лимита (URL)")
        self.allow_partial.setChecked(True)
        self.auto_publish = QCheckBox("Опубликовать после загрузки и проверки")
        self.auto_publish.setChecked(True)
        form.addRow("Название:", self.name)
        form.addRow("Лицензия:", self.license)
        form.addRow("Квантование:", self.quantization)
        form.addRow("Слоёв:", self.layers)
        form.addRow("Размер куска:", self.piece_mb)
        form.addRow("Размер модели (magnet):", self.size_gb)
        form.addRow("Лимит места (URL):", self.max_size_gb)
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
    """Сборка локального бандла «модель + код агента»."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Собрать бандл: модель + код агента")
        fit_to_screen(self, 700, 680)
        self.setMinimumSize(480, 420)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        content = QWidget()
        layout = QFormLayout(content)
        layout.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)

        self.model_path = QLineEdit()
        self.model_path.setPlaceholderText("путь к .gguf")
        btn_model = QPushButton("…")
        btn_model.setMaximumWidth(32)
        btn_model.clicked.connect(self._pick_model)
        model_row = QHBoxLayout()
        model_row.addWidget(self.model_path)
        model_row.addWidget(btn_model)

        self.agent_path = QLineEdit()
        self.agent_path.setPlaceholderText("каталог с кодом агента")
        btn_agent = QPushButton("…")
        btn_agent.setMaximumWidth(32)
        btn_agent.clicked.connect(self._pick_agent)
        agent_row = QHBoxLayout()
        agent_row.addWidget(self.agent_path)
        agent_row.addWidget(btn_agent)

        self.agent_url = QLineEdit()
        self.agent_url.setPlaceholderText("или http(s)-ссылка на zip/tar архив агента")
        self.agent_sha256 = QLineEdit()
        self.agent_sha256.setPlaceholderText("обязательный SHA-256 архива (64 hex)")

        self.release_id = QLineEdit()
        self.release_id.setPlaceholderText("авто: local/bundle-…")
        self.name = QLineEdit("Локальный бандл")
        self.family = QLineEdit("bundle")
        self.license = QLineEdit("Apache-2.0")
        self.version = QLineEdit("1")
        self.agent_version = QLineEdit("1")
        self.quantization = QLineEdit("Q4_K_M")
        self.piece_mb = QSpinBox()
        self.piece_mb.setRange(1, 128)
        self.piece_mb.setValue(16)
        self.piece_mb.setSuffix(" МБ")
        self.layers = QSpinBox()
        self.layers.setRange(1, 256)
        self.layers.setValue(24)
        self.description = QLineEdit()

        layout.addRow("Файл модели:", model_row)
        layout.addRow("Каталог агента:", agent_row)
        layout.addRow("Ссылка на агента:", self.agent_url)
        layout.addRow("SHA-256 архива:", self.agent_sha256)
        layout.addRow("Release ID:", self.release_id)
        layout.addRow("Название:", self.name)
        layout.addRow("Семейство:", self.family)
        layout.addRow("Лицензия:", self.license)
        layout.addRow("Версия модели:", self.version)
        layout.addRow("Версия агента:", self.agent_version)
        layout.addRow("Квантование:", self.quantization)
        layout.addRow("Размер куска:", self.piece_mb)
        layout.addRow("Слоёв модели:", self.layers)
        layout.addRow("Описание:", self.description)
        hint = QLabel(
            "Пакер копирует модель в model/ и код в agent/, исключает .git, "
            "__pycache__, .env и приватные ключи, считает SHA-256 файлов, "
            "кусков и компонентов и подписывает манифест. Код агента можно "
            "указать локальным каталогом или ссылкой на zip/tar: ссылка "
            "скачивается только по http(s) и только при совпадении SHA-256. "
            "Код агента только распространяется и не запускается автоматически."
        )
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

    def _pick_model(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Файл модели", "", "GGUF (*.gguf);;Все файлы (*.*)"
        )
        if path:
            self.model_path.setText(path)

    def _pick_agent(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Каталог с кодом агента")
        if path:
            self.agent_path.setText(path)

    def options(self) -> dict:
        model_path = self.model_path.text().strip()
        agent_path = self.agent_path.text().strip()
        agent_url = self.agent_url.text().strip()
        agent_sha256 = self.agent_sha256.text().strip().lower()
        if not model_path:
            raise ValueError("укажите файл модели")
        if not Path(model_path).exists():
            raise ValueError(f"нет файла модели: {model_path}")
        if agent_url:
            if not agent_sha256:
                raise ValueError("для ссылки на агента укажите SHA-256 архива")
            if len(agent_sha256) != 64 or any(c not in "0123456789abcdef" for c in agent_sha256):
                raise ValueError("SHA-256 должен состоять из 64 hex-символов")
        elif not agent_path:
            raise ValueError("укажите каталог кода агента или ссылку на архив")
        elif not Path(agent_path).is_dir():
            raise ValueError(f"нет каталога агента: {agent_path}")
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
        self.setWindowTitle("Узлы слоёв (HMAC-SHA256)")
        fit_to_screen(self, 900, 640)
        self.setMinimumSize(560, 380)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        info = QLabel(
            f"Локальный узел: {service.layer_node.address or 'не запущен'} · "
            f"multicast {service.settings.discovery_multicast}:{service.settings.discovery_port} · "
            f"DHT BEP44: {'вкл' if service.settings.layer_node_dht else 'выкл'} · "
            f"доверие аттестаций: {getattr(service.settings, 'attestation_trust_mode', 'secret')} · "
            f"ключ наблюдателя: {str(getattr(service.settings, 'local_observer_pubkey', ''))[:12] or '—'} · "
            f"кредиты сидинга: {service.credit_balance:.2f}"
        )
        info.setWordWrap(True)
        layout.addWidget(info)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            [
                "Адрес",
                "Релиз",
                "Слои",
                "Был виден, с",
                "Источник",
                "Репутация",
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
        btn_refresh = QPushButton("Обновить")
        btn_refresh.clicked.connect(self.refresh)
        btn_probe = QPushButton("Проверить подпись узла")
        btn_probe.clicked.connect(self.probe)
        btn_forward = QPushButton("Проверить вычисление слоя")
        btn_forward.clicked.connect(self.forward)
        btn_gossip = QPushButton("⇄ Репутация")
        btn_gossip.clicked.connect(self.gossip)
        btn_verify = QPushButton("🛡 Проверить наблюдателя")
        btn_verify.clicked.connect(self.verify_observer_challenge)
        btn_pin = QPushButton("★ Закрепить наблюдателя")
        btn_pin.clicked.connect(self.pin_observer)
        btn_block = QPushButton("⛔ Блокировать наблюдателя")
        btn_block.clicked.connect(self.block_observer)
        self.btn_toggle = QPushButton("Остановить свой узел" if service.layer_node.server else "Запустить свой узел")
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
                "да" if info.get("tls") else "нет",
            ]
            for col, value in enumerate(values):
                self.table.setItem(row, col, QTableWidgetItem(value))

    def probe(self) -> None:
        selected = self.table.currentRow()
        nodes = [info["address"] for info in self.service.node_status()]
        if selected < 0 or selected >= len(nodes):
            QMessageBox.information(self, "Проверка", "Выберите узел в списке")
            return
        try:
            meta = self.service.remote_layers.probe(nodes[selected])
            QMessageBox.information(
                self, "Проверка", f"Подпись узла корректна (R12).\nnode_id: {meta.get('node_id')}\npubkey наблюдателя: {meta.get('observer_pubkey') or '—'}\nSHA-256 ответа: {meta.get('sha256', '')[:16]}…"
            )
        except Exception as exc:
            QMessageBox.warning(self, "Проверка", f"Узел отвергнут: {exc}")

    def forward(self) -> None:
        """Send a signed test activation to the selected node and verify its answer."""
        selected = self.table.currentRow()
        nodes = self.service.node_status()
        if selected < 0 or selected >= len(nodes):
            QMessageBox.information(self, "RPC", "Выберите узел в списке")
            return
        info = nodes[selected]
        try:
            index = int(info["layers"].split(",")[0].strip())
        except (ValueError, IndexError):
            QMessageBox.warning(self, "RPC", "Узел не объявил слои")
            return
        try:
            result = self.service.remote_layers.forward(info["address"], info["release"], index, [0.25, -0.5, 0.75])
            digest = hashlib.sha256(json.dumps(result).encode("utf-8")).hexdigest()[:16]
            QMessageBox.information(
                self,
                "RPC",
                f"Слой {index} вычислен узлом и проверен (R1/R12).\n"
                f"Активация: {result}\nSHA-256: {digest}…",
            )
        except Exception as exc:
            QMessageBox.warning(self, "RPC", f"Вычисление отклонено: {exc}")

    def gossip(self) -> None:
        """Забрать подписанные оценки репутации с известных узлов."""
        try:
            accepted = self.service.gossip_reputation()
            QMessageBox.information(
                self,
                "Репутация",
                f"Принято подписанных наблюдений: {accepted}\n"
                f"Режим доверия: {getattr(self.service.settings, 'attestation_trust_mode', 'secret')}, "
                f"кворум: {getattr(self.service.settings, 'attestation_quorum', 0)}. "
                "Источник оценивается по подписи Ed25519, спискам наблюдателей и времени, без консенсуса.",
            )
        except Exception as exc:
            QMessageBox.warning(self, "Репутация", f"Обмен не удался: {exc}")
        self.refresh()

    def _selected_address(self) -> str | None:
        nodes = [info["address"] for info in self.service.node_status()]
        selected = self.table.currentRow()
        if 0 <= selected < len(nodes):
            return nodes[selected]
        QMessageBox.information(self, "Наблюдатели", "Выберите узел в списке")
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
                    "Наблюдатель",
                    "Ключ наблюдателя подтверждён (R20)"
                    + (" и раздача релиза подтверждена (R23)" if release_id else "")
                    + ". Его голос учитывается при обмене репутацией, пока не истёк TTL.",
                )
            else:
                QMessageBox.warning(
                    self,
                    "Наблюдатель",
                    "Не подтверждён: нужен закреплённый наблюдатель с поддержкой "
                    "challenge и достаточной подтверждённой раздачей.",
                )
        except Exception as exc:
            QMessageBox.warning(self, "Наблюдатель", f"Проверка не удалась: {exc}")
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
                raise ValueError("узел не сообщил node_id")
            if not is_public_hex(pubkey):
                raise ValueError("узел не сообщил pubkey наблюдателя")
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
                "Наблюдатели",
                f"Закреплён наблюдатель {node_id}\npubkey: {pubkey[:16]}…",
            )
        except Exception as exc:
            QMessageBox.warning(self, "Наблюдатели", f"Не удалось закрепить: {exc}")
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
        QMessageBox.information(self, "Наблюдатели", f"Наблюдатель {key} заблокирован")
        self.refresh()

    def toggle_node(self) -> None:
        if self.service.layer_node.server:
            self.service.layer_node.stop()
        else:
            self.service.layer_node.start(port=self.service.settings.layer_node_port)
        self.btn_toggle.setText("Остановить свой узел" if self.service.layer_node.server else "Запустить свой узел")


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

    DETAILS = (
        "<b>Что делает TorrAi</b><br>"
        "Скачивает слои моделей по сети и запускает их локально. Слои, которые "
        "уже проверены по SHA-256, хранятся в кэше на диске. Горячие слои "
        "дополнительно загружаются в ОЗУ/VRAM, чтобы ускорить генерацию.<br><br>"
        "<b>Нагрузка на компьютер</b><br>"
        "• CPU/GPU — вычисления при генерации; во время простоя нагрузка "
        "снижается, модель может выгружаться.<br>"
        "• VRAM/ОЗУ — загруженные слои и KV-кэш; объём зависит от модели и "
        "контекста. Нехватка памяти приводит к выгрузке или отказу запуска.<br>"
        "• Диск — кэш проверенных слоёв и журналы. Квота ограничивает место; "
        "старые данные можно удалить в настройках.<br>"
        "• Сеть — LAN, DHT, пиры и web-seeds. TorrAi сам выбирает источник и "
        "перестраивает маршрут при сбое узла.<br><br>"
        "<b>ОЗУ и диск</b><br>"
        "ОЗУ ускоряет работу, но стирается при выключении или перезагрузке. "
        "Параллельно проверенная копия сохраняется на HDD, поэтому после "
        "перезапуска слои не нужно скачивать заново — они снова загружаются в ОЗУ "
        "с диска.<br><br>"
        "<b>Безопасность</b><br>"
        "Куски проверяются по SHA-1/SHA-256, манифесты — по Ed25519. "
        "Непроверенные данные не попадают в кэш и не раздаются. Канал узлов "
        "защищён TLS и HMAC, действуют квоты, карантин и правила репутации R1–R33."
    )

    def __init__(self, service, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self.setWindowTitle("Добро пожаловать в TorrAi")
        fit_to_screen(self, 640, 460)
        self.setMinimumSize(460, 320)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        title = QLabel("TorrAi — локальный ИИ в стиле BitTorrent")
        title.setStyleSheet("font-weight: bold; font-size: 16px;")
        layout.addWidget(title)

        intro = QLabel(
            "TorrAi хранит проверенные слои моделей на диске и загружает горячие "
            "слои в ОЗУ/VRAM. Сеть работает в едином гибридном режиме: "
            "<b>LAN + Интернет (DHT, пиры, web-seeds)</b>. Переключение источников "
            "и перестроение маршрута происходят автоматически."
        )
        intro.setWordWrap(True)
        intro.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(intro)

        brief = QLabel(
            "Нагрузка: CPU/GPU/VRAM/ОЗУ — вычисления и кэш; диск — проверенные "
            "слои и квоты; сеть — скачивание и раздача. ОЗУ ускоряет работу, но "
            "стирается при выключении; на HDD остаётся проверенная копия."
        )
        brief.setWordWrap(True)
        brief.setObjectName("hint")
        layout.addWidget(brief)

        buttons_row = QHBoxLayout()
        btn_more = QPushButton("Подробнее")
        btn_more.clicked.connect(self.show_details)
        buttons_row.addWidget(btn_more)
        buttons_row.addStretch(1)
        layout.addLayout(buttons_row)

        self.consent = QCheckBox(
            "Я понимаю возможную нагрузку на ПК и условия хранения данных в ОЗУ и на диске"
        )
        layout.addWidget(self.consent)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Продолжить")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Выход")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.consent.toggled.connect(self._sync)
        self._sync(False)

    def _sync(self, checked: bool) -> None:
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(bool(checked))

    def show_details(self) -> None:
        HelpDialog("Подробнее о нагрузке и данных", self.DETAILS, self).exec()

    @property
    def agreed(self) -> bool:
        return self.consent.isChecked()

    def accept(self) -> None:  # noqa: D102
        if not self.consent.isChecked():
            return
        settings = self.service.settings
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
        self.setWindowTitle("Публикация релиза")
        fit_to_screen(self, 520, 260)
        self.setMinimumWidth(380)
        layout = QVBoxLayout(self)
        label = QLabel(f"Опубликовать «{name}» в публичном каталоге?")
        label.setWordWrap(True)
        layout.addWidget(label)
        self.consent = QCheckBox("Я имею право распространять эти веса и понимаю, что они станут публичными")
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
        self.setWindowTitle("Помощь докачки моделей")
        fit_to_screen(self, 980, 560)
        self.setMinimumSize(640, 360)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)

        hint = QLabel(
            "Показывает релизы, у которых ещё не все куски проверены локально, "
            "и слои, которые уже видны в сети. «Докачать» возобновляет загрузку "
            "и пробует Web-seed/BEP19, DHT и клоны LAN только для слоёв с "
            "SHA-256 из подписанного манифеста (R1)."
        )
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        root.addWidget(hint)

        self.table = QTableWidget(0, 10)
        self.table.setHorizontalHeaderLabels(
            [
                "Название",
                "Готовность",
                "Недостаёт кусков",
                "Слоёв",
                "В сети",
                "Статус",
                "Приоритет",
                "Источники",
                "Токены ↓/↑",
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
        btn_help.setToolTip("Как работает докачка из сети")
        btn_help.clicked.connect(self.show_help)
        btn_refresh = QPushButton("Обновить")
        btn_refresh.clicked.connect(self.refresh)
        btn_heal = QPushButton("Докачать выбранную")
        btn_heal.clicked.connect(self.heal_selected)
        btn_heal_all = QPushButton("Докачать все")
        btn_heal_all.clicked.connect(self.heal_all)
        btn_close = QPushButton("Закрыть")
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
            self,
            "Докачка из сети",
            "Сначала TorrAi проверяет локальный кэш и куски торрента. "
            "Недостающие слои ищутся у пиров LAN, в DHT и по web-seeds. "
            "Скачанный слой принимается только при совпадении SHA-256 из "
            "подписанного манифеста (R1); иначе он не попадает в кэш и не "
            "раздаётся.\n\n"
            "«Запрошено из сети» — сколько токенов обработано удалёнными "
            "слоями; «Отдано в сеть» — сколько токенов ваш узел отдал другим. "
            "Если сеть недоступна, оставьте TorrAi включённым: клоны и "
            "репликация подтянутся автоматически.",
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
                sources.append("клоны LAN")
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
                f"Недокачанных моделей: {len(entries)} · локальных слоёв: "
                f"{local_layers} · слоёв видно в сети: {network_layers} · "
                f"запрошено из сети (токенов): {tokens['requested']} · "
                f"отдано в сеть (токенов): {tokens['served']}"
            )
            if self.table.currentRow() < 0:
                self.table.selectRow(0)
        else:
            self.status.setText(
                "Все модели докачаны: недостающих кусков не найдено. "
                f"Токенов запрошено: {tokens['requested']}, отдано: {tokens['served']}."
            )

    def _report_heal(self, result: dict[str, object]) -> str:
        fetched = list(result.get("webseed_layers", [])) + list(result.get("dht_layers", []))
        unique = ", ".join(str(i) for i in dict.fromkeys(fetched)) or "нет"
        errors = result.get("errors") or []
        err_text = f"; ошибки: {'; '.join(str(e) for e in errors)}" if errors else ""
        return (
            f"{result.get('release_id')}: слои {unique}, "
            f"прогресс {float(result.get('progress', 0.0)) * 100:.1f}%, "
            f"осталось кусков {result.get('missing_pieces', '?')}, "
            f"статус {result.get('status', '?')}{err_text}"
        )

    def heal_selected(self) -> None:
        release_id = self._selected_release_id()
        if not release_id:
            QMessageBox.information(self, "Докачка", "Выберите модель в списке")
            return
        try:
            result = self.service.heal_incomplete(release_id)
            self.status.setText(self._report_heal(result))
        except Exception as exc:
            QMessageBox.warning(self, "Докачка", str(exc))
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
                lines.append(f"{entry.id}: ошибка: {exc}")
        self.status.setText(f"Обработано моделей: {len(lines)}")
        QMessageBox.information(
            self,
            "Докачка",
            "\n".join(lines[:12]) + ("\n…" if len(lines) > 12 else ""),
        )
        self.refresh()
