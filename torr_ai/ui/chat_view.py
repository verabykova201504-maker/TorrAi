from __future__ import annotations

import html
import time
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.autoconfig import context_for
from ..core.models import ChatParams, ChatSession, ModelStatus, TorrentEntry
from ..core.multimodal import ChatAttachment, MediaKind, ModelCapabilities, load_attachment
from ..inference.adapters import GenerationChunk
from ..inference.planner import build_plan
from . import i18n
from .theme import make_scroll_area


class StreamBridge(QObject):
    chunk = Signal(str)
    media = Signal(object)
    done = Signal(object)
    error = Signal(str)


class ChatView(QWidget):
    def __init__(self, service) -> None:
        super().__init__()
        self.service = service
        sessions = service.gateway.sessions()
        if sessions:
            loaded = service.gateway.session(sessions[0].id)
            self.session = loaded or sessions[0]
        else:
            # CHAT-01: без чатов не создаём скрытую сессию — показываем пустой
            # черновик и сохраняем его только при первом сообщении/«Новом чате».
            self.session = ChatSession(id="", title="", release_id="")
        self.handle = None
        self._pending_done = None
        self._answer = ""
        self._last_prompt = ""
        self._last_attachments: list[ChatAttachment] = []
        self._attachments: list[ChatAttachment] = []
        self._caps = ModelCapabilities()
        self._bubble: QLabel | None = None
        self.setAcceptDrops(True)
        self.bridge = StreamBridge()
        self.bridge.chunk.connect(self._append_token)
        self.bridge.media.connect(self._add_media)
        self.bridge.done.connect(self._finish)

        left = self._left_panel()
        center = self._center_panel()
        right = self._right_panel()
        left.setMinimumWidth(150)
        center.setMinimumWidth(280)
        right.setMinimumWidth(190)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(left)
        splitter.addWidget(center)
        splitter.addWidget(right)
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 4)
        splitter.setStretchFactor(2, 1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.addWidget(splitter)
        self.reload_sessions()
        self.reload_models()
        self._load_params()
        self._render_messages()
        from . import i18n as _i18n

        def _retranslate_all() -> None:
            self.btn_send.setText(_i18n.t("chat.send"))
            self.btn_stop.setText(_i18n.t("chat.stop"))
            self.btn_retry.setText(_i18n.t("chat.retry"))
            self.btn_retry.setToolTip(_i18n.t("chat.retry_tip"))
            self.btn_new.setText(_i18n.t("chat.new"))
            self.btn_delete.setText(_i18n.t("chat.delete_session"))
            self.btn_delete.setToolTip(_i18n.t("chat.delete_session_tip"))
            self.btn_unload.setText(_i18n.t("chat.unload"))
            self._lbl_sessions.setText(_i18n.t("chat.sessions"))
            self._lbl_model_title.setText(_i18n.t("chat.model_select"))
            self.input.setPlaceholderText(_i18n.t("chat.input_placeholder"))
            self.combo_task.setToolTip(_i18n.t("chat.task_tip"))
            self.btn_attach_image.setText(_i18n.t("chat.attach_image"))
            self.btn_attach_audio.setText(_i18n.t("chat.attach_audio"))
            self.btn_attach_file.setText(_i18n.t("chat.attach_file"))
            self.attachment_list.setToolTip(_i18n.t("chat.attach_tip"))
            self._caps_group.setTitle(_i18n.t("chat.caps_title"))
            self._params_group.setTitle(_i18n.t("chat.params_title"))
            self._params_hint.setText(_i18n.t("chat.params_hint"))
            for label, title_key, desc_key, auto in getattr(self, "_param_labels", []):
                label.setText(_i18n.t(title_key))
                label.setToolTip(_i18n.t(desc_key))
                auto.setText(_i18n.t("chat.auto"))
            for widget, key in (
                (self.auto_temp, "chat.p_temp_tip"),
                (self.auto_top_p, "chat.p_top_p_tip"),
                (self.auto_max, "chat.p_max_tip"),
                (self.auto_context, "chat.p_context_tip"),
                (self.auto_seed, "chat.p_seed_tip"),
                (self.spin_seed, "chat.seed_spin_tip"),
                (self.spin_priority, "chat.priority_tip"),
                (self._lbl_priority, "chat.priority_tip"),
            ):
                widget.setToolTip(_i18n.t(key))
            self._lbl_priority.setText(_i18n.t("chat.priority"))
            self.chk_local.setText(_i18n.t("dlg.local_only"))
            self.system.setPlaceholderText(_i18n.t("chat.system_placeholder"))
            self._lbl_system.setToolTip(_i18n.t("chat.system_placeholder"))
            self._route_group.setTitle(_i18n.t("chat.route_title"))
            self._route_hint.setText(_i18n.t("chat.route_hint"))
            self.btn_route_help.setToolTip(_i18n.t("chat.route_help_tip"))
            self.route_tree.setHeaderLabels(
                [_i18n.t("det.route.node"), _i18n.t("det.ph.layers"), _i18n.t("chat.route_latency")]
            )
            self._perf_group.setTitle(_i18n.t("chat.perf_title"))
            for label, key in getattr(self, "_perf_labels", []):
                label.setText(_i18n.t(key))
            self.btn_export.setText(_i18n.t("chat.export_button"))
            self._render_attachments()
            self._load_params()
            self.reload_models()

        self._retranslate_chat_buttons = _retranslate_all
        _i18n.subscribe(_retranslate_all)

    # ---------- panels ----------
    def _left_panel(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        self.btn_new = QPushButton(i18n.t("chat.new"))
        self.btn_new.clicked.connect(self.new_chat)
        self.btn_delete = QPushButton(i18n.t("chat.delete_session"))
        self.btn_delete.setToolTip(i18n.t("chat.delete_session_tip"))
        self.btn_delete.clicked.connect(self._delete_selected_session)
        buttons = QHBoxLayout()
        buttons.addWidget(self.btn_new, 1)
        buttons.addWidget(self.btn_delete)
        self.session_list = QListWidget()
        self.session_list.itemClicked.connect(self._select_session)
        self.session_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.session_list.customContextMenuRequested.connect(self._session_context_menu)
        self.model_combo = QComboBox()
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        self.lbl_model = QLabel(i18n.t("chat.model_none"))
        self.lbl_model.setWordWrap(True)
        self.lbl_mode_hint = QLabel("")
        self.lbl_mode_hint.setWordWrap(True)
        self.lbl_mode_hint.setObjectName("hint")
        self.btn_unload = QPushButton(i18n.t("chat.unload"))
        self.btn_unload.clicked.connect(self._unload)
        layout.addLayout(buttons)
        self._lbl_sessions = QLabel(i18n.t("chat.sessions"))
        layout.addWidget(self._lbl_sessions)
        layout.addWidget(self.session_list, 2)
        self._lbl_model_title = QLabel(i18n.t("chat.model_select"))
        layout.addWidget(self._lbl_model_title)
        layout.addWidget(self.model_combo)
        layout.addWidget(self.lbl_model)
        layout.addWidget(self.lbl_mode_hint)
        layout.addWidget(self.btn_unload)
        return w

    def _center_panel(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        self.lbl_no_model = QLabel()
        self.lbl_no_model.setWordWrap(True)
        self.lbl_no_model.setObjectName("hint")
        self.lbl_no_model.setVisible(False)
        layout.addWidget(self.lbl_no_model)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.messages_host = QWidget()
        self.messages_layout = QVBoxLayout(self.messages_host)
        self.messages_layout.addStretch(1)
        self.scroll.setWidget(self.messages_host)
        self.input = QPlainTextEdit()
        self.input.setPlaceholderText(i18n.t("chat.input_placeholder"))
        self.input.setMinimumHeight(64)
        self.input.setMaximumHeight(120)
        self.input.installEventFilter(self)
        from .theme import set_accessible

        set_accessible(self.input, "a11y.chat_input", "a11y.chat_input_desc")

        self.combo_task = QComboBox()
        self.combo_task.addItem(i18n.t("chat.task_chat"))
        self.combo_task.setItemData(0, "chat")
        self.combo_task.setToolTip(i18n.t("chat.task_tip"))
        self.btn_attach_image = QPushButton(i18n.t("chat.attach_image"))
        self.btn_attach_image.clicked.connect(lambda: self._pick_attachment(MediaKind.IMAGE))
        self.btn_attach_audio = QPushButton(i18n.t("chat.attach_audio"))
        self.btn_attach_audio.clicked.connect(lambda: self._pick_attachment(MediaKind.AUDIO))
        self.btn_attach_file = QPushButton(i18n.t("chat.attach_file"))
        self.btn_attach_file.clicked.connect(lambda: self._pick_attachment(MediaKind.FILE))
        tools = QHBoxLayout()
        tools.addWidget(self.combo_task)
        tools.addWidget(self.btn_attach_image)
        tools.addWidget(self.btn_attach_audio)
        tools.addWidget(self.btn_attach_file)
        tools.addStretch(1)

        self.attachment_list = QListWidget()
        self.attachment_list.setMaximumHeight(64)
        self.attachment_list.setToolTip(i18n.t("chat.attach_tip"))
        self.attachment_list.itemDoubleClicked.connect(self._remove_attachment)
        self.lbl_attach_hint = QLabel(i18n.t("chat.attach_none"))
        self.lbl_attach_hint.setObjectName("hint")

        row = QHBoxLayout()
        from . import i18n as _i18n

        self.btn_send = QPushButton(_i18n.t("chat.send"))
        self.btn_send.clicked.connect(self.send)
        self.btn_stop = QPushButton(_i18n.t("chat.stop"))
        self.btn_stop.setObjectName("danger")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop)
        self.btn_retry = QPushButton(_i18n.t("chat.retry"))
        self.btn_retry.setEnabled(False)
        self.btn_retry.setToolTip(i18n.t("chat.retry_tip"))
        self.btn_retry.clicked.connect(self.retry)
        self.lbl_state = QLabel(_i18n.t("status.ready"))
        row.addWidget(self.lbl_state, 1)
        row.addWidget(self.btn_retry)
        row.addWidget(self.btn_stop)
        row.addWidget(self.btn_send)
        layout.addWidget(self.scroll, 1)
        layout.addLayout(tools)
        layout.addWidget(self.lbl_attach_hint)
        layout.addWidget(self.attachment_list)
        layout.addWidget(self.input)
        layout.addLayout(row)
        return w

    def _right_panel(self) -> QWidget:
        w = QWidget()
        outer = QVBoxLayout(w)
        caps_group = QGroupBox(i18n.t("chat.caps_title"))
        self._caps_group = caps_group
        caps_layout = QVBoxLayout(caps_group)
        self.lbl_caps = QLabel("—")
        self.lbl_caps.setWordWrap(True)
        self.lbl_caps.setObjectName("hint")
        caps_layout.addWidget(self.lbl_caps)
        outer.addWidget(caps_group)

        group = QGroupBox(i18n.t("chat.params_title"))
        self._params_group = group
        grid = QGridLayout(group)
        grid.setContentsMargins(8, 8, 8, 8)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)
        grid.setColumnStretch(2, 1)

        hint = QLabel(i18n.t("chat.params_hint"))
        self._params_hint = hint
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        grid.addWidget(hint, 0, 0, 1, 4)

        self.auto_temp = QCheckBox(i18n.t("chat.auto"))
        self.auto_temp.setToolTip(i18n.t("chat.p_temp_tip"))
        self.spin_temp = QSlider(Qt.Orientation.Horizontal)
        self.spin_temp.setRange(0, 200)  # *0.01
        self.spin_temp.setSingleStep(5)
        self.spin_temp.setPageStep(10)
        self.lbl_temp = QLabel("0.70")
        self.lbl_temp.setMinimumWidth(58)
        self.lbl_temp.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._add_param_row(
            grid,
            1,
            "chat.p_temp",
            "chat.p_temp_desc",
            self.auto_temp,
            self.spin_temp,
            self.lbl_temp,
            self._sync_temp_label,
        )

        self.auto_top_p = QCheckBox(i18n.t("chat.auto"))
        self.auto_top_p.setToolTip(i18n.t("chat.p_top_p_tip"))
        self.spin_top_p = QSlider(Qt.Orientation.Horizontal)
        self.spin_top_p.setRange(0, 100)  # *0.01
        self.spin_top_p.setSingleStep(5)
        self.spin_top_p.setPageStep(10)
        self.lbl_top_p = QLabel("0.90")
        self.lbl_top_p.setMinimumWidth(58)
        self.lbl_top_p.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._add_param_row(
            grid,
            2,
            "Top-P",
            "chat.p_top_p_desc",
            self.auto_top_p,
            self.spin_top_p,
            self.lbl_top_p,
            self._sync_top_p_label,
        )

        self.auto_max = QCheckBox(i18n.t("chat.auto"))
        self.auto_max.setToolTip(i18n.t("chat.p_max_tip"))
        self.spin_max = QSlider(Qt.Orientation.Horizontal)
        self.spin_max.setRange(32, 32768)
        self.spin_max.setSingleStep(32)
        self.spin_max.setPageStep(256)
        self.lbl_max = QLabel("512")
        self.lbl_max.setMinimumWidth(58)
        self.lbl_max.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._add_param_row(
            grid,
            3,
            "chat.p_max",
            "chat.p_max_desc",
            self.auto_max,
            self.spin_max,
            self.lbl_max,
            self._sync_max_label,
        )

        self.auto_context = QCheckBox(i18n.t("chat.auto"))
        self.auto_context.setToolTip(i18n.t("chat.p_context_tip"))
        self.spin_context = QSlider(Qt.Orientation.Horizontal)
        self.spin_context.setRange(1024, 131072)
        self.spin_context.setSingleStep(1024)
        self.spin_context.setPageStep(4096)
        self.lbl_context = QLabel("8192")
        self.lbl_context.setMinimumWidth(58)
        self.lbl_context.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._add_param_row(
            grid,
            4,
            "chat.p_context",
            "chat.p_context_desc",
            self.auto_context,
            self.spin_context,
            self.lbl_context,
            self._sync_context_label,
        )

        self.auto_seed = QCheckBox(i18n.t("chat.auto"))
        self.auto_seed.setToolTip(i18n.t("chat.p_seed_tip"))
        self.spin_seed = QSpinBox()
        self.spin_seed.setRange(0, 2_000_000_000)
        self.spin_seed.setToolTip(i18n.t("chat.seed_spin_tip"))
        self.lbl_seed = QLabel(i18n.t("chat.seed_random"))
        self.lbl_seed.setMinimumWidth(58)
        self.lbl_seed.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._add_param_row(
            grid,
            5,
            "Seed",
            "chat.p_seed_desc",
            self.auto_seed,
            self.spin_seed,
            self.lbl_seed,
            self._sync_seed,
        )

        self.spin_priority = QSpinBox()
        self.spin_priority.setRange(0, 9)
        self.spin_priority.setValue(5)
        self.spin_priority.setToolTip(i18n.t("chat.priority_tip"))
        self.chk_local = QCheckBox(i18n.t("dlg.local_only"))
        self.system = QPlainTextEdit()
        self.system.setFixedHeight(56)
        self.system.setPlaceholderText(i18n.t("chat.system_placeholder"))
        lbl_priority = QLabel(i18n.t("chat.priority"))
        self._lbl_priority = lbl_priority
        lbl_priority.setToolTip(i18n.t("chat.priority_tip"))
        grid.addWidget(lbl_priority, 6, 0)
        grid.addWidget(self.spin_priority, 6, 1)
        grid.addWidget(self.chk_local, 7, 0, 1, 4)
        lbl_system = QLabel("System prompt")
        self._lbl_system = lbl_system
        lbl_system.setToolTip(self.system.placeholderText())
        grid.addWidget(lbl_system, 8, 0)
        grid.addWidget(self.system, 9, 0, 1, 4)
        outer.addWidget(group)

        route_group = QGroupBox(i18n.t("chat.route_title"))
        self._route_group = route_group
        route_layout = QVBoxLayout(route_group)
        route_header_row = QHBoxLayout()
        route_hint = QLabel(i18n.t("chat.route_hint"))
        self._route_hint = route_hint
        route_hint.setObjectName("hint")
        route_hint.setWordWrap(True)
        btn_route_help = QPushButton("?")
        self.btn_route_help = btn_route_help
        btn_route_help.setFixedWidth(30)
        btn_route_help.setToolTip(i18n.t("chat.route_help_tip"))
        btn_route_help.clicked.connect(self.show_route_help)
        route_header_row.addWidget(route_hint, 1)
        route_header_row.addWidget(btn_route_help)
        route_layout.addLayout(route_header_row)
        self.route_tree = QTreeWidget()
        self.route_tree.setHeaderLabels(
            [i18n.t("det.route.node"), i18n.t("det.ph.layers"), i18n.t("chat.route_latency")]
        )
        route_header = self.route_tree.header()
        route_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        route_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        route_header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.route_tree.setUniformRowHeights(True)
        route_layout.addWidget(self.route_tree)
        outer.addWidget(route_group)

        perf_group = QGroupBox(i18n.t("chat.perf_title"))
        self._perf_group = perf_group
        perf_layout = QFormLayout(perf_group)
        self.lbl_ttft = QLabel("—")
        self.lbl_tps = QLabel("—")
        self.lbl_tokens = QLabel("—")
        self.lbl_mode = QLabel(self.service.gateway.mode_label)
        self.lbl_network = QLabel(self.service.network_mode)
        self.lbl_network.setWordWrap(True)
        self.lbl_requested_tokens = QLabel("—")
        self.lbl_served_tokens = QLabel("—")
        self._perf_labels: list[tuple[object, str]] = []

        def _perf_row(key: str, widget) -> None:
            label = QLabel(i18n.t(key))
            self._perf_labels.append((label, key))
            perf_layout.addRow(label, widget)

        _perf_row("chat.perf_tokens_per_sec", self.lbl_tps)
        # First token: строка добавляется первой — порядок как раньше через вставку не нужен,
        # добавляем ttft-строку перед всеми через addRow в начало списка вручную ниже.
        perf_layout.insertRow(0, "First token:", self.lbl_ttft)
        _perf_row("chat.perf_answer_tokens", self.lbl_tokens)
        _perf_row("chat.perf_runtime", self.lbl_mode)
        _perf_row("chat.perf_network", self.lbl_network)
        _perf_row("chat.perf_requested", self.lbl_requested_tokens)
        _perf_row("chat.perf_served", self.lbl_served_tokens)
        outer.addWidget(perf_group)
        btn_export = QPushButton(i18n.t("chat.export_button"))
        self.btn_export = btn_export
        btn_export.clicked.connect(self.export)
        outer.addWidget(btn_export)
        outer.addStretch(1)
        area = make_scroll_area(w)
        area.setMinimumWidth(190)
        return area

    # ---------- helpers ----------

    def _add_param_row(
        self,
        grid: QGridLayout,
        row: int,
        title: str,
        description: str,
        auto: QCheckBox,
        control: QWidget,
        value_label: QLabel,
        sync,
    ) -> None:
        """Компактная строка параметра: имя · «Авто» · управление · значение.

        Описание живёт в подсказке, а не отдельной строкой — так блок настроек
        заметно ниже. Когда «Авто» включено, само управление скрывается:
        значение уже подставлено автоматически.
        """
        name = QLabel(i18n.t(title))
        name.setToolTip(i18n.t(description))
        name.setMinimumWidth(88)
        self.__dict__.setdefault("_param_labels", []).append((name, title, description, auto))
        auto.toggled.connect(lambda _checked: sync())
        if isinstance(control, (QSlider, QSpinBox)):
            control.valueChanged.connect(lambda _value: sync())
        grid.addWidget(name, row, 0)
        grid.addWidget(auto, row, 1)
        grid.addWidget(control, row, 2)
        grid.addWidget(value_label, row, 3)

    def _auto_values(self) -> dict:
        """Рекомендуемые значения «Авто», общие для подписей и отправки."""
        profile = str(getattr(self.service.settings, "resource_profile", "auto") or "auto")
        key = (profile, str(getattr(self.service.settings, "data_dir", "")))
        cached = getattr(self, "_auto_values_cache", None)
        if cached and cached[0] == key:
            return dict(cached[1])
        try:
            context, _, _ = context_for(profile, self.service.settings)
        except Exception:
            context = 8192
        context = max(1024, min(131072, int(context)))
        values = {
            "temperature": 0.7,
            "top_p": 0.9,
            "max_tokens": max(32, min(512, context // 2)),
            "context": context,
        }
        self._auto_values_cache = (key, values)
        return dict(values)

    @staticmethod
    def _set_slider_value(slider: QSlider, value: int) -> None:
        slider.blockSignals(True)
        slider.setValue(int(value))
        slider.blockSignals(False)

    def _sync_temp_label(self) -> None:
        auto = self.auto_temp.isChecked()
        if auto:
            self._set_slider_value(self.spin_temp, round(self._auto_values()["temperature"] * 100))
        self.spin_temp.setVisible(not auto)
        self.lbl_temp.setText(
            i18n.t("chat.auto_value", v=f"{self._auto_values()['temperature']:.2f}")
            if auto
            else f"{self.spin_temp.value() * 0.01:.2f}"
        )

    def _sync_top_p_label(self) -> None:
        auto = self.auto_top_p.isChecked()
        if auto:
            self._set_slider_value(self.spin_top_p, round(self._auto_values()["top_p"] * 100))
        self.spin_top_p.setVisible(not auto)
        self.lbl_top_p.setText(
            i18n.t("chat.auto_value", v=f"{self._auto_values()['top_p']:.2f}")
            if auto
            else f"{self.spin_top_p.value() * 0.01:.2f}"
        )

    def _sync_max_label(self) -> None:
        auto = self.auto_max.isChecked()
        if auto:
            self._set_slider_value(self.spin_max, int(self._auto_values()["max_tokens"]))
        self.spin_max.setVisible(not auto)
        self.lbl_max.setText(
            i18n.t("chat.auto_value", v=self._auto_values()["max_tokens"])
            if auto
            else str(int(self.spin_max.value()))
        )

    def _sync_context_label(self) -> None:
        auto = self.auto_context.isChecked()
        if auto:
            self._set_slider_value(self.spin_context, int(self._auto_values()["context"]))
        self.spin_context.setVisible(not auto)
        self.lbl_context.setText(
            i18n.t("chat.auto_value", v=self._auto_values()["context"])
            if auto
            else str(int(self.spin_context.value()))
        )

    def _sync_seed(self) -> None:
        auto = self.auto_seed.isChecked()
        self.spin_seed.setVisible(not auto)
        self.lbl_seed.setText(i18n.t("chat.seed_random") if auto else i18n.t("chat.seed_fixed"))
    def show_route_help(self) -> None:
        from .dialogs import HelpDialog

        HelpDialog(i18n.t("chat.route_help_title"), i18n.t("chat.route_help_body"), self).exec()

    def reload_models(self) -> None:
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        # Показываем все релизы, включая загружаемые и частично загруженные:
        # пользователь должен видеть выбранную модель и причину, по которой чат
        # ещё недоступен.
        entries = list(self.service.entries)
        for entry in entries:
            status_text = i18n.t(f"modelstatus.{entry.status.name.lower()}")
            label = f"{entry.manifest.name} — {status_text} ({entry.progress * 100:.0f}%)"
            self.model_combo.addItem(label, entry.id)
        if entries:
            ids = [entry.id for entry in entries]
            if self.session.release_id in ids:
                current = ids.index(self.session.release_id)
            else:
                # Не переключаем чат на только что начатую загрузку, если
                # текущая сессия ещё не привязана к релизу: сначала предлагаем
                # готовую и проверенную модель.
                current = next(
                    (
                        i
                        for i, entry in enumerate(entries)
                        if entry.progress >= 0.999
                        and entry.verification is not None
                        and entry.verification.ok
                    ),
                    0,
                )
            self.model_combo.setCurrentIndex(current)
            self.session.release_id = entries[current].id
        self.model_combo.blockSignals(False)
        entry = self.current_entry()
        if entry:
            plan = build_plan(entry, self.service.peers_for(entry), self.service.settings)
            self.lbl_model.setText(
                entry.manifest.name
                + "\n"
                + i18n.t(
                    "chat.model_status",
                    status=i18n.t(f"modelstatus.{entry.status.name.lower()}"),
                    ready=entry.layers_ready,
                    total=len(entry.manifest.layers),
                )
            )
            self.route_tree.clear()
            for hop in plan.route:
                self.route_tree.addTopLevelItem(
                    QTreeWidgetItem([hop.node, hop.layers, i18n.t("orch.ms", v=f"{hop.latency_ms:.1f}")])
                )
        else:
            self.lbl_model.setText(i18n.t("chat.no_models"))
            self.route_tree.clear()
        self._update_capabilities()
        self._update_availability()

    def current_entry(self) -> TorrentEntry | None:
        rid = self.model_combo.currentData() or self.session.release_id
        return self.service.entry(rid) if rid else None

    def _update_availability(self) -> None:
        """Без готовой модели чат неактивен и показывает понятную причину."""
        settings = self.service.settings
        mode = settings.inference_mode
        selected = self.current_entry()
        ready = (
            selected is not None
            and selected.progress >= 0.999
            and selected.verification is not None
            and selected.verification.ok
        )
        if mode == "distributed":
            enabled = bool(ready)
            if selected is None:
                reason = i18n.t("chat.avail_no_model")
            elif selected.progress < 0.999 or selected.status == ModelStatus.PARTIAL:
                reason = i18n.t(
                    "chat.avail_loading",
                    name=selected.manifest.name,
                    status=i18n.t(f"modelstatus.{selected.status.name.lower()}"),
                    pct=selected.progress * 100,
                )
            elif selected.verification is None or not selected.verification.ok:
                details = (
                    "; ".join(selected.verification.reasons[:2])
                    if selected.verification is not None
                    else i18n.t("chat.avail_no_check")
                )
                reason = i18n.t("chat.avail_unverified", name=selected.manifest.name, details=details)
            else:
                reason = ""
        elif mode == "llama-server":
            enabled = bool(
                bool(getattr(settings, "llama_server_path", ""))
                or self.service.gateway.runtime.active
            )
            reason = i18n.t("chat.avail_llama")
        else:
            enabled = bool(settings.inference_base_url and settings.inference_model)
            reason = i18n.t("chat.avail_openai")
        for widget in (
            self.input,
            self.combo_task,
            self.btn_attach_image,
            self.btn_attach_audio,
            self.btn_attach_file,
        ):
            widget.setEnabled(enabled)
        self.btn_send.setEnabled(enabled and self.handle is None)
        self.lbl_no_model.setVisible(not enabled)
        if not enabled:
            self.lbl_no_model.setText(reason)
        # DIST-08: режим виден до отправки, а не только по ответу.
        if mode == "distributed":
            probe = getattr(self.service.gateway, "real_forward_probe", None)
            try:
                is_real, why = probe(selected) if probe else (False, i18n.t("det.fd_noprobe"))
            except Exception:
                is_real, why = False, i18n.t("det.fd_probe_error")
            mode_text = (
                i18n.t("chat.mode_real")
                if is_real
                else i18n.t("chat.mode_unavailable", why=why)
            )
        elif mode == "llama-server":
            mode_text = i18n.t("chat.mode_llama")
        else:
            mode_text = i18n.t("chat.mode_openai")
        self.lbl_mode_hint.setText(mode_text)

    # ---------- адаптивные возможности ----------
    def _update_capabilities(self) -> None:
        caps = self.service.gateway.capabilities(self.current_entry())
        self._caps = caps
        self.lbl_caps.setText(" · ".join(caps.labels()) + f"  [{caps.source}]")
        self.btn_attach_image.setVisible(caps.vision or caps.image_output)
        self.btn_attach_audio.setVisible(caps.audio_input)
        self.btn_attach_file.setVisible(True)

        current = self.combo_task.currentData() or "chat"
        options = [("chat", i18n.t("chat.task_chat"))]
        if caps.image_output:
            options.append(("image", i18n.t("chat.task_image")))
        if caps.audio_output:
            options.append(("audio", i18n.t("chat.task_audio")))
        if caps.audio_input:
            options.append(("transcribe", i18n.t("chat.task_transcribe")))
        self.combo_task.blockSignals(True)
        self.combo_task.clear()
        for value, label in options:
            self.combo_task.addItem(label, value)
        index = self.combo_task.findData(current)
        self.combo_task.setCurrentIndex(index if index >= 0 else 0)
        self.combo_task.blockSignals(False)

    # ---------- drag & drop вложений (UI-05) ----------

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt API
        urls = event.mimeData().urls()
        if not urls:
            event.ignore()
            return
        event.acceptProposedAction()
        limit = int(getattr(self.service.settings, "max_attachment_mb", 32) or 32) * 1024 * 1024
        for url in urls:
            path = url.toLocalFile()
            if not path:
                continue
            suffix = Path(path).suffix.lower()
            if suffix in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
                kind = MediaKind.IMAGE
            elif suffix in (".wav", ".mp3", ".ogg", ".m4a", ".flac"):
                kind = MediaKind.AUDIO
            else:
                kind = MediaKind.FILE
            try:
                self._attachments.append(load_attachment(path, kind, max_bytes=limit))
            except (OSError, ValueError) as exc:
                notify = getattr(self.window(), "notify_error", None)
                if callable(notify):
                    notify(i18n.t("chat.attachment_title"), str(exc))
                else:
                    QMessageBox.warning(self, i18n.t("chat.attachment_title"), str(exc))
        self._render_attachments()

    def _pick_attachment(self, kind: str) -> None:
        filters = {
            MediaKind.IMAGE: f"{i18n.t('chat.flt_images')};;{i18n.t('chat.flt_all')}",
            MediaKind.AUDIO: f"{i18n.t('chat.flt_audio')};;{i18n.t('chat.flt_all')}",
            MediaKind.FILE: i18n.t("chat.flt_all"),
        }
        path, _ = QFileDialog.getOpenFileName(
            self, i18n.t("chat.attach_picker"), "", filters.get(kind, "*.*")
        )
        if not path:
            return
        limit = int(getattr(self.service.settings, "max_attachment_mb", 32) or 32) * 1024 * 1024
        try:
            attachment = load_attachment(path, kind, max_bytes=limit)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, i18n.t("chat.attachment_title"), str(exc))
            return
        self._attachments.append(attachment)
        self._render_attachments()

    def _render_attachments(self) -> None:
        self.attachment_list.clear()
        for index, attachment in enumerate(self._attachments):
            marker = {
                MediaKind.IMAGE: "🖼",
                MediaKind.AUDIO: "🎵",
                MediaKind.VIDEO: "🎬",
            }.get(attachment.kind, "📎")
            item = QListWidgetItem(f"{marker} {attachment.name}")
            item.setData(Qt.ItemDataRole.UserRole, index)
            item.setToolTip(i18n.t("chat.attach_tip"))
            self.attachment_list.addItem(item)
        self.lbl_attach_hint.setText(
            i18n.t("chat.attach_count", n=len(self._attachments))
            if self._attachments
            else i18n.t("chat.attach_none")
        )

    def _remove_attachment(self, item: QListWidgetItem) -> None:
        index = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(index, int) and 0 <= index < len(self._attachments):
            self._attachments.pop(index)
            self._render_attachments()

    def reload_sessions(self) -> None:
        self.session_list.clear()
        current = None
        for session in self.service.gateway.sessions():
            item = QListWidgetItem(session.title)
            item.setData(Qt.ItemDataRole.UserRole, session.id)
            self.session_list.addItem(item)
            if session.id == self.session.id:
                current = item
        if current:
            self.session_list.setCurrentItem(current)
        self.btn_delete.setEnabled(self.session_list.count() > 0)

    def _select_session(self, item: QListWidgetItem) -> None:
        self._open_session(item.data(Qt.ItemDataRole.UserRole))

    def _open_session(self, session_id: str) -> bool:
        session = self.service.gateway.session(session_id)
        if not session:
            return False
        self.session = session
        self._render_messages()
        self.reload_models()
        self._load_params()
        return True

    def _session_context_menu(self, pos) -> None:
        item = self.session_list.itemAt(pos)
        if not item:
            return
        menu = QMenu(self)
        open_action = menu.addAction(i18n.t("chat.open_action"))
        delete_action = menu.addAction(i18n.t("chat.delete_chat_action"))
        chosen = menu.exec(self.session_list.mapToGlobal(pos))
        if chosen == open_action:
            self._select_session(item)
        elif chosen == delete_action:
            self._delete_session(item.data(Qt.ItemDataRole.UserRole))

    def _delete_selected_session(self) -> None:
        item = self.session_list.currentItem()
        if item:
            self._delete_session(item.data(Qt.ItemDataRole.UserRole))

    def _delete_session(self, session_id: str | None) -> None:
        if not session_id:
            return
        session = next((s for s in self.service.gateway.sessions() if s.id == session_id), None)
        if not session:
            return
        answer = QMessageBox.question(
            self,
            i18n.t("chat.delete_title"),
            i18n.t("chat.delete_question", title=session.title),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        is_current = session.id == self.session.id
        if is_current and self.handle:
            # Prevents _finish() from saving the cancelled exchange into a deleted session.
            self.handle = None
            self._pending_done = None
            self._bubble = None
            self.btn_send.setEnabled(True)
            self.btn_stop.setEnabled(False)
            self.lbl_state.setText(i18n.t("status.ready"))
        self.service.gateway.delete_session(session_id)
        if is_current:
            remaining = self.service.gateway.sessions()
            if remaining:
                self._open_session(remaining[0].id)
            else:
                # CHAT-01: удаление последнего чата не должно создавать новый.
                keep_release = self.session.release_id
                self.session = ChatSession(id="", title="", release_id=keep_release)
                self.reload_models()
                self._render_messages()
                self._load_params()
        self.reload_sessions()

    def new_chat(self) -> None:
        self.session = self.service.gateway.new_session(self.session.release_id)
        self.reload_sessions()
        self._load_params()
        self._render_messages()

    def _ensure_session(self) -> None:
        """CHAT-01: пустой черновик становится чатом только при первом действии."""
        if self.session.id:
            return
        release_id = self.session.release_id or (self.model_combo.currentData() or "")
        self.session = self.service.gateway.new_session(release_id)
        self.reload_sessions()

    def _on_model_changed(self) -> None:
        rid = self.model_combo.currentData()
        if rid and rid != self.session.release_id:
            if not self.session.id:
                # Нет сохранённого чата — просто запоминаем выбор для черновика.
                self.session.release_id = rid
                self.reload_models()
                return
            # R17: changing model starts a new session
            self.session = self.service.gateway.new_session(rid)
            self.session.release_id = rid
            self.service.gateway.update_params(self.session, self._params())
            self.reload_sessions()
            self._load_params()
            self._render_messages()
            self.reload_models()

    def _unload(self) -> None:
        if entry := self.current_entry():
            self.service.set_runtime_loaded(entry.id, False)

    def _params(self) -> ChatParams:
        auto = self._auto_values()
        return ChatParams(
            temperature=float(auto["temperature"])
            if self.auto_temp.isChecked()
            else round(self.spin_temp.value() * 0.01, 2),
            top_p=float(auto["top_p"])
            if self.auto_top_p.isChecked()
            else round(self.spin_top_p.value() * 0.01, 2),
            max_tokens=int(auto["max_tokens"])
            if self.auto_max.isChecked()
            else int(self.spin_max.value()),
            context=int(auto["context"])
            if self.auto_context.isChecked()
            else int(self.spin_context.value()),
            system_prompt=self.system.toPlainText() or ChatParams().system_prompt,
            seed=-1 if self.auto_seed.isChecked() else int(self.spin_seed.value()),
            priority=self.spin_priority.value(),
            local_only=self.chk_local.isChecked()
            or not getattr(self.service.settings, "remote_nodes_allowed", True),
            auto_temperature=self.auto_temp.isChecked(),
            auto_top_p=self.auto_top_p.isChecked(),
            auto_max_tokens=self.auto_max.isChecked(),
            auto_context=self.auto_context.isChecked(),
            auto_seed=self.auto_seed.isChecked(),
        )

    def _load_params(self) -> None:
        p = self.session.params
        self.auto_temp.setChecked(getattr(p, "auto_temperature", True))
        self.spin_temp.setValue(int(round(float(p.temperature) * 100)))
        self._sync_temp_label()

        self.auto_top_p.setChecked(getattr(p, "auto_top_p", True))
        self.spin_top_p.setValue(int(round(float(p.top_p) * 100)))
        self._sync_top_p_label()

        self.auto_max.setChecked(getattr(p, "auto_max_tokens", True))
        self.spin_max.setValue(int(p.max_tokens))
        self._sync_max_label()

        self.auto_context.setChecked(getattr(p, "auto_context", True))
        self.spin_context.setValue(int(p.context))
        self._sync_context_label()

        self.auto_seed.setChecked(getattr(p, "auto_seed", True) or int(p.seed) < 0)
        self.spin_seed.setValue(max(0, int(p.seed)))
        self._sync_seed()

        self.spin_priority.setValue(int(getattr(p, "priority", 5)))
        self.chk_local.setChecked(p.local_only)
        self.system.setPlainText(p.system_prompt)

    def _render_messages(self) -> None:
        while self.messages_layout.count() > 1:
            item = self.messages_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        session = self.service.gateway.session(self.session.id)
        for message in session.messages if session else []:
            self._add_bubble(
                message.role,
                message.content,
                message.stats,
                message.attachments,
                message.media,
            )
        self.messages_layout.addStretch(1)

    def _media_widget(self, attachment: ChatAttachment, role: str) -> QWidget:
        host = QWidget()
        column = QVBoxLayout(host)
        column.setContentsMargins(4, 4, 4, 4)
        column.setSpacing(3)
        if attachment.kind == MediaKind.IMAGE:
            preview = QLabel()
            pixmap = QPixmap()
            if attachment.path:
                pixmap.load(attachment.path)
            if pixmap.isNull():
                pixmap.loadFromData(attachment.read_bytes())
            if pixmap.isNull():
                preview.setText(i18n.t("chat.image_unavailable"))
            else:
                preview.setPixmap(
                    pixmap.scaled(
                        360,
                        240,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
            column.addWidget(preview)
        elif attachment.kind == MediaKind.AUDIO:
            row = QHBoxLayout()
            row.addWidget(QLabel("🎵 " + attachment.name))
            btn = QPushButton(i18n.t("chat.open_button"))
            btn.setMaximumWidth(90)

            def play() -> None:
                if attachment.path and QUrl.fromLocalFile(attachment.path).isValid():
                    QDesktopServices.openUrl(QUrl.fromLocalFile(attachment.path))

            btn.clicked.connect(play)
            row.addWidget(btn)
            row.addStretch(1)
            column.addLayout(row)
        else:
            label = QLabel(f"📎 {attachment.name}")
            label.setWordWrap(True)
            column.addWidget(label)
        name = QLabel(attachment.name)
        name.setObjectName("hint")
        name.setWordWrap(True)
        column.addWidget(name)
        host.setObjectName("bubble_user" if role == "user" else "bubble_ai")
        return host

    def _add_bubble(
        self,
        role: str,
        text: str,
        stats=None,
        attachments: list[ChatAttachment] | None = None,
        media: list[ChatAttachment] | None = None,
    ) -> QLabel:
        host = QWidget()
        row = QHBoxLayout(host)
        row.setContentsMargins(0, 0, 0, 0)
        column = QWidget()
        inner = QVBoxLayout(column)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(4)

        bubble = QLabel(html.escape(text).replace("\n", "<br>"))
        bubble.setWordWrap(True)
        bubble.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        bubble.setObjectName("bubble_user" if role == "user" else "bubble_ai")
        inner.addWidget(bubble)
        if role == "user":
            # UI-05: изменить сообщение — подставить текст в поле ввода для повторной отправки.
            edit_btn = QPushButton(i18n.t("chat.edit_message"))
            edit_btn.setMaximumWidth(90)
            edit_btn.setObjectName("hint")
            edit_btn.clicked.connect(
                lambda _checked=False, content=text: (
                    self.input.setPlainText(content),
                    self.input.setFocus(),
                )
            )
            inner.addWidget(edit_btn)
        for attachment in attachments or []:
            inner.addWidget(self._media_widget(attachment, role))
        for attachment in media or []:
            inner.addWidget(self._media_widget(attachment, role))
        if stats:
            details = QLabel(
                i18n.t(
                    "chat.stats_line",
                    ttft=stats.ttft_ms,
                    tps=stats.tokens_per_sec,
                    tokens=stats.tokens,
                )
            )
            details.setObjectName("hint")
            inner.addWidget(details)

        max_width = max(240, self.messages_host.width() - 60) if self.messages_host.width() > 100 else 700
        column.setMaximumWidth(max_width)
        if role == "user":
            row.addStretch(1)
            row.addWidget(column)
        else:
            row.addWidget(column)
            row.addStretch(1)
        self.messages_layout.insertWidget(self.messages_layout.count() - 1, host)
        return bubble

    def _add_media(self, items: list[ChatAttachment]) -> None:
        if not self.handle:
            return
        for attachment in items or []:
            self.messages_layout.insertWidget(
                self.messages_layout.count() - 1, self._media_widget(attachment, "assistant")
            )
        self.scroll.verticalScrollBar().setValue(self.scroll.verticalScrollBar().maximum())

    # ---------- generation ----------
    def send(self) -> None:
        if self.handle:
            return
        task = self.combo_task.currentData() or "chat"
        prompt = self.input.toPlainText().strip()
        if not prompt:
            defaults = {
                "image": i18n.t("chat.default_image_prompt"),
                "audio": i18n.t("chat.default_audio_prompt"),
            }
            prompt = defaults.get(task, "")
            if not prompt:
                if task == "transcribe" and not any(
                    item.kind == MediaKind.AUDIO for item in self._attachments
                ):
                    QMessageBox.information(self, i18n.t("chat.transcribe_title"), i18n.t("chat.transcribe_text"))
                    return
                if not prompt:
                    return
        attachments = list(self._attachments)
        self._last_prompt = prompt
        self._last_attachments = attachments
        self.input.clear()
        self._attachments.clear()
        self._render_attachments()
        self._ensure_session()
        self.service.gateway.update_params(self.session, self._params())
        self._add_bubble("user", prompt, attachments=attachments)
        self._bubble = self._add_bubble("assistant", "")
        self._answer = ""
        from .i18n import t as _t

        self.lbl_state.setText(_t("status.generating"))
        self.btn_send.setEnabled(False)
        self.btn_retry.setEnabled(False)
        self.btn_stop.setEnabled(True)

        def on_chunk(chunk: GenerationChunk) -> None:
            self.bridge.chunk.emit(chunk.text)
            if chunk.media:
                self.bridge.media.emit(list(chunk.media))
            if chunk.done or chunk.stats:
                if self.handle is None:
                    # A refusal can be delivered before stream() returns the handle.
                    self._pending_done = chunk
                else:
                    self.bridge.done.emit(chunk)

        entry = self.current_entry()
        self.handle = self.service.gateway.stream(
            self.session,
            prompt,
            entry,
            self.service.inference_peers(entry),
            on_chunk,
            attachments,
            task,
            list(self.session.messages),
        )
        if self._pending_done is not None:
            pending, self._pending_done = self._pending_done, None
            self.bridge.done.emit(pending)

    def stop(self) -> None:
        if self.handle:
            self.handle.cancel()
            from .i18n import t as _t

            self.lbl_state.setText(_t("status.stopped"))

    def retry(self) -> None:
        """INFER-06: повторить последний запрос (промпт и вложения сохранены)."""
        if self.handle or not self._last_prompt:
            return
        self.input.setPlainText(self._last_prompt)
        self._attachments = list(getattr(self, "_last_attachments", []) or [])
        self._render_attachments()
        self.send()

    def _append_token(self, text: str) -> None:
        if not text or not self._bubble:
            return
        self._answer += text
        self._bubble.setText(html.escape(self._answer).replace("\n", "<br>"))
        self.scroll.verticalScrollBar().setValue(self.scroll.verticalScrollBar().maximum())

    def _finish(self, chunk: GenerationChunk) -> None:
        if not self.handle:
            return
        handle = self.handle
        self.handle = None
        self.service.gateway.save_exchange(
            self.session, self._last_prompt, self._answer, handle, self._last_attachments
        )
        if chunk.stats:
            self.lbl_ttft.setText(i18n.t("orch.ms", v=chunk.stats.ttft_ms))
            self.lbl_tps.setText(f"{chunk.stats.tokens_per_sec:.1f}")
            self.lbl_tokens.setText(str(chunk.stats.tokens))
            if self._bubble:
                details = QLabel(
                    i18n.t(
                        "chat.stats_line",
                        ttft=chunk.stats.ttft_ms,
                        tps=chunk.stats.tokens_per_sec,
                        tokens=chunk.stats.tokens,
                    )
                )
                details.setObjectName("hint")
                self.messages_layout.insertWidget(self.messages_layout.count() - 1, details)
        if handle.cancel_event.is_set():
            if self._bubble:
                self._bubble.setText(self._bubble.text() + i18n.t("chat.interrupted"))
        self.btn_send.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.btn_retry.setEnabled(bool(getattr(chunk, "error", False)) and bool(self._last_prompt))
        self.lbl_state.setText(i18n.t("status.ready"))
        self.reload_sessions()
        self._render_messages()
        self._bubble = None

    def export(self) -> None:
        session = self.service.gateway.session(self.session.id)
        if not session:
            return
        lines = [
            f"# {session.title}",
            i18n.t("chat.export_model_line", id=session.release_id),
            "",
        ]
        for message in session.messages:
            suffix = ""
            if message.attachments:
                suffix += i18n.t("chat.export_attachments") + ", ".join(
                    item.name for item in message.attachments
                )
            if message.media:
                suffix += i18n.t("chat.export_media") + ", ".join(item.name for item in message.media)
            lines.append(f"**{message.role}**: {message.content}{suffix}\n")
        from PySide6.QtWidgets import QFileDialog

        path, _ = QFileDialog.getSaveFileName(self, i18n.t("chat.export_title"), "chat.md", "Markdown (*.md)")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines))
            QMessageBox.information(self, i18n.t("chat.export_done_title"), i18n.t("chat.export_done"))

    def eventFilter(self, watched, event) -> bool:
        from PySide6.QtCore import QEvent
        from PySide6.QtGui import QKeyEvent

        # UI-09: Esc останавливает генерацию, когда она идёт.
        if (
            event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and event.key() == Qt.Key.Key_Escape
            and self.handle is not None
        ):
            self.stop()
            return True
        if watched is self.input and event.type() == QEvent.Type.KeyPress:
            if isinstance(event, QKeyEvent) and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    return False
                self.send()
                return True
        return super().eventFilter(watched, event)

    def refresh(self) -> None:
        self.reload_models()
        self.lbl_mode.setText(self.service.gateway.mode_label)
        self.lbl_network.setText(self.service.network_mode)
        tokens = self.service.token_counters()
        self.lbl_requested_tokens.setText(str(tokens["requested"]))
        self.lbl_served_tokens.setText(str(tokens["served"]))
        self._update_capabilities()
