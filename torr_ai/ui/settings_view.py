from __future__ import annotations

import json
from dataclasses import fields as dataclass_fields
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..core.autoconfig import (
    apply_auto_settings,
    auto_summary,
    context_for,
    llama_server_args,
    recommended,
    speed_limits,
)
from ..core.models import Settings
from ..core.multimodal import CAPABILITY_MODES
from ..core.rules import RULES
from . import i18n
from .theme import make_scroll_area

SECRET_SETTINGS_KEYS = {"mesh_secret"}


def export_settings_dict(settings: Settings) -> dict:
    """UI-06: настройки для экспорта без секретов."""
    return {
        field.name: getattr(settings, field.name)
        for field in dataclass_fields(Settings)
        if field.name not in SECRET_SETTINGS_KEYS
    }


def import_settings_dict(data: object, base: Settings) -> Settings:
    """UI-06: слить импортированный JSON поверх текущих настроек (секреты сохраняются)."""
    if not isinstance(data, dict):
        raise ValueError("settings file must contain a JSON object")
    allowed = {field.name for field in dataclass_fields(Settings)} - SECRET_SETTINGS_KEYS
    merged = export_settings_dict(base)
    # Секреты в экспорт не попадают, но текущие значения обязаны сохраниться:
    # без этого Settings(**merged) подставил бы дефолтный mesh_secret.
    for key in SECRET_SETTINGS_KEYS:
        merged[key] = getattr(base, key)
    for key, value in data.items():
        if key in allowed:
            merged[key] = value
    return Settings(**merged)


def validate_settings_paths(
    server_path: str, hdd_dir: str, ssd_dir: str, webseed_urls_text: str
) -> list[str]:
    """UI-06: проверка путей/URL перед сохранением; список проблем (пусто — ок)."""
    problems: list[str] = []
    server = str(server_path or "").strip()
    if server and not Path(server).is_file():
        problems.append(i18n.t("set.err_server_path", path=server))
    for directory in (hdd_dir, ssd_dir):
        value = str(directory or "").strip()
        if value and Path(value).is_file():
            problems.append(i18n.t("set.err_dir_is_file", path=value))
    for url in (item.strip() for item in str(webseed_urls_text or "").split(",")):
        if url and not url.lower().startswith(("http://", "https://")):
            problems.append(i18n.t("set.err_webseed_url", url=url))
    return problems



class SettingsView(QWidget):
    def __init__(self, service, main_window=None) -> None:
        super().__init__()
        self.service = service
        self.main_window = main_window
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        content = QWidget()
        form_all = QVBoxLayout(content)
        form_all.setContentsMargins(8, 8, 8, 8)
        form_all.setSpacing(10)
        s = service.settings

        # UI-01: подписи/группы регистрируются для живой смены языка.
        self._form_labels: list[tuple] = []
        self._search_rows: list[tuple] = []
        self._check_labels: list[tuple] = []
        self._combo_items: list[tuple] = []
        self._spin_suffixes: list[tuple] = []
        self._placeholders: list[tuple] = []
        self._group_titles: list[tuple] = []

        # ---------- простой режим ----------
        simple = QGroupBox(i18n.t("set.simple_title"))
        self._group_titles.append((simple, "set.simple_title"))
        simple_form = QFormLayout(simple)
        simple_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        simple_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        simple_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.chk_auto = QCheckBox(i18n.t("set.chk_auto"))
        self.chk_auto.setChecked(bool(getattr(s, "simple_mode", True)))
        self.simple_quota = QSpinBox()
        self.simple_quota.setRange(1, 4096)
        self.simple_quota.setValue(int(recommended(s)["quota_gb"]))
        self.simple_quota.setSuffix(i18n.t("set.simple_quota_gb"))
        self._spin_suffixes.append((self.simple_quota, "set.simple_quota_gb"))
        self.simple_speed = QComboBox()
        self.simple_speed.addItem(i18n.t("set.speed_auto"), "auto")
        self.simple_speed.addItem(i18n.t("set.speed_moderate"), "moderate")
        self.simple_speed.addItem(i18n.t("set.speed_slow"), "slow")
        self._combo_items.append(
            (self.simple_speed, [("auto", "set.speed_auto"), ("moderate", "set.speed_moderate"), ("slow", "set.speed_slow")])
        )
        self.simple_speed.setCurrentIndex(
            max(0, self.simple_speed.findData(getattr(s, "speed_profile", "auto")))
        )
        self.simple_resources = QComboBox()
        self.simple_resources.addItem(i18n.t("set.res_auto"), "auto")
        self.simple_resources.addItem(i18n.t("set.res_low"), "low")
        self.simple_resources.addItem(i18n.t("set.res_high"), "high")
        self._combo_items.append(
            (self.simple_resources, [("auto", "set.res_auto"), ("low", "set.res_low"), ("high", "set.res_high")])
        )
        self.simple_resources.setCurrentIndex(
            max(0, self.simple_resources.findData(getattr(s, "resource_profile", "auto")))
        )
        self.simple_mode = QComboBox()
        self.simple_mode.addItem(i18n.t("set.mode_openai"), "openai")
        self.simple_mode.addItem(i18n.t("set.mode_llama"), "llama-server")
        self.simple_mode.addItem(i18n.t("set.mode_distributed"), "distributed")
        self._combo_items.append(
            (
                self.simple_mode,
                [("openai", "set.mode_openai"), ("llama-server", "set.mode_llama"), ("distributed", "set.mode_distributed")],
            )
        )
        simple_mode_index = self.simple_mode.findData(s.inference_mode)
        self.simple_mode.setCurrentIndex(
            simple_mode_index if simple_mode_index >= 0 else self.simple_mode.findData("distributed")
        )
        self.simple_remote = QCheckBox(i18n.t("set.simple_remote"))
        self.simple_remote.setChecked(bool(getattr(s, "remote_nodes_allowed", True)))
        self.simple_api = QCheckBox(i18n.t("set.simple_api"))
        self.simple_api.setChecked(s.api_enabled)
        self.lbl_auto = QLabel()
        self.lbl_auto.setWordWrap(True)
        self.lbl_auto.setObjectName("hint")
        simple_form.addRow("", self.chk_auto)
        self._row(simple_form, "set.quota_place", self.simple_quota)
        self._row(simple_form, "set.speed", self.simple_speed)
        self._row(simple_form, "set.memory_context", self.simple_resources)
        self._row(simple_form, "set.mode_label", self.simple_mode)
        simple_form.addRow("", self.simple_remote)
        simple_form.addRow("", self.simple_api)
        security_row = QHBoxLayout()
        security_hint = QLabel(i18n.t("set.security_hint"))
        self._security_hint = security_hint
        security_hint.setWordWrap(True)
        security_hint.setObjectName("hint")
        btn_security = QPushButton("?")
        btn_security.setFixedWidth(30)
        btn_security.setToolTip(i18n.t("set.security_tip"))
        self._btn_security = btn_security
        btn_security.clicked.connect(self.show_security_help)
        security_row.addWidget(security_hint, 1)
        security_row.addWidget(btn_security)
        self._row(simple_form, "set.security_label", security_row)
        simple_form.addRow("", self.lbl_auto)
        form_all.addWidget(simple)

        self.advanced = QWidget()
        advanced_layout = QVBoxLayout(self.advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(10)

        net = QGroupBox(i18n.t("set.net_title"))
        self._group_titles.append((net, "set.net_title"))
        form = QFormLayout(net)
        self.listen = QSpinBox(); self.listen.setRange(1024, 65535); self.listen.setValue(s.listen_port)
        self.down = QSpinBox(); self.down.setRange(0, 1_000_000); self.down.setValue(s.download_limit_kbps); self.down.setSuffix(i18n.t("form.kbps_suffix"))
        self.up = QSpinBox(); self.up.setRange(0, 1_000_000); self.up.setValue(s.upload_limit_kbps); self.up.setSuffix(i18n.t("form.kbps_suffix"))
        self._spin_suffixes.append((self.down, "form.kbps_suffix"))
        self._spin_suffixes.append((self.up, "form.kbps_suffix"))
        self.peers = QSpinBox(); self.peers.setRange(1, 1000); self.peers.setValue(s.max_peers)
        self.quota = QSpinBox(); self.quota.setRange(1, 4096); self.quota.setValue(int(s.quota_gb)); self.quota.setSuffix(i18n.t("set.simple_quota_gb"))
        self._spin_suffixes.append((self.quota, "set.simple_quota_gb"))
        self.dht = QCheckBox(); self.dht.setChecked(s.enable_dht)
        self.upnp = QCheckBox(); self.upnp.setChecked(s.enable_upnp)
        self.webseed = QCheckBox(); self.webseed.setChecked(s.webseeds_enabled)
        self.require_layer_sha = QCheckBox(i18n.t("set.require_layer_sha"))
        self.require_layer_sha.setChecked(getattr(s, "require_layer_sha256", True))
        self._check_labels.append((self.require_layer_sha, "set.require_layer_sha"))
        self.webseed_urls = QLineEdit(", ".join(getattr(s, "webseed_urls", [])))
        self.webseed_urls.setPlaceholderText(i18n.t("set.webseed_urls_ph"))
        self._placeholders.append((self.webseed_urls, "set.webseed_urls_ph"))
        self.real = QCheckBox(i18n.t("set.use_libtorrent")); self.real.setChecked(s.use_real_libtorrent)
        self._check_labels.append((self.real, "set.use_libtorrent"))
        self.discovery = QCheckBox(i18n.t("set.discovery")); self.discovery.setChecked(s.discovery_enabled)
        self._check_labels.append((self.discovery, "set.discovery"))
        self.node_enabled = QCheckBox(i18n.t("set.be_node")); self.node_enabled.setChecked(s.layer_node_enabled)
        self._check_labels.append((self.node_enabled, "set.be_node"))
        self.node_tls = QCheckBox(i18n.t("set.node_tls")); self.node_tls.setChecked(s.layer_node_tls)
        self._check_labels.append((self.node_tls, "set.node_tls"))
        self.node_port = QSpinBox(); self.node_port.setRange(1024, 65535); self.node_port.setValue(s.layer_node_port)
        self.node_dht = QCheckBox(i18n.t("set.node_dht")); self.node_dht.setChecked(s.layer_node_dht)
        self._check_labels.append((self.node_dht, "set.node_dht"))
        self.rep_gossip = QCheckBox(i18n.t("set.rep_gossip")); self.rep_gossip.setChecked(getattr(s, "reputation_gossip_enabled", True))
        self._check_labels.append((self.rep_gossip, "set.rep_gossip"))
        self.node_dht_port = QSpinBox(); self.node_dht_port.setRange(1024, 65535); self.node_dht_port.setValue(s.layer_node_dht_port)
        self.node_host = QLineEdit(s.layer_node_host); self.node_host.setPlaceholderText(i18n.t("set.node_host_ph"))
        self._placeholders.append((self.node_host, "set.node_host_ph"))
        self.bootstrap = QLineEdit(s.dht_bootstrap_nodes)
        self.secret = QLineEdit(s.mesh_secret)
        self._row(form, "set.port", self.listen)
        self._row(form, "set.down_limit", self.down)
        self._row(form, "set.up_limit", self.up)
        self._row(form, "set.max_peers", self.peers)
        self._row(form, "set.disk_quota", self.quota)
        self._row(form, "set.dht_label", self.dht)
        self._row(form, "set.upnp_label", self.upnp)
        self._row(form, "set.webseeds_label", self.webseed)
        form.addRow("", self.require_layer_sha)
        self._row(form, "set.url_webseeds", self.webseed_urls)
        form.addRow("", self.real)
        form.addRow("", self.discovery)
        form.addRow("", self.node_enabled)
        form.addRow("", self.node_tls)
        self._row(form, "set.node_port", self.node_port)
        form.addRow("", self.node_dht)
        form.addRow("", self.rep_gossip)
        self._row(form, "set.dht_node_port", self.node_dht_port)
        self._row(form, "set.external_host", self.node_host)
        self._row(form, "set.dht_bootstrap", self.bootstrap)
        self._row(form, "set.net_secret", self.secret)
        advanced_layout.addWidget(net)

        disk = QGroupBox(i18n.t("set.disk_title"))
        self._group_titles.append((disk, "set.disk_title"))
        form_disk = QFormLayout(disk)
        self.tier = QComboBox()
        self.tier.addItem(i18n.t("set.tier_auto"), "auto")
        self.tier.addItem(i18n.t("set.tier_hdd"), "hdd")
        self.tier.addItem(i18n.t("set.tier_ssd"), "ssd")
        self._combo_items.append(
            (self.tier, [("auto", "set.tier_auto"), ("hdd", "set.tier_hdd"), ("ssd", "set.tier_ssd")])
        )
        self.tier.setCurrentIndex(
            max(0, self.tier.findData(getattr(s, "storage_tier", "auto")))
        )
        self.hdd_dir = QLineEdit(str(getattr(s, "data_dir_hdd", "") or ""))
        self.hdd_dir.setPlaceholderText(i18n.t("set.hdd_ph"))
        self._placeholders.append((self.hdd_dir, "set.hdd_ph"))
        btn_hdd = QPushButton("…")
        btn_hdd.setMaximumWidth(32)
        btn_hdd.clicked.connect(lambda: self._pick_dir(self.hdd_dir))
        hdd_row = QHBoxLayout(); hdd_row.addWidget(self.hdd_dir); hdd_row.addWidget(btn_hdd)
        self.ssd_dir = QLineEdit(str(getattr(s, "data_dir_ssd", "") or ""))
        self.ssd_dir.setPlaceholderText(i18n.t("set.ssd_ph"))
        self._placeholders.append((self.ssd_dir, "set.ssd_ph"))
        btn_ssd = QPushButton("…")
        btn_ssd.setMaximumWidth(32)
        btn_ssd.clicked.connect(lambda: self._pick_dir(self.ssd_dir))
        ssd_row = QHBoxLayout(); ssd_row.addWidget(self.ssd_dir); ssd_row.addWidget(btn_ssd)
        self.quota_hdd = QDoubleSpinBox()
        self.quota_hdd.setRange(0, 100_000)
        self.quota_hdd.setDecimals(0)
        self.quota_hdd.setValue(float(getattr(s, "quota_hdd_gb", 0.0) or 0.0))
        self.quota_hdd.setSuffix(i18n.t("set.quota_shared_suffix"))
        self._spin_suffixes.append((self.quota_hdd, "set.quota_shared_suffix"))
        self.quota_ssd = QDoubleSpinBox()
        self.quota_ssd.setRange(0, 100_000)
        self.quota_ssd.setDecimals(0)
        self.quota_ssd.setValue(float(getattr(s, "quota_ssd_gb", 0.0) or 0.0))
        self.quota_ssd.setSuffix(i18n.t("set.quota_shared_suffix"))
        self._spin_suffixes.append((self.quota_ssd, "set.quota_shared_suffix"))
        self.per_model_quota = QDoubleSpinBox()
        self.per_model_quota.setRange(0, 100_000)
        self.per_model_quota.setDecimals(0)
        self.per_model_quota.setValue(float(getattr(s, "per_model_quota_gb", 0.0) or 0.0))
        self.per_model_quota.setSuffix(i18n.t("set.quota_unlimited_suffix"))
        self._spin_suffixes.append((self.per_model_quota, "set.quota_unlimited_suffix"))
        self.download_queue = QCheckBox(i18n.t("set.download_queue"))
        self._check_labels.append((self.download_queue, "set.download_queue"))
        self.download_queue.setChecked(bool(getattr(s, "download_queue_enabled", True)))
        self.max_active_downloads = QSpinBox()
        self.max_active_downloads.setRange(0, 64)
        self.max_active_downloads.setValue(int(getattr(s, "max_active_downloads", 2) or 0))
        self.max_active_downloads.setSpecialValueText(i18n.t("set.no_limit"))
        self._spin_specials = [(self.max_active_downloads, "set.no_limit")]
        self._row(form_disk, "set.cache_dir", self.tier)
        self._row(form_disk, "set.hdd_dir", hdd_row)
        self._row(form_disk, "set.hdd_quota", self.quota_hdd)
        self._row(form_disk, "set.ssd_dir", ssd_row)
        self._row(form_disk, "set.ssd_quota", self.quota_ssd)
        self._row(form_disk, "set.per_release_limit", self.per_model_quota)
        form_disk.addRow("", self.download_queue)
        self._row(form_disk, "set.active_downloads", self.max_active_downloads)
        # ERR-13: осиротевшие каталоги кэша не видны в списке, но считаются
        # квотой; даём штатную очистку вместо ручного удаления папок.
        self.btn_clean_orphans = QPushButton(i18n.t("set.clean_orphans"))
        self.btn_clean_orphans.setToolTip(i18n.t("set.clean_orphans_hint"))
        self.btn_clean_orphans.clicked.connect(self._clean_orphan_cache)
        form_disk.addRow("", self.btn_clean_orphans)
        disk_hint = QLabel(i18n.t("set.disk_hint"))
        self._disk_hint = disk_hint
        disk_hint.setObjectName("hint")
        disk_hint.setWordWrap(True)
        form_disk.addRow("", disk_hint)
        advanced_layout.addWidget(disk)

        infer = QGroupBox(i18n.t("set.infer_title"))
        self._group_titles.append((infer, "set.infer_title"))
        form2 = QFormLayout(infer)
        self.mode = QComboBox()
        self.mode.addItems(["distributed", "openai", "llama-server"])
        if self.mode.findText(s.inference_mode) < 0:
            self.mode.setCurrentText("distributed")
        else:
            self.mode.setCurrentText(s.inference_mode)
        self.ui_language = QComboBox()
        self.ui_language.addItem("Русский", "ru")
        self.ui_language.addItem("English", "en")
        lang_index = self.ui_language.findData(str(getattr(s, "ui_language", "ru") or "ru"))
        if lang_index >= 0:
            self.ui_language.setCurrentIndex(lang_index)
        self.ui_theme = QComboBox()
        self.ui_theme.addItem(i18n.t("theme.dark"), "dark")
        self.ui_theme.addItem(i18n.t("theme.light"), "light")
        self.ui_theme.addItem(i18n.t("theme.system"), "system")
        self._combo_items.append(
            (self.ui_theme, [("dark", "theme.dark"), ("light", "theme.light"), ("system", "theme.system")])
        )
        theme_index = self.ui_theme.findData(str(getattr(s, "ui_theme", "dark") or "dark"))
        if theme_index >= 0:
            self.ui_theme.setCurrentIndex(theme_index)
        self.ui_font_scale = QDoubleSpinBox()
        self.ui_font_scale.setRange(0.8, 1.6)
        self.ui_font_scale.setSingleStep(0.1)
        self.ui_font_scale.setDecimals(1)
        self.ui_font_scale.setValue(float(getattr(s, "ui_font_scale", 1.0) or 1.0))
        self.ui_font_scale.setSuffix("×")
        self.base_url = QLineEdit(s.inference_base_url)
        self.runtime_timeout = QSpinBox()
        self.runtime_timeout.setRange(30, 3600)
        self.runtime_timeout.setValue(int(getattr(s, "runtime_request_timeout_ms", 300_000)) // 1000)
        self.runtime_timeout.setSuffix(i18n.t("form.sec_suffix"))
        self._spin_suffixes.append((self.runtime_timeout, "form.sec_suffix"))
        self.model_name = QLineEdit(s.inference_model)
        self.capabilities = QComboBox()
        self.capabilities.addItems(CAPABILITY_MODES)
        self.capabilities.setCurrentText(str(getattr(s, "capability_mode", "auto") or "auto"))
        self.gen_model = QLineEdit(str(getattr(s, "generation_model", "") or ""))
        self.gen_model.setPlaceholderText(i18n.t("set.gen_model_ph"))
        self._placeholders.append((self.gen_model, "set.gen_model_ph"))
        self.max_attach = QSpinBox()
        self.max_attach.setRange(1, 512)
        self.max_attach.setValue(int(getattr(s, "max_attachment_mb", 32) or 32))
        self.max_attach.setSuffix(i18n.t("dlg.mb_suffix"))
        self._spin_suffixes.append((self.max_attach, "dlg.mb_suffix"))
        self.server_path = QLineEdit(s.llama_server_path)
        btn_path = QPushButton("…")
        btn_path.setMaximumWidth(32)
        row = QHBoxLayout(); row.addWidget(self.server_path); row.addWidget(btn_path)
        btn_path.clicked.connect(self._pick_server)
        self.idle = QSpinBox(); self.idle.setRange(0, 240); self.idle.setValue(s.unload_idle_minutes)
        self.api_enabled = QCheckBox(); self.api_enabled.setChecked(s.api_enabled)
        self.api_port = QSpinBox(); self.api_port.setRange(1024, 65535); self.api_port.setValue(s.api_port)
        self.gpu_device = QSpinBox()
        self.gpu_device.setRange(-1, 32)
        self.gpu_device.setValue(int(getattr(s, "gpu_device", -1)))
        self.gpu_device.setSpecialValueText(i18n.t("set.auto_lower"))
        self._spin_specials.append((self.gpu_device, "set.auto_lower"))
        self.gpu_layers = QSpinBox()
        self.gpu_layers.setRange(-1, 512)
        self.gpu_layers.setValue(int(getattr(s, "gpu_layers", -1)))
        self.gpu_layers.setSpecialValueText(i18n.t("set.auto_lower"))
        self._spin_specials.append((self.gpu_layers, "set.auto_lower"))
        self.vram_budget = QDoubleSpinBox()
        self.vram_budget.setRange(0, 1024)
        self.vram_budget.setDecimals(1)
        self.vram_budget.setValue(float(getattr(s, "vram_budget_gb", 0.0) or 0.0))
        self.vram_budget.setSuffix(i18n.t("set.vram_suffix"))
        self._spin_suffixes.append((self.vram_budget, "set.vram_suffix"))
        self.tensor_split = QLineEdit(str(getattr(s, "tensor_split", "") or ""))
        self.tensor_split.setPlaceholderText(i18n.t("set.tensor_split_ph"))
        self._placeholders.append((self.tensor_split, "set.tensor_split_ph"))
        self.generation_queue = QCheckBox(i18n.t("set.generation_queue"))
        self._check_labels.append((self.generation_queue, "set.generation_queue"))
        self.generation_queue.setChecked(bool(getattr(s, "generation_queue_enabled", True)))
        self.max_generations = QSpinBox()
        self.max_generations.setRange(0, 64)
        self.max_generations.setValue(int(getattr(s, "max_concurrent_generations", 2) or 0))
        self.max_generations.setSpecialValueText(i18n.t("set.no_limit"))
        self._spin_specials.append((self.max_generations, "set.no_limit"))
        self.max_per_session = QSpinBox()
        self.max_per_session.setRange(0, 16)
        self.max_per_session.setValue(int(getattr(s, "max_concurrent_per_session", 1) or 0))
        self.max_per_session.setSpecialValueText(i18n.t("set.no_limit"))
        self._spin_specials.append((self.max_per_session, "set.no_limit"))
        self.remote_concurrency = QSpinBox()
        self.remote_concurrency.setRange(1, 64)
        self.remote_concurrency.setValue(int(getattr(s, "max_remote_layer_concurrency", 4) or 4))
        self._row(form2, "set.mode_label", self.mode)
        self._row(form2, "settings.language", self.ui_language)
        self._row(form2, "theme.label", self.ui_theme)
        self._row(form2, "a11y.font_scale", self.ui_font_scale)
        self._row(form2, "set.base_url", self.base_url)
        self._row(form2, "set.runtime_timeout", self.runtime_timeout)
        self._row(form2, "set.model_name", self.model_name)
        self._row(form2, "set.capabilities", self.capabilities)
        self._row(form2, "set.gen_model", self.gen_model)
        self._row(form2, "set.attach_limit", self.max_attach)
        self._row(form2, "set.llama_server", row)
        self._row(form2, "set.idle_unload", self.idle)
        self._row(form2, "set.local_api", self.api_enabled)
        self._row(form2, "set.api_port", self.api_port)
        self._row(form2, "set.gpu_device", self.gpu_device)
        self._row(form2, "set.gpu_layers", self.gpu_layers)
        self._row(form2, "set.vram_budget", self.vram_budget)
        self._row(form2, "set.tensor_split", self.tensor_split)
        form2.addRow("", self.generation_queue)
        self._row(form2, "set.concurrent_generations", self.max_generations)
        self._row(form2, "set.per_session", self.max_per_session)
        self._row(form2, "set.rpc_per_node", self.remote_concurrency)
        advanced_layout.addWidget(infer)

        trust = QGroupBox(i18n.t("set.trust_title"))
        self._group_titles.append((trust, "set.trust_title"))
        form3 = QFormLayout(trust)
        for form in (form, form2, form3):
            form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
            form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.local_only = QCheckBox(); self.local_only.setChecked(False)
        self.log_prompts = QCheckBox(); self.log_prompts.setChecked(s.log_prompts)
        self.credits_enabled = QCheckBox(); self.credits_enabled.setChecked(s.enable_credits)
        self.initial_credits = QDoubleSpinBox(); self.initial_credits.setRange(0.0, 1_000_000.0); self.initial_credits.setDecimals(2); self.initial_credits.setValue(s.initial_credits)
        self.credit_per_mb = QDoubleSpinBox(); self.credit_per_mb.setRange(0.0, 1000.0); self.credit_per_mb.setDecimals(3); self.credit_per_mb.setValue(s.credit_per_mb)
        self.credit_vouchers = QCheckBox(); self.credit_vouchers.setChecked(getattr(s, "credit_vouchers_enabled", False))
        self.credit_checkpoints = QCheckBox(); self.credit_checkpoints.setChecked(getattr(s, "credit_checkpoints_enabled", False))
        self.credit_spend_receipts = QCheckBox(); self.credit_spend_receipts.setChecked(getattr(s, "credit_spend_receipts_enabled", False))
        self.att_mode = QComboBox()
        self.att_mode.addItem(i18n.t("set.att_pinned"), "pinned")
        self.att_mode.addItem(i18n.t("set.att_secret"), "secret")
        self.att_mode.addItem(i18n.t("set.att_off"), "off")
        self._combo_items.append(
            (self.att_mode, [("pinned", "set.att_pinned"), ("secret", "set.att_secret"), ("off", "set.att_off")])
        )
        self.att_mode.setCurrentIndex(
            max(0, self.att_mode.findData(getattr(s, "attestation_trust_mode", "pinned")))
        )
        self.trusted_obs = QLineEdit(", ".join(getattr(s, "trusted_observers", [])))
        self.trusted_obs.setPlaceholderText(i18n.t("set.trusted_ph"))
        self._placeholders.append((self.trusted_obs, "set.trusted_ph"))
        self.blocked_obs = QLineEdit(", ".join(getattr(s, "blocked_observers", [])))
        self.blocked_obs.setPlaceholderText(i18n.t("set.blocked_ph"))
        self._placeholders.append((self.blocked_obs, "set.blocked_ph"))
        self.observer_keys = QLineEdit(", ".join(getattr(s, "pinned_observer_keys", [])))
        self.observer_keys.setPlaceholderText(i18n.t("set.keys_ph"))
        self._placeholders.append((self.observer_keys, "set.keys_ph"))
        self.att_max = QSpinBox(); self.att_max.setRange(0, 64); self.att_max.setValue(getattr(s, "attestation_max_observers", 8))
        self.att_quorum = QSpinBox(); self.att_quorum.setRange(0, 16); self.att_quorum.setValue(getattr(s, "attestation_quorum", 0))
        self.sybil_guard = QCheckBox(); self.sybil_guard.setChecked(getattr(s, "sybil_guard_enabled", True))
        self.challenge_ttl = QSpinBox(); self.challenge_ttl.setRange(1, 1440); self.challenge_ttl.setValue(getattr(s, "observer_challenge_ttl_minutes", 60))
        self.pow_bits = QSpinBox(); self.pow_bits.setRange(0, 16); self.pow_bits.setValue(max(0, min(16, getattr(s, "sybil_pow_bits", 0))))
        self.min_service = QDoubleSpinBox(); self.min_service.setRange(0.0, 100_000.0); self.min_service.setDecimals(2); self.min_service.setValue(getattr(s, "attestation_min_service_mb", 0.0))
        self.min_release_service = QDoubleSpinBox(); self.min_release_service.setRange(0.0, 100_000.0); self.min_release_service.setDecimals(4); self.min_release_service.setValue(getattr(s, "attestation_min_release_service_mb", 0.0))
        self.require_receipt = QCheckBox(); self.require_receipt.setChecked(getattr(s, "attestation_require_service_receipt", False))
        self.require_release = QCheckBox(); self.require_release.setChecked(getattr(s, "attestation_require_release", False))
        self.require_dht_source = QCheckBox(); self.require_dht_source.setChecked(getattr(s, "attestation_require_dht_source", False))
        self.require_signed_ads = QCheckBox(); self.require_signed_ads.setChecked(getattr(s, "require_signed_node_ads", False))
        self.self_certified_ids = QCheckBox(); self.self_certified_ids.setChecked(getattr(s, "require_self_certified_node_ids", False))
        self.directory_slots = QCheckBox(); self.directory_slots.setChecked(getattr(s, "directory_slots_enabled", False))
        self.allowed_releases = QLineEdit(", ".join(getattr(s, "attestation_allowed_releases", [])))
        self.allowed_releases.setPlaceholderText(i18n.t("set.allowed_ph"))
        self._placeholders.append((self.allowed_releases, "set.allowed_ph"))
        self.observer_source = QComboBox()
        self.observer_source.addItem(i18n.t("set.obs_independent"), "independent")
        self.observer_source.addItem(i18n.t("set.obs_derived"), "derived")
        self._combo_items.append(
            (self.observer_source, [("independent", "set.obs_independent"), ("derived", "set.obs_derived")])
        )
        self.observer_source.setCurrentIndex(
            max(
                0,
                self.observer_source.findData(
                    getattr(s, "observer_key_source", "independent")
                ),
            )
        )
        self.local_observer_key = QLabel(getattr(s, "local_observer_pubkey", "") or "—")
        self.local_observer_key.setWordWrap(True)
        self.keys = QLabel(", ".join(k[:12] for k in s.pinned_public_keys) or "—")
        self.keys.setWordWrap(True)
        self.blocked_releases_edit = QLineEdit(
            ", ".join(str(item) for item in (getattr(s, "blocked_releases", []) or []))
        )
        self.blocked_releases_edit.setPlaceholderText(i18n.t("set.blocked_releases_ph"))
        self._placeholders.append((self.blocked_releases_edit, "set.blocked_releases_ph"))
        self._row(form3, "set.blocked_releases", self.blocked_releases_edit)
        self._row(form3, "set.pinned_keys", self.keys)
        self._row(form3, "set.att_trust", self.att_mode)
        self._row(form3, "set.trusted_obs", self.trusted_obs)
        self._row(form3, "set.blocked_obs", self.blocked_obs)
        self._row(form3, "set.observer_keys", self.observer_keys)
        self._row(form3, "set.max_observers", self.att_max)
        self._row(form3, "set.observer_quorum", self.att_quorum)
        self._row(form3, "set.sybil_guard", self.sybil_guard)
        self._row(form3, "set.challenge_ttl", self.challenge_ttl)
        self._row(form3, "set.pow_bits", self.pow_bits)
        self._row(form3, "set.min_service", self.min_service)
        self._row(form3, "set.min_release_service", self.min_release_service)
        self._row(form3, "set.require_receipt", self.require_receipt)
        self._row(form3, "set.require_release", self.require_release)
        self._row(form3, "set.require_dht_source", self.require_dht_source)
        self._row(form3, "set.require_signed_ads", self.require_signed_ads)
        self._row(form3, "set.self_certified", self.self_certified_ids)
        self._row(form3, "set.directory_slots", self.directory_slots)
        self._row(form3, "set.allowed_releases", self.allowed_releases)
        self._row(form3, "set.observer_source", self.observer_source)
        self._row(form3, "set.local_observer_pubkey", self.local_observer_key)
        self._row(form3, "set.log_prompts", self.log_prompts)
        self._row(form3, "set.local_only_default", self.local_only)
        self._row(form3, "set.credits_enabled", self.credits_enabled)
        self._row(form3, "set.initial_balance", self.initial_credits)
        self._row(form3, "set.credit_per_mb", self.credit_per_mb)
        self._row(form3, "set.credit_vouchers", self.credit_vouchers)
        self._row(form3, "set.credit_checkpoints", self.credit_checkpoints)
        self._row(form3, "set.credit_spend_receipts", self.credit_spend_receipts)
        advanced_layout.addWidget(trust)

        security = QGroupBox(i18n.t("set.security_title"))
        self._group_titles.append((security, "set.security_title"))
        security_layout = QVBoxLayout(security)
        security_text = QLabel(i18n.t("set.security_text"))
        self._security_text = security_text
        security_text.setWordWrap(True)
        security_text.setObjectName("hint")
        security_layout.addWidget(security_text)
        btn_security_advanced = QPushButton(i18n.t("set.security_details"))
        self._btn_security_advanced = btn_security_advanced
        btn_security_advanced.clicked.connect(self.show_security_help)
        security_layout.addWidget(btn_security_advanced)
        advanced_layout.addWidget(security)

        form_all.addWidget(self.advanced)
        self.btn_advanced = QPushButton(i18n.t("set.advanced_show"))
        self.btn_advanced.clicked.connect(self._toggle_advanced)
        form_all.addWidget(self.btn_advanced)
        self.chk_auto.toggled.connect(self._toggle_auto)
        self.simple_quota.valueChanged.connect(self._simple_changed)
        for combo in (self.simple_speed, self.simple_resources, self.simple_mode):
            combo.currentIndexChanged.connect(self._simple_changed)
        for check in (self.simple_remote, self.simple_api):
            check.toggled.connect(self._simple_changed)
        self._toggle_auto(self.chk_auto.isChecked())

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText(i18n.t("set.search_placeholder"))
        self.search_edit.textChanged.connect(self._apply_settings_search)
        outer.addWidget(self.search_edit)
        outer.addWidget(make_scroll_area(content), 1)
        footer = QHBoxLayout()
        footer.setContentsMargins(8, 8, 8, 8)
        footer.addStretch(1)
        self.btn_reset = QPushButton(i18n.t("set.reset_auto"))
        self.btn_reset.clicked.connect(self._reset_auto)
        footer.addWidget(self.btn_reset)
        self.btn_export_settings = QPushButton(i18n.t("set.export"))
        self.btn_export_settings.clicked.connect(self.export_settings)
        footer.addWidget(self.btn_export_settings)
        self.btn_import_settings = QPushButton(i18n.t("set.import"))
        self.btn_import_settings.clicked.connect(self.import_settings)
        footer.addWidget(self.btn_import_settings)
        btn_save = QPushButton(i18n.t("set.save"))
        self.btn_save = btn_save
        btn_save.clicked.connect(self.save)
        footer.addWidget(btn_save)
        outer.addLayout(footer)
        i18n.subscribe(self._retranslate)

    # ---------- простой режим ----------
    def _row(self, form: QFormLayout, key: str, widget) -> None:
        """UI-01/UI-06: строка формы с подписью из словаря (живая смена языка + поиск)."""
        form.addRow(i18n.t(key), widget)
        row_index = form.rowCount() - 1
        label = form.itemAt(row_index, QFormLayout.ItemRole.LabelRole).widget()
        if label is not None:
            self._form_labels.append((label, key))
        self._search_rows.append((form, row_index, key))

    def _apply_settings_search(self, text: str) -> None:
        """UI-06: показать только строки настроек, подходящие под запрос."""
        needle = str(text or "").strip().lower()
        for form, row_index, key in self._search_rows:
            form.setRowVisible(row_index, not needle or needle in i18n.t(key).lower())

    def _retranslate(self) -> None:
        if hasattr(self, "search_edit"):
            self.search_edit.setPlaceholderText(i18n.t("set.search_placeholder"))
            self._apply_settings_search(self.search_edit.text())
        for label, key in self._form_labels:
            label.setText(i18n.t(key))
        for checkbox, key in self._check_labels:
            checkbox.setText(i18n.t(key))
        for combo, items in self._combo_items:
            current = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            for data, key in items:
                combo.addItem(i18n.t(key), data)
            index = combo.findData(current)
            if index >= 0:
                combo.setCurrentIndex(index)
            combo.blockSignals(False)
        for spin, key in self._spin_suffixes:
            spin.setSuffix(i18n.t(key))
        for spin, key in getattr(self, "_spin_specials", []):
            spin.setSpecialValueText(i18n.t(key))
        for widget, key in self._placeholders:
            widget.setPlaceholderText(i18n.t(key))
        for group, key in self._group_titles:
            group.setTitle(i18n.t(key))
        if hasattr(self, "_security_hint"):
            self._security_hint.setText(i18n.t("set.security_hint"))
        if hasattr(self, "_btn_security"):
            self._btn_security.setToolTip(i18n.t("set.security_tip"))
        if hasattr(self, "_disk_hint"):
            self._disk_hint.setText(i18n.t("set.disk_hint"))
        if hasattr(self, "btn_clean_orphans"):
            self.btn_clean_orphans.setText(i18n.t("set.clean_orphans"))
            self.btn_clean_orphans.setToolTip(i18n.t("set.clean_orphans_hint"))

        if hasattr(self, "btn_detect_host"):
            self.btn_detect_host.setText(i18n.t("set.detect_host"))
        if hasattr(self, "_security_text"):
            self._security_text.setText(i18n.t("set.security_text"))
        if hasattr(self, "_btn_security_advanced"):
            self._btn_security_advanced.setText(i18n.t("set.security_details"))
        if hasattr(self, "btn_reset"):
            self.btn_reset.setText(i18n.t("set.reset_auto"))
        if hasattr(self, "btn_save"):
            self.btn_save.setText(i18n.t("set.save"))
        self._toggle_auto(self.chk_auto.isChecked())
        self._refresh_auto_hint()

    def _toggle_auto(self, checked: bool) -> None:
        self.advanced.setVisible(not checked)
        self.btn_advanced.setText(
            i18n.t("set.advanced_show") if checked else i18n.t("set.advanced_hide")
        )
        self._refresh_auto_hint()

    def _toggle_advanced(self) -> None:
        showing = not self.advanced.isVisible()
        if showing:
            self._sync_advanced()
        self.chk_auto.setChecked(not showing)

    def _simple_changed(self, *_args) -> None:
        """Простые поля всегда видны: перенести их выбор в расширенные поля."""
        self._refresh_auto_hint()
        if self.advanced.isVisible():
            self._sync_advanced()

    def _sync_advanced(self) -> None:
        """Показать в дополнительных полях то, что выбрано в простой форме.

        Иначе выбор в простом режиме теряется, если пользователь открыл
        дополнительные настройки и нажал «Сохранить» — остаётся старый режим.
        """
        s = self.service.settings
        down, up = speed_limits(self.simple_speed.currentData() or "auto")
        _, _, idle = context_for(self.simple_resources.currentData() or "auto", s)
        self.quota.setValue(int(self.simple_quota.value() or s.quota_gb))
        self.down.setValue(down)
        self.up.setValue(up)
        self.peers.setValue(s.max_peers)
        self.idle.setValue(idle)
        self.api_enabled.setChecked(self.simple_api.isChecked())
        self.api_port.setValue(s.api_port)
        self.mode.setCurrentText(self.simple_mode.currentData() or s.inference_mode)
        self.capabilities.setCurrentText(s.capability_mode)
        self.local_only.setChecked(not self.simple_remote.isChecked())

    def _refresh_auto_hint(self) -> None:
        profile = self.simple_resources.currentData() or "auto"
        context, ngl, idle = context_for(profile, self.service.settings)
        rec = recommended(self.service.settings)
        quota = self.simple_quota.value() or int(rec["quota_gb"])
        speed = self.simple_speed.currentText()
        gpu = (
            i18n.t(
                "set.gpu_found",
                name=rec.get("gpu_name") or "—",
                vram=float(rec.get("vram_gb", 0) or 0),
            )
            if float(rec.get("vram_gb", 0) or 0) > 0
            else i18n.t("set.gpu_none")
        )
        self.lbl_auto.setText(
            i18n.t(
                "set.auto_hint",
                ram=f"{rec['ram_gb']:.1f}",
                gpu=gpu,
                quota=quota,
                disk=f"{rec['disk_gb']:.1f}",
                context=context,
                ngl=ngl,
                idle=idle,
                speed=speed,
            )
        )

    def _reset_auto(self) -> None:
        rec = recommended(self.service.settings)
        self.simple_quota.setValue(int(rec["quota_gb"]))
        self.simple_speed.setCurrentIndex(0)
        self.simple_resources.setCurrentIndex(0)
        self.simple_mode.setCurrentIndex(0)
        self.simple_remote.setChecked(True)
        self.simple_api.setChecked(True)
        self.chk_auto.setChecked(True)
        self.save()

    def show_security_help(self) -> None:
        from .dialogs import HelpDialog

        HelpDialog(i18n.t("set.security_help_title"), i18n.t("set.security_help"), self).exec()

    def _detect_external_host(self) -> None:
        """PUB-01: определить публичный IP и подставить в поле внешнего адреса."""
        import threading
        from PySide6.QtCore import QTimer

        self.btn_detect_host.setEnabled(False)

        def work() -> None:
            from ..core.net import detect_public_ip

            ip = detect_public_ip(timeout=2.0)

            def apply() -> None:
                self.btn_detect_host.setEnabled(True)
                self.btn_detect_host.setText(i18n.t("set.detect_host"))
                if ip:
                    self.node_host.setText(ip)
                else:
                    QMessageBox.information(
                        self, "TorrAi", i18n.t("set.detect_host_failed")
                    )

            QTimer.singleShot(0, self, apply)

        threading.Thread(target=work, daemon=True, name="torr-ai-detect-ip").start()

    def _pick_server(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, i18n.t("set.pick_server"))
        if path:
            self.server_path.setText(path)

    def _pick_dir(self, field: QLineEdit) -> None:
        path = QFileDialog.getExistingDirectory(self, i18n.t("set.pick_dir"))
        if path:
            field.setText(path)

    def _clean_orphan_cache(self) -> None:
        """ERR-13: удалить каталоги кэша без записей в БД (они занимают квоту)."""
        orphans = self.service.orphan_cache_dirs()
        if not orphans:
            QMessageBox.information(
                self,
                i18n.t("set.clean_orphans_title"),
                i18n.t("set.clean_orphans_none"),
            )
            return
        total = sum(size for _, size in orphans) / 1024**3
        answer = QMessageBox.question(
            self,
            i18n.t("set.clean_orphans_title"),
            i18n.t("set.clean_orphans_confirm", count=len(orphans), size=total),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        removed, freed = self.service.cleanup_orphan_cache()
        QMessageBox.information(
            self,
            i18n.t("set.clean_orphans_title"),
            i18n.t("set.clean_orphans_done", count=removed, size=freed / 1024**3),
        )

    def export_settings(self) -> None:
        """UI-06: экспорт настроек в JSON без секретов."""
        path, _ = QFileDialog.getSaveFileName(
            self, i18n.t("set.export_title"), "torrai-settings.json", "JSON (*.json)"
        )
        if not path:
            return
        try:
            Path(path).write_text(
                json.dumps(
                    export_settings_dict(self.service.settings),
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            QMessageBox.warning(self, i18n.t("set.error_title"), str(exc))
            return
        QMessageBox.information(self, i18n.t("set.auto_done_title"), i18n.t("set.export_done"))

    def import_settings(self) -> None:
        """UI-06: импорт настроек (секреты не перезаписываются), вкладка пересоздаётся."""
        path, _ = QFileDialog.getOpenFileName(self, i18n.t("set.import_title"), "", "JSON (*.json)")
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            imported = import_settings_dict(data, self.service.settings)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            QMessageBox.warning(
                self, i18n.t("set.error_title"), i18n.t("set.import_error", exc=exc)
            )
            return
        for field in dataclass_fields(Settings):
            setattr(self.service.settings, field.name, getattr(imported, field.name))
        self.service.gateway.set_mode(self.service.settings.inference_mode)
        self.service.set_upload_limit(self.service.settings.upload_limit_kbps)
        i18n.set_language(self.service.settings.ui_language)
        from .theme import apply_theme

        apply_theme(self.service.settings.ui_theme, self.service.settings.ui_font_scale)
        self.service.save_settings()
        window = self.main_window
        if window is not None and hasattr(window, "tabs"):
            index = window.tabs.indexOf(self)
            if index >= 0:
                i18n.unsubscribe(self._retranslate)
                fresh = SettingsView(self.service, window)
                window.tabs.removeTab(index)
                window.tabs.insertTab(index, fresh, i18n.t("tab.settings"))
                window.settings = fresh
                window.tabs.setCurrentWidget(fresh)
        QMessageBox.information(self, i18n.t("set.auto_done_title"), i18n.t("set.import_done"))

    def save(self) -> None:
        s = self.service.settings
        if self.chk_auto.isChecked():
            summary = apply_auto_settings(
                s,
                quota_gb=self.simple_quota.value(),
                speed=self.simple_speed.currentData() or "auto",
                resources=self.simple_resources.currentData() or "auto",
                mode=self.simple_mode.currentData() or "distributed",
                remote=self.simple_remote.isChecked(),
                api=self.simple_api.isChecked(),
            )
            self.service.gateway.set_mode(s.inference_mode)
            self.service.set_upload_limit(s.upload_limit_kbps)
            self.service.save_settings()
            self._refresh_auto_hint()
            QMessageBox.information(
                self,
                i18n.t("set.auto_done_title"),
                i18n.t("set.auto_done_body", summary=summary),
            )
            return
        problems = validate_settings_paths(
            self.server_path.text(),
            self.hdd_dir.text(),
            self.ssd_dir.text(),
            self.webseed_urls.text(),
        )
        if problems:
            QMessageBox.warning(self, i18n.t("set.error_title"), "\n".join(problems))
            return
        s.simple_mode = False
        s.speed_profile = self.simple_speed.currentData() or "auto"
        s.resource_profile = self.simple_resources.currentData() or "auto"
        s.remote_nodes_allowed = self.simple_remote.isChecked()
        s.listen_port = self.listen.value()
        s.download_limit_kbps = self.down.value()
        s.upload_limit_kbps = self.up.value()
        s.max_peers = self.peers.value()
        s.quota_gb = self.quota.value()
        s.storage_tier = self.tier.currentData() or "auto"
        s.data_dir_hdd = self.hdd_dir.text().strip()
        s.data_dir_ssd = self.ssd_dir.text().strip()
        s.quota_hdd_gb = self.quota_hdd.value()
        s.quota_ssd_gb = self.quota_ssd.value()
        s.per_model_quota_gb = self.per_model_quota.value()
        s.download_queue_enabled = self.download_queue.isChecked()
        s.max_active_downloads = self.max_active_downloads.value()
        s.enable_dht = self.dht.isChecked()
        s.enable_upnp = self.upnp.isChecked()
        s.webseeds_enabled = self.webseed.isChecked()
        s.require_layer_sha256 = self.require_layer_sha.isChecked()
        s.webseed_urls = [item.strip() for item in self.webseed_urls.text().split(",") if item.strip()]
        s.use_real_libtorrent = self.real.isChecked()
        s.discovery_enabled = self.discovery.isChecked()
        s.layer_node_enabled = self.node_enabled.isChecked()
        s.layer_node_tls = self.node_tls.isChecked()
        s.layer_node_port = self.node_port.value()
        s.layer_node_dht = self.node_dht.isChecked()
        s.reputation_gossip_enabled = self.rep_gossip.isChecked()
        s.layer_node_dht_port = self.node_dht_port.value()
        s.layer_node_host = self.node_host.text().strip()
        s.dht_bootstrap_nodes = self.bootstrap.text().strip()
        s.mesh_secret = self.secret.text()
        s.inference_mode = self.mode.currentText()
        s.ui_language = str(self.ui_language.currentData() or "ru")
        s.ui_theme = str(self.ui_theme.currentData() or "dark")
        s.ui_font_scale = float(self.ui_font_scale.value())
        s.inference_base_url = self.base_url.text()
        s.runtime_request_timeout_ms = self.runtime_timeout.value() * 1000
        s.inference_model = self.model_name.text()
        s.capability_mode = self.capabilities.currentText() or "auto"
        s.generation_model = self.gen_model.text().strip()
        s.max_attachment_mb = self.max_attach.value()
        s.llama_server_path = self.server_path.text()
        s.unload_idle_minutes = self.idle.value()
        s.api_enabled = self.api_enabled.isChecked()
        s.api_port = self.api_port.value()
        s.gpu_device = self.gpu_device.value()
        s.gpu_layers = self.gpu_layers.value()
        s.vram_budget_gb = self.vram_budget.value()
        s.tensor_split = self.tensor_split.text().strip()
        s.generation_queue_enabled = self.generation_queue.isChecked()
        s.max_concurrent_generations = self.max_generations.value()
        s.max_concurrent_per_session = self.max_per_session.value()
        s.max_remote_layer_concurrency = self.remote_concurrency.value()
        s.llama_server_args = llama_server_args(s, base=s.llama_server_args)
        s.log_prompts = self.log_prompts.isChecked()
        s.enable_credits = self.credits_enabled.isChecked()
        s.initial_credits = self.initial_credits.value()
        s.credit_per_mb = self.credit_per_mb.value()
        s.credit_vouchers_enabled = self.credit_vouchers.isChecked()
        s.credit_checkpoints_enabled = self.credit_checkpoints.isChecked()
        s.credit_spend_receipts_enabled = self.credit_spend_receipts.isChecked()
        s.attestation_trust_mode = self.att_mode.currentData() or "pinned"
        s.trusted_observers = [item.strip() for item in self.trusted_obs.text().split(",") if item.strip()]
        s.blocked_observers = [item.strip() for item in self.blocked_obs.text().split(",") if item.strip()]
        s.pinned_observer_keys = [item.strip() for item in self.observer_keys.text().split(",") if item.strip()]
        s.attestation_max_observers = self.att_max.value()
        s.attestation_quorum = self.att_quorum.value()
        s.sybil_guard_enabled = self.sybil_guard.isChecked()
        s.observer_challenge_ttl_minutes = self.challenge_ttl.value()
        s.sybil_pow_bits = self.pow_bits.value()
        s.attestation_min_service_mb = self.min_service.value()
        s.attestation_min_release_service_mb = self.min_release_service.value()
        s.attestation_require_service_receipt = self.require_receipt.isChecked()
        s.attestation_require_release = self.require_release.isChecked()
        s.attestation_require_dht_source = self.require_dht_source.isChecked()
        s.require_signed_node_ads = self.require_signed_ads.isChecked()
        s.require_self_certified_node_ids = self.self_certified_ids.isChecked()
        s.directory_slots_enabled = self.directory_slots.isChecked()
        s.attestation_allowed_releases = [
            item.strip()
            for item in self.allowed_releases.text().split(",")
            if item.strip()
        ]
        s.blocked_releases = [
            item.strip()
            for item in self.blocked_releases_edit.text().split(",")
            if item.strip()
        ]
        s.observer_key_source = self.observer_source.currentData() or "independent"
        self.service.gateway.set_mode(s.inference_mode)
        self.service.set_upload_limit(s.upload_limit_kbps)
        from . import i18n as _i18n
        from .theme import apply_theme

        _i18n.set_language(s.ui_language)
        apply_theme(s.ui_theme, s.ui_font_scale)
        self.service.save_settings()
        QMessageBox.information(self, i18n.t("set.auto_done_title"), i18n.t("set.saved_body"))


class RulesView(QWidget):
    def __init__(self) -> None:
        super().__init__()
        from PySide6.QtWidgets import QLabel, QScrollArea

        area = QScrollArea()
        content = QLabel("\n\n".join(f"<b>{key}</b> — {html_escape(value)}" for key, value in RULES.items()))
        content.setTextFormat(Qt.TextFormat.RichText)
        content.setWordWrap(True)
        area.setWidget(content)
        area.setWidgetResizable(True)
        layout = QVBoxLayout(self)
        layout.addWidget(area)


def html_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
