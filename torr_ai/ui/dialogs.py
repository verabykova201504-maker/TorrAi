from __future__ import annotations

import hashlib
import json
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.models import FileInfo, Manifest, PieceStatus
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
        import hashlib

        from ..swarm.bep19 import MAX_TORRENT_BYTES, torrent_summary

        self.torrent_data = None
        raw = self.magnet.text().strip() or self.name.text()
        torrent_path = Path(raw).expanduser()
        if torrent_path.is_file():
            if torrent_path.stat().st_size > MAX_TORRENT_BYTES:
                raise ValueError("торрент-файл слишком большой")
            self.torrent_data = torrent_path.read_bytes()
            summary = torrent_summary(self.torrent_data)
            piece_size = summary.piece_size
            total = summary.total_size
            name = self.name.text().strip()
            if not name or name == "Локальная модель":
                name = summary.name
            infohash = summary.infohash
            magnet = f"magnet:?xt=urn:btih:{infohash}"
            release_id = "local/" + infohash[:12]
            files = summary.files
            webseeds = summary.webseeds  # BEP19 url-list из .torrent
            piece_hashes = summary.piece_hashes  # R1: хеши кусков попадают в подпись
            piece_hash_alg = "sha1"
        else:
            piece_size = self.piece_mb.value() * 1024 * 1024
            total = self.size.value() * 1024**3
            release_id = "local/" + hashlib.sha256(raw.encode()).hexdigest()[:12]
            infohash = hashlib.sha256(raw.encode()).hexdigest()[:40]
            name = self.name.text().strip()
            file_name = name.replace(" ", "_") + ".gguf"
            files = [FileInfo(file_name, total, 5, 0, max((total + piece_size - 1) // piece_size - 1, 0))]
            webseeds = []
            piece_hashes: list[str] = []
            piece_hash_alg = "sha256"
            magnet = self.magnet.text().strip() or f"magnet:?xt=urn:btih:{infohash}"
        return Manifest(
            release_id=release_id,
            name=name,
            family=self.family.text().strip(),
            license=self.license.text().strip(),
            total_size=total,
            piece_size=piece_size,
            files=files,
            layers=build_synthetic_layer_map(total, piece_size, self.layers.value()),
            infohash=infohash,
            magnet=magnet,
            piece_hashes=piece_hashes,
            piece_hash_alg=piece_hash_alg,
            webseeds=webseeds,
            description="Добавлено пользователем через диалог TorrAi",
        )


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
        self.consent.setWordWrap(True)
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
            "Показывает релизы, у которых ещё не все куски проверены локально. "
            "«Докачать» возобновляет загрузку и пробует Web-seed/BEP19 и DHT "
            "только для слоёв с SHA-256 из подписанного манифеста (R1)."
        )
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        root.addWidget(hint)

        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(
            [
                "Название",
                "Готовность",
                "Недостаёт кусков",
                "Слоёв",
                "Статус",
                "Приоритет",
                "Источники",
                "Release ID",
            ]
        )
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, 8):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.table.doubleClicked.connect(self.heal_selected)
        root.addWidget(self.table, 1)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        buttons = QHBoxLayout()
        btn_refresh = QPushButton("Обновить")
        btn_refresh.clicked.connect(self.refresh)
        btn_heal = QPushButton("Докачать выбранную")
        btn_heal.clicked.connect(self.heal_selected)
        btn_heal_all = QPushButton("Докачать все")
        btn_heal_all.clicked.connect(self.heal_all)
        btn_close = QPushButton("Закрыть")
        btn_close.clicked.connect(self.accept)
        buttons.addWidget(btn_refresh)
        buttons.addWidget(btn_heal)
        buttons.addWidget(btn_heal_all)
        buttons.addStretch(1)
        buttons.addWidget(btn_close)
        root.addLayout(buttons)
        self.refresh()

    def _selected_release_id(self) -> str | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 7)
        return item.text().strip() if item else None

    def refresh(self) -> None:
        entries = self.service.incomplete_entries()
        self.table.setRowCount(len(entries))
        for row, entry in enumerate(entries):
            missing = sum(1 for p in entry.pieces if p != PieceStatus.VERIFIED)
            sources = []
            if getattr(self.service.settings, "webseeds_enabled", True) and (
                entry.manifest.webseeds or getattr(self.service.settings, "webseed_urls", [])
            ):
                sources.append("web-seed")
            if getattr(self.service.settings, "layer_node_dht", False):
                sources.append("DHT")
            sources.append("swarm")
            values = [
                entry.manifest.name,
                f"{entry.progress * 100:.1f}% ({human_size(entry.downloaded)} / {human_size(entry.manifest.total_size)})",
                str(missing),
                f"{entry.layers_ready}/{len(entry.manifest.layers)}",
                entry.status.value,
                str(entry.priority),
                ", ".join(dict.fromkeys(sources)),
                entry.id,
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                if col in (1, 2, 3, 5):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(row, col, item)
        if entries:
            self.status.setText(f"Недокачанных моделей: {len(entries)}")
            if self.table.currentRow() < 0:
                self.table.selectRow(0)
        else:
            self.status.setText("Все модели докачаны: недостающих кусков не найдено.")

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
