from __future__ import annotations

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
from ..core.multimodal import CAPABILITY_MODES
from ..core.rules import RULES
from .theme import make_scroll_area

SECURITY_HELP = (
    "<b>Проверка данных (R1, R2, R4)</b><br>"
    "Каждый кусок проверяется по SHA-1 из .torrent и по SHA-256 из подписанного "
    "манифеста. Слои и компоненты (токенизатор, конфиг, квантование) "
    "проверяются теми же правилами. Непроверенные байты попадают в карантин, "
    "не пишутся в рабочий кэш и не раздаются; кнопка Run остаётся неактивной.<br><br>"
    "<b>Подписи Ed25519 (R3, R12, R25–R28)</b><br>"
    "Манифесты и объявления узлов подписываются Ed25519. Ключ каталога зашит в "
    "конфиг, публикация требует явного согласия, а node_id может быть "
    "самосертифицирующимся (выводится из публичного ключа).<br><br>"
    "<b>Квоты и диск (R5–R7)</b><br>"
    "Действуют общая квота, квоты HDD/SSD, лимит на релиз и очередь загрузок. "
    "Запись идёт только в sandbox; раздача — через hardlink/read-only view и "
    "только после полной проверки.<br><br>"
    "<b>Канал узлов: TLS + HMAC (R9)</b><br>"
    "RPC удалённых слоёв защищён HMAC-SHA256 (timestamp + nonce от повторов) и "
    "опционально TLS с закреплённым сертификатом. Порт узла не выставляется "
    "наружу по умолчанию.<br><br>"
    "<b>Приватность (R10, R11, R18)</b><br>"
    "Удалённым узлам передаются только активации, промпты не уходят в "
    "каталог/телеметрию. KV-кэш остаётся на узле-владельце диапазона, план "
    "слоёв фиксируется на запрос, действуют бюджеты задержки и лимит "
    "remote-переходов.<br><br>"
    "<b>Репутация и наблюдатели (R12, R20–R24, R29)</b><br>"
    "Голоса наблюдателей принимаются по Ed25519-подписи, с учётом закреплённых "
    "ключей, бан-листа, кворума, TTL challenge, PoW и подтверждённой раздачи. "
    "Чужие хеши и фальшивые объявления ведут к бану; лицензии уважаются.<br><br>"
    "<b>Кредиты и ваучеры (R31–R33)</b><br>"
    "Кредиты сидинга можно подтверждать подписанными ваучерами, чекпоинтами в "
    "DHT и квитанциями списания у провайдера. Баланс и квитанции проверяются "
    "подписью, а не доверием на слово.<br><br>"
    "<b>Доступность (R13–R19)</b><br>"
    "Чат доступен только для ГОТОВОЙ модели с проверенной подписью. Stop "
    "прерывает генерацию, потеря узла помечает ответ неполным, простой "
    "выгружает модель, а смена модели начинает новую сессию.<br><br>"
    "<b>R1–R33</b><br>"
    "Полный список нормативных правил открыт на вкладке «Правила R1–R33»."
)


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

        # ---------- простой режим ----------
        simple = QGroupBox("Основные настройки (остальное — автоматически)")
        simple_form = QFormLayout(simple)
        simple_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        simple_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        simple_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.chk_auto = QCheckBox("Автоматические настройки (рекомендуется)")
        self.chk_auto.setChecked(bool(getattr(s, "simple_mode", True)))
        self.simple_quota = QSpinBox()
        self.simple_quota.setRange(1, 4096)
        self.simple_quota.setValue(int(recommended(s)["quota_gb"]))
        self.simple_quota.setSuffix(" ГБ")
        self.simple_speed = QComboBox()
        self.simple_speed.addItem("Авто — без ограничений", "auto")
        self.simple_speed.addItem("Умеренно", "moderate")
        self.simple_speed.addItem("Экономия трафика", "slow")
        self.simple_speed.setCurrentIndex(
            max(0, self.simple_speed.findData(getattr(s, "speed_profile", "auto")))
        )
        self.simple_resources = QComboBox()
        self.simple_resources.addItem("Авто — по объёму ОЗУ", "auto")
        self.simple_resources.addItem("Экономно", "low")
        self.simple_resources.addItem("Больше памяти", "high")
        self.simple_resources.setCurrentIndex(
            max(0, self.simple_resources.findData(getattr(s, "resource_profile", "auto")))
        )
        self.simple_mode = QComboBox()
        self.simple_mode.addItem("Демо — без весов (по умолчанию)", "demo")
        self.simple_mode.addItem("Локальный ИИ через API", "openai")
        self.simple_mode.addItem("Локальный llama-server", "llama-server")
        self.simple_mode.addItem("Распределённые слои", "distributed")
        self.simple_mode.setCurrentIndex(
            max(0, self.simple_mode.findData(s.inference_mode))
        )
        self.simple_remote = QCheckBox("Использовать удалённые узлы, если они есть")
        self.simple_remote.setChecked(bool(getattr(s, "remote_nodes_allowed", True)))
        self.simple_api = QCheckBox("Локальный API на 127.0.0.1:8080")
        self.simple_api.setChecked(s.api_enabled)
        self.lbl_auto = QLabel()
        self.lbl_auto.setWordWrap(True)
        self.lbl_auto.setObjectName("hint")
        simple_form.addRow("", self.chk_auto)
        simple_form.addRow("Место под модели:", self.simple_quota)
        simple_form.addRow("Скорость:", self.simple_speed)
        simple_form.addRow("Память и контекст:", self.simple_resources)
        simple_form.addRow("Режим:", self.simple_mode)
        simple_form.addRow("", self.simple_remote)
        simple_form.addRow("", self.simple_api)
        security_row = QHBoxLayout()
        security_hint = QLabel(
            "Проверка SHA-256/SHA-1, подписи Ed25519, карантин, квоты, TLS+HMAC, "
            "репутация и кредиты R1–R33."
        )
        security_hint.setWordWrap(True)
        security_hint.setObjectName("hint")
        btn_security = QPushButton("?")
        btn_security.setFixedWidth(30)
        btn_security.setToolTip("Полное описание безопасности и хранения данных")
        btn_security.clicked.connect(self.show_security_help)
        security_row.addWidget(security_hint, 1)
        security_row.addWidget(btn_security)
        simple_form.addRow("Безопасность:", security_row)
        simple_form.addRow("", self.lbl_auto)
        form_all.addWidget(simple)

        self.advanced = QWidget()
        advanced_layout = QVBoxLayout(self.advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(10)

        net = QGroupBox("Сеть и торренты (R5–R7)")
        form = QFormLayout(net)
        self.listen = QSpinBox(); self.listen.setRange(1024, 65535); self.listen.setValue(s.listen_port)
        self.down = QSpinBox(); self.down.setRange(0, 1_000_000); self.down.setValue(s.download_limit_kbps); self.down.setSuffix(" КБ/с")
        self.up = QSpinBox(); self.up.setRange(0, 1_000_000); self.up.setValue(s.upload_limit_kbps); self.up.setSuffix(" КБ/с")
        self.peers = QSpinBox(); self.peers.setRange(1, 1000); self.peers.setValue(s.max_peers)
        self.quota = QSpinBox(); self.quota.setRange(1, 4096); self.quota.setValue(int(s.quota_gb)); self.quota.setSuffix(" ГБ")
        self.dht = QCheckBox(); self.dht.setChecked(s.enable_dht)
        self.upnp = QCheckBox(); self.upnp.setChecked(s.enable_upnp)
        self.webseed = QCheckBox(); self.webseed.setChecked(s.webseeds_enabled)
        self.require_layer_sha = QCheckBox("R1: требовать SHA-256 слоя для сетевой догрузки")
        self.require_layer_sha.setChecked(getattr(s, "require_layer_sha256", True))
        self.webseed_urls = QLineEdit(", ".join(getattr(s, "webseed_urls", [])))
        self.webseed_urls.setPlaceholderText("http://host/model.gguf, https://host/layers/{index}")
        self.real = QCheckBox("использовать libtorrent, если есть .torrent"); self.real.setChecked(s.use_real_libtorrent)
        self.discovery = QCheckBox("обнаружение узлов слоёв (LAN)"); self.discovery.setChecked(s.discovery_enabled)
        self.node_enabled = QCheckBox("быть узлом слоёв"); self.node_enabled.setChecked(s.layer_node_enabled)
        self.node_tls = QCheckBox("TLS поверх HMAC-канала узлов"); self.node_tls.setChecked(s.layer_node_tls)
        self.node_port = QSpinBox(); self.node_port.setRange(1024, 65535); self.node_port.setValue(s.layer_node_port)
        self.node_dht = QCheckBox("публичный DHT (BEP44)"); self.node_dht.setChecked(s.layer_node_dht)
        self.rep_gossip = QCheckBox("gossip подписанной репутации"); self.rep_gossip.setChecked(getattr(s, "reputation_gossip_enabled", True))
        self.node_dht_port = QSpinBox(); self.node_dht_port.setRange(1024, 65535); self.node_dht_port.setValue(s.layer_node_dht_port)
        self.node_host = QLineEdit(s.layer_node_host); self.node_host.setPlaceholderText("внешний IP/hostname, пусто = авто")
        self.bootstrap = QLineEdit(s.dht_bootstrap_nodes)
        self.secret = QLineEdit(s.mesh_secret)
        form.addRow("Порт:", self.listen)
        form.addRow("Лимит ↓:", self.down)
        form.addRow("Лимит ↑:", self.up)
        form.addRow("Макс. пиров:", self.peers)
        form.addRow("Квота диска:", self.quota)
        form.addRow("DHT:", self.dht)
        form.addRow("UPnP:", self.upnp)
        form.addRow("Web-seeds:", self.webseed)
        form.addRow("", self.require_layer_sha)
        form.addRow("URL web-seeds:", self.webseed_urls)
        form.addRow("", self.real)
        form.addRow("", self.discovery)
        form.addRow("", self.node_enabled)
        form.addRow("", self.node_tls)
        form.addRow("Порт узла слоёв:", self.node_port)
        form.addRow("", self.node_dht)
        form.addRow("", self.rep_gossip)
        form.addRow("Порт DHT узла:", self.node_dht_port)
        form.addRow("Внешний адрес узла:", self.node_host)
        form.addRow("DHT bootstrap:", self.bootstrap)
        form.addRow("Секрет сети (HMAC):", self.secret)
        advanced_layout.addWidget(net)

        disk = QGroupBox("Диск и очередь загрузок (R5/R7)")
        form_disk = QFormLayout(disk)
        self.tier = QComboBox()
        self.tier.addItem("Авто — каталог из data_dir", "auto")
        self.tier.addItem("HDD — отдельная папка и квота", "hdd")
        self.tier.addItem("SSD — отдельная папка и квота", "ssd")
        self.tier.setCurrentIndex(
            max(0, self.tier.findData(getattr(s, "storage_tier", "auto")))
        )
        self.hdd_dir = QLineEdit(str(getattr(s, "data_dir_hdd", "") or ""))
        self.hdd_dir.setPlaceholderText("папка кэша на HDD")
        btn_hdd = QPushButton("…")
        btn_hdd.setMaximumWidth(32)
        btn_hdd.clicked.connect(lambda: self._pick_dir(self.hdd_dir))
        hdd_row = QHBoxLayout(); hdd_row.addWidget(self.hdd_dir); hdd_row.addWidget(btn_hdd)
        self.ssd_dir = QLineEdit(str(getattr(s, "data_dir_ssd", "") or ""))
        self.ssd_dir.setPlaceholderText("папка кэша на SSD")
        btn_ssd = QPushButton("…")
        btn_ssd.setMaximumWidth(32)
        btn_ssd.clicked.connect(lambda: self._pick_dir(self.ssd_dir))
        ssd_row = QHBoxLayout(); ssd_row.addWidget(self.ssd_dir); ssd_row.addWidget(btn_ssd)
        self.quota_hdd = QDoubleSpinBox()
        self.quota_hdd.setRange(0, 100_000)
        self.quota_hdd.setDecimals(0)
        self.quota_hdd.setValue(float(getattr(s, "quota_hdd_gb", 0.0) or 0.0))
        self.quota_hdd.setSuffix(" ГБ (0 = общая)")
        self.quota_ssd = QDoubleSpinBox()
        self.quota_ssd.setRange(0, 100_000)
        self.quota_ssd.setDecimals(0)
        self.quota_ssd.setValue(float(getattr(s, "quota_ssd_gb", 0.0) or 0.0))
        self.quota_ssd.setSuffix(" ГБ (0 = общая)")
        self.per_model_quota = QDoubleSpinBox()
        self.per_model_quota.setRange(0, 100_000)
        self.per_model_quota.setDecimals(0)
        self.per_model_quota.setValue(float(getattr(s, "per_model_quota_gb", 0.0) or 0.0))
        self.per_model_quota.setSuffix(" ГБ (0 = без лимита)")
        self.download_queue = QCheckBox("Качать не больше активных торрентов")
        self.download_queue.setChecked(bool(getattr(s, "download_queue_enabled", True)))
        self.max_active_downloads = QSpinBox()
        self.max_active_downloads.setRange(0, 64)
        self.max_active_downloads.setValue(int(getattr(s, "max_active_downloads", 2) or 0))
        self.max_active_downloads.setSpecialValueText("без ограничения")
        form_disk.addRow("Каталог кэша:", self.tier)
        form_disk.addRow("HDD-папка:", hdd_row)
        form_disk.addRow("Квота HDD:", self.quota_hdd)
        form_disk.addRow("SSD-папка:", ssd_row)
        form_disk.addRow("Квота SSD:", self.quota_ssd)
        form_disk.addRow("Лимит на релиз:", self.per_model_quota)
        form_disk.addRow("", self.download_queue)
        form_disk.addRow("Активных загрузок:", self.max_active_downloads)
        disk_hint = QLabel(
            "Смена папки применяется после перезапуска. Приоритет торрента "
            "меняется двойным кликом по колонке «Приоритет» в списке."
        )
        disk_hint.setObjectName("hint")
        disk_hint.setWordWrap(True)
        form_disk.addRow("", disk_hint)
        advanced_layout.addWidget(disk)

        infer = QGroupBox("Инференс (R8–R11)")
        form2 = QFormLayout(infer)
        self.mode = QComboBox()
        self.mode.addItems(["demo", "distributed", "openai", "llama-server"])
        self.mode.setCurrentText(s.inference_mode)
        self.ui_language = QComboBox()
        self.ui_language.addItem("Русский", "ru")
        self.ui_language.addItem("English", "en")
        lang_index = self.ui_language.findData(str(getattr(s, "ui_language", "ru") or "ru"))
        if lang_index >= 0:
            self.ui_language.setCurrentIndex(lang_index)
        self.base_url = QLineEdit(s.inference_base_url)
        self.runtime_timeout = QSpinBox()
        self.runtime_timeout.setRange(30, 3600)
        self.runtime_timeout.setValue(int(getattr(s, "runtime_request_timeout_ms", 300_000)) // 1000)
        self.runtime_timeout.setSuffix(" с")
        self.model_name = QLineEdit(s.inference_model)
        self.capabilities = QComboBox()
        self.capabilities.addItems(CAPABILITY_MODES)
        self.capabilities.setCurrentText(str(getattr(s, "capability_mode", "auto") or "auto"))
        self.gen_model = QLineEdit(str(getattr(s, "generation_model", "") or ""))
        self.gen_model.setPlaceholderText("пусто = та же модель, что в чате")
        self.max_attach = QSpinBox()
        self.max_attach.setRange(1, 512)
        self.max_attach.setValue(int(getattr(s, "max_attachment_mb", 32) or 32))
        self.max_attach.setSuffix(" МБ")
        self.server_path = QLineEdit(s.llama_server_path)
        btn_path = QPushButton("…")
        btn_path.setMaximumWidth(32)
        row = QHBoxLayout(); row.addWidget(self.server_path); row.addWidget(btn_path)
        btn_path.clicked.connect(self._pick_server)
        self.tps = QSpinBox(); self.tps.setRange(1, 200); self.tps.setValue(int(s.demo_tokens_per_sec))
        self.idle = QSpinBox(); self.idle.setRange(0, 240); self.idle.setValue(s.unload_idle_minutes)
        self.api_enabled = QCheckBox(); self.api_enabled.setChecked(s.api_enabled)
        self.api_port = QSpinBox(); self.api_port.setRange(1024, 65535); self.api_port.setValue(s.api_port)
        self.gpu_device = QSpinBox()
        self.gpu_device.setRange(-1, 32)
        self.gpu_device.setValue(int(getattr(s, "gpu_device", -1)))
        self.gpu_device.setSpecialValueText("авто")
        self.gpu_layers = QSpinBox()
        self.gpu_layers.setRange(-1, 512)
        self.gpu_layers.setValue(int(getattr(s, "gpu_layers", -1)))
        self.gpu_layers.setSpecialValueText("авто")
        self.vram_budget = QDoubleSpinBox()
        self.vram_budget.setRange(0, 1024)
        self.vram_budget.setDecimals(1)
        self.vram_budget.setValue(float(getattr(s, "vram_budget_gb", 0.0) or 0.0))
        self.vram_budget.setSuffix(" ГБ (0 = вся GPU)")
        self.tensor_split = QLineEdit(str(getattr(s, "tensor_split", "") or ""))
        self.tensor_split.setPlaceholderText("например 0.5,0.5; пусто = авто")
        self.generation_queue = QCheckBox("Очередь генерации с приоритетами")
        self.generation_queue.setChecked(bool(getattr(s, "generation_queue_enabled", True)))
        self.max_generations = QSpinBox()
        self.max_generations.setRange(0, 64)
        self.max_generations.setValue(int(getattr(s, "max_concurrent_generations", 2) or 0))
        self.max_generations.setSpecialValueText("без ограничения")
        self.max_per_session = QSpinBox()
        self.max_per_session.setRange(0, 16)
        self.max_per_session.setValue(int(getattr(s, "max_concurrent_per_session", 1) or 0))
        self.max_per_session.setSpecialValueText("без ограничения")
        self.remote_concurrency = QSpinBox()
        self.remote_concurrency.setRange(1, 64)
        self.remote_concurrency.setValue(int(getattr(s, "max_remote_layer_concurrency", 4) or 4))
        form2.addRow("Режим:", self.mode)
        form2.addRow("Язык интерфейса:", self.ui_language)
        form2.addRow("Base URL:", self.base_url)
        form2.addRow("Таймаут рантайма:", self.runtime_timeout)
        form2.addRow("Имя модели:", self.model_name)
        form2.addRow("Возможности модели:", self.capabilities)
        form2.addRow("Модель генерации:", self.gen_model)
        form2.addRow("Лимит вложения:", self.max_attach)
        form2.addRow("llama-server:", row)
        form2.addRow("Демо tok/s:", self.tps)
        form2.addRow("Выгрузка через, мин:", self.idle)
        form2.addRow("Локальный API:", self.api_enabled)
        form2.addRow("Порт API:", self.api_port)
        form2.addRow("GPU-устройство:", self.gpu_device)
        form2.addRow("GPU-слои (-ngl):", self.gpu_layers)
        form2.addRow("Бюджет VRAM:", self.vram_budget)
        form2.addRow("Tensor split:", self.tensor_split)
        form2.addRow("", self.generation_queue)
        form2.addRow("Одновременно генераций:", self.max_generations)
        form2.addRow("На одну сессию:", self.max_per_session)
        form2.addRow("RPC на узел слоёв:", self.remote_concurrency)
        advanced_layout.addWidget(infer)

        trust = QGroupBox("Доверие и приватность (R12–R21)")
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
        self.att_mode.addItem("pinned — только закреплённые наблюдатели", "pinned")
        self.att_mode.addItem("secret — любой с секретом сети", "secret")
        self.att_mode.addItem("off — игнорировать чужие оценки", "off")
        self.att_mode.setCurrentIndex(
            max(0, self.att_mode.findData(getattr(s, "attestation_trust_mode", "pinned")))
        )
        self.trusted_obs = QLineEdit(", ".join(getattr(s, "trusted_observers", [])))
        self.trusted_obs.setPlaceholderText("node-id наблюдателя или host:port")
        self.blocked_obs = QLineEdit(", ".join(getattr(s, "blocked_observers", [])))
        self.blocked_obs.setPlaceholderText("ban-лист наблюдателей")
        self.observer_keys = QLineEdit(", ".join(getattr(s, "pinned_observer_keys", [])))
        self.observer_keys.setPlaceholderText("observer=HEX или просто HEX")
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
        self.allowed_releases.setPlaceholderText("release-id, ...; пусто = любой подписанный релиз")
        self.observer_source = QComboBox()
        self.observer_source.addItem("independent — локальный Ed25519-ключ", "independent")
        self.observer_source.addItem("derived — legacy из mesh_secret", "derived")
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
        form3.addRow("Зашитые ключи каталога:", self.keys)
        form3.addRow("Доверие к attestation:", self.att_mode)
        form3.addRow("Закреплённые наблюдатели:", self.trusted_obs)
        form3.addRow("Бан-лист наблюдателей:", self.blocked_obs)
        form3.addRow("HEX-ключи наблюдателей:", self.observer_keys)
        form3.addRow("Макс. наблюдателей:", self.att_max)
        form3.addRow("Кворум наблюдателей (0=выкл):", self.att_quorum)
        form3.addRow("Защита от Sybil (challenge):", self.sybil_guard)
        form3.addRow("TTL подтверждения, мин:", self.challenge_ttl)
        form3.addRow("PoW за наблюдателя, бит (R24, 0=выкл):", self.pow_bits)
        form3.addRow("Мин. раздача от наблюдателя, МБ:", self.min_service)
        form3.addRow("Мин. раздача релиза/слоя, МБ (R23):", self.min_release_service)
        form3.addRow("Подписанная квитанция раздачи (R29):", self.require_receipt)
        form3.addRow("Голос только с релизом/слоем (R21):", self.require_release)
        form3.addRow("Голос только от узла каталога (R22):", self.require_dht_source)
        form3.addRow("Подписанные объявления узлов (R25):", self.require_signed_ads)
        form3.addRow("ID узла из pubkey (R26/R27):", self.self_certified_ids)
        form3.addRow("Слоты каталога DHT (R28):", self.directory_slots)
        form3.addRow("Разрешённые релизы (R21):", self.allowed_releases)
        form3.addRow("Источник ключа наблюдателя:", self.observer_source)
        form3.addRow("Локальный pubkey наблюдателя:", self.local_observer_key)
        form3.addRow("Логировать промпты (не рекомендуется):", self.log_prompts)
        form3.addRow("По умолчанию только локальные слои:", self.local_only)
        form3.addRow("Учёт кредитов сидинга:", self.credits_enabled)
        form3.addRow("Начальный баланс:", self.initial_credits)
        form3.addRow("Кредит за 1 МБ:", self.credit_per_mb)
        form3.addRow("Подписанные ваучеры кредитов (R31):", self.credit_vouchers)
        form3.addRow("Чекпоинт ваучеров в DHT (R32):", self.credit_checkpoints)
        form3.addRow("Квитанции списания провайдера (R33):", self.credit_spend_receipts)
        advanced_layout.addWidget(trust)

        security = QGroupBox("Безопасность и хранение (R1–R33)")
        security_layout = QVBoxLayout(security)
        security_text = QLabel(
            "SHA-1/SHA-256 для кусков и слоёв, Ed25519 для манифестов и "
            "наблюдателей, карантин непроверенных данных, квоты диска, "
            "TLS + HMAC для узлов, правила репутации, кредитов, ваучеров и "
            "квитанций. Непроверенное не попадает в кэш и не раздаётся."
        )
        security_text.setWordWrap(True)
        security_text.setObjectName("hint")
        security_layout.addWidget(security_text)
        btn_security_advanced = QPushButton("? Полное описание безопасности")
        btn_security_advanced.clicked.connect(self.show_security_help)
        security_layout.addWidget(btn_security_advanced)
        advanced_layout.addWidget(security)

        form_all.addWidget(self.advanced)
        self.btn_advanced = QPushButton("Дополнительные настройки ▸")
        self.btn_advanced.clicked.connect(self._toggle_advanced)
        form_all.addWidget(self.btn_advanced)
        self.chk_auto.toggled.connect(self._toggle_auto)
        self.simple_quota.valueChanged.connect(self._simple_changed)
        for combo in (self.simple_speed, self.simple_resources, self.simple_mode):
            combo.currentIndexChanged.connect(self._simple_changed)
        for check in (self.simple_remote, self.simple_api):
            check.toggled.connect(self._simple_changed)
        self._toggle_auto(self.chk_auto.isChecked())

        outer.addWidget(make_scroll_area(content), 1)
        footer = QHBoxLayout()
        footer.setContentsMargins(8, 8, 8, 8)
        footer.addStretch(1)
        self.btn_reset = QPushButton("Вернуть авто-настройки")
        self.btn_reset.clicked.connect(self._reset_auto)
        footer.addWidget(self.btn_reset)
        btn_save = QPushButton("Сохранить настройки")
        btn_save.clicked.connect(self.save)
        footer.addWidget(btn_save)
        outer.addLayout(footer)

    # ---------- простой режим ----------
    def _toggle_auto(self, checked: bool) -> None:
        self.advanced.setVisible(not checked)
        self.btn_advanced.setText(
            "Дополнительные настройки ▸" if checked else "Свернуть дополнительные настройки ▴"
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

        Иначе выбор «Демо» в простом режиме теряется, если пользователь открыл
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
            f"GPU {rec.get('gpu_name') or '—'} {float(rec.get('vram_gb', 0) or 0):.1f} ГБ, "
            if float(rec.get("vram_gb", 0) or 0) > 0
            else "GPU не найдена, "
        )
        self.lbl_auto.setText(
            f"Подобрано автоматически: ОЗУ ~{rec['ram_gb']:.1f} ГБ, {gpu}"
            f"место {quota} ГБ из {rec['disk_gb']:.1f} ГБ свободно, "
            f"контекст {context} токенов, GPU-слои {ngl}, выгрузка через {idle} мин. "
            f"Скорость: {speed}."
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

        HelpDialog("Безопасность TorrAi (R1–R33)", SECURITY_HELP, self).exec()

    def _pick_server(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Путь к llama-server")
        if path:
            self.server_path.setText(path)

    def _pick_dir(self, field: QLineEdit) -> None:
        path = QFileDialog.getExistingDirectory(self, "Каталог кэша моделей")
        if path:
            field.setText(path)

    def save(self) -> None:
        s = self.service.settings
        if self.chk_auto.isChecked():
            summary = apply_auto_settings(
                s,
                quota_gb=self.simple_quota.value(),
                speed=self.simple_speed.currentData() or "auto",
                resources=self.simple_resources.currentData() or "auto",
                mode=self.simple_mode.currentData() or "demo",
                remote=self.simple_remote.isChecked(),
                api=self.simple_api.isChecked(),
            )
            self.service.gateway.set_mode(s.inference_mode)
            self.service.set_upload_limit(s.upload_limit_kbps)
            self.service.save_settings()
            self._refresh_auto_hint()
            QMessageBox.information(
                self,
                "Настройки",
                "Всё настроено автоматически.\n" + summary + "\n\n"
                "Тонкие параметры доступны кнопкой «Дополнительные настройки».",
            )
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
        s.inference_base_url = self.base_url.text()
        s.runtime_request_timeout_ms = self.runtime_timeout.value() * 1000
        s.inference_model = self.model_name.text()
        s.capability_mode = self.capabilities.currentText() or "auto"
        s.generation_model = self.gen_model.text().strip()
        s.max_attachment_mb = self.max_attach.value()
        s.llama_server_path = self.server_path.text()
        s.demo_tokens_per_sec = self.tps.value()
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
        s.observer_key_source = self.observer_source.currentData() or "independent"
        self.service.gateway.set_mode(s.inference_mode)
        self.service.set_upload_limit(s.upload_limit_kbps)
        from . import i18n as _i18n

        _i18n.set_language(s.ui_language)
        self.service.save_settings()
        QMessageBox.information(self, "Настройки", "Сохранено. Лимит upload и язык применены сразу, некоторые изменения требуют перезапуска.")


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
