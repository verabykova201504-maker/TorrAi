"""Локализация интерфейса RU/EN (UI-01).

Единый словарь строк + подписка на смену языка: виджеты, перешедшие на
``t()``, перерисовываются без перезапуска при ``set_language``. Язык по
умолчанию — русский; выбор хранится в ``Settings.ui_language`` и
устанавливается при старте (``install`` в ``ui/app.py``).

Миграция строк идёт поверхность за поверхностью: главное окно, тулбары и
кнопки чата уже через словарь; внутренние строки отдельных вьюх — следом.
"""
from __future__ import annotations

from collections.abc import Callable

LANGUAGES: tuple[str, str] = ("ru", "en")

STRINGS: dict[str, dict[str, str]] = {
    "ru": {
        "window.title": "TorrAi {version} — распределённые модели, BitTorrent-стиль",
        "tab.torrents": "Торренты",
        "tab.chat": "Чат",
        "tab.orchestrator": "Оркестратор",
        "tab.stats": "Статистика",
        "tab.settings": "Настройки",
        "tab.rules": "Правила R1–R33",
        "action.chat": "💬 Чат",
        "action.torrents": "📦 Торренты",
        "action.nodes": "🌐 Узлы слоёв",
        "action.api": "API",
        "action.about": "О программе",
        "dock.log": "Лог",
        "status.ready": "Готово",
        "status.generating": "Генерация…",
        "status.stopped": "Остановлено",
        "status.dht": "DHT: {seeds} сидов · {peers} пиров",
        "status.network": "Сеть: {mode}",
        "status.tokens": "Запрошено из сети (токенов): {requested} · Отдано в сеть (токенов): {served}",
        "status.free": "Свободно: {size}",
        "chat.send": "Отправить ▶",
        "chat.stop": "Stop",
        "chat.retry": "↻ Повторить",
        "torrents.add": "＋ Добавить",
        "torrents.by_link": "🔗 По ссылке",
        "torrents.bundle": "📦 Собрать бандл",
        "torrents.demo": "★ Демо-модель",
        "torrents.start": "▶ Старт",
        "torrents.pause": "❚❚ Пауза",
        "torrents.run_stop": "■ Run/Stop",
        "torrents.verify": "✓ Проверить",
        "torrents.webseed": "⬇ Web-seed/BEP19",
        "torrents.dht": "⇩ DHT",
        "torrents.heal": "🩹 Докачка",
        "torrents.help": "?",
        "torrents.seed_cache": "♻ Сидить из кэша",
        "torrents.publish": "📤 Опубликовать",
        "torrents.chat": "💬 Чат",
        "torrents.remove": "✕ Удалить",
        "settings.language": "Язык интерфейса",
        "size.units": "Б,КБ,МБ,ГБ,ТБ",
        "time.sec": "{n} с",
        "time.min": "{n} мин",
        "time.hour": "{n} ч",
        "stats.summary": "Сводка",
        "stats.total_head": "Общий обмен и токены",
        "stats.help_tip": "Что значат счётчики токенов и сети",
        "stats.col.release": "Релиз",
        "stats.col.downloaded": "Скачано",
        "stats.col.uploaded": "Отдано",
        "stats.col.speed": "Скорость",
        "stats.total": "Релизов: {n} · завершено: {done} · скачано: {down} · отдано: {up} · ratio: {ratio}",
        "stats.swarm": "Суммарно ↓ {dl} · ↑ {ul} · свободно {free}",
        "stats.network": "Сеть: {mode} · запрошено из сети (токенов): {req} · отдано в сеть (токенов): {served}",
        "stats.help.title": "Статистика: токены и сеть",
        "stats.help.body": "<b>Запрошено из сети (токенов)</b><br>Сколько раз ваш компьютер обратился к удалённым слоям модели. Каждый такой запрос — это один токен, обработанный на чужом узле.<br><br><b>Отдано в сеть (токенов)</b><br>Сколько запросов обслужил ваш узел для других участников. Раздача повышает репутацию и кредиты сидинга (R12/R31).<br><br><b>Режим сети</b><br>LAN и Интернет (DHT, пиры, web-seeds) работают вместе. TorrAi сам выбирает доступный источник и перестраивает маршрут без ручного переключения режимов.<br><br><b>Скачано / Отдано</b><br>Это объём данных по релизам. Ratio — отношение отданного к скачанному; учитывается в репутации и кредитах.",
        "orch.initial": "Оркестратор ещё не собрал телеметрию",
        "orch.help_tip": "Как читать клоны, пинги и маршрут",
        "orch.tab.layers": "Клоны слоёв",
        "orch.tab.peers": "Клоны / пинги",
        "orch.tab.routes": "Маршруты",
        "orch.tab.seeds": "Выбор сидов",
        "orch.tab.events": "События",
        "orch.h.layer": "Слой",
        "orch.h.clones": "Клоны",
        "orch.h.target": "Цель",
        "orch.h.deficit": "Дефицит",
        "orch.h.demand": "Спрос",
        "orch.h.load": "Нагрузка",
        "orch.h.best_clone": "Лучший клон",
        "orch.h.ping": "Пинг",
        "orch.h.cost": "Стоимость",
        "orch.h.address": "Адрес",
        "orch.h.alive": "Жив",
        "orch.h.queue": "Очередь",
        "orch.h.bandwidth": "Полоса",
        "orch.h.layers": "Слои",
        "orch.h.model": "Модель",
        "orch.h.reputation": "Репутация",
        "orch.yes": "да",
        "orch.no": "нет",
        "orch.ms": "{v} мс",
        "orch.mbps": "Мбит/с",
        "orch.ready_word": "готов",
        "det.tab.general": "Общее",
        "det.tab.layers": "Слои",
        "det.tab.files": "Файлы",
        "det.tab.peers": "Пиры",
        "det.tab.trackers": "Трекеры / Web-seeds",
        "det.tab.speed": "Скорость",
        "det.tab.memory": "ОЗУ + HDD",
        "det.tab.inference": "Инференс",
        "det.tab.clones": "Клоны слоёв",
        "det.h.layer": "Слой / тензор",
        "det.h.size": "Размер",
        "det.h.pieces": "Куски",
        "det.h.holders": "Держатели",
        "det.h.state": "Состояние",
        "det.fh.file": "Файл",
        "det.fh.priority": "Приоритет",
        "det.fh.readiness": "Готовность",
        "det.ph.address": "Адрес",
        "det.ph.client": "Клиент",
        "det.ph.layers": "Слои",
        "det.speed.title": "Текущая скорость",
        "det.speed.down": "Загрузка",
        "det.speed.up": "Отдача",
        "det.memory.title": "ОЗУ + HDD: цикл проверенных слоёв",
        "det.memory.help_tip": "Зачем ОЗУ и HDD работают вместе",
        "det.memory.step1": "1. Скачивание проверенных слоёв в лимите ОЗУ",
        "det.memory.step2": "2. Загрузка проверенных слоёв в ОЗУ / VRAM",
        "det.memory.warning": "ОЗУ ускоряет работу, но стирается при выключении или перезагрузке. Параллельно на HDD остаётся проверенная копия, поэтому после перезапуска слои не скачиваются заново — они снова загружаются в ОЗУ с диска. Если места мало, сначала освободите квоту в настройках.",
        "det.memory.help.title": "ОЗУ + HDD: как читать цикл",
        "det.memory.help.body": "<b>1. Скачивание в лимите ОЗУ</b><br>Сначала слой приходит из сети (LAN, DHT, web-seeds, пиры) и проверяется по SHA-256 из подписанного манифеста (R1). Только после успешной проверки он попадает в кэш — непроверенные байты не хранятся и не раздаются.<br><br><b>2. Загрузка в ОЗУ / VRAM</b><br>Проверенные слои загружаются в память для быстрого запуска. Пока модель не запущена (Run), прогресс второго шага равен нулю: слои лежат на HDD и готовы к загрузке.<br><br><b>Готовность ОК</b><br>Статус появляется, когда все слои проверены, копия на HDD подтверждена и модель загружена в ОЗУ. После этого чат и запуск модели доступны без повторного скачивания.<br><br><b>Почему ОЗУ нужно подтверждать</b><br>ОЗУ очищается при выключении или перезагрузке. HDD хранит проверенную копию, поэтому TorrAi не теряет скачанные слои и при следующем запуске быстро поднимает их обратно в память.",
        "det.plan_none": "План слоёв ещё не построен",
        "det.route.node": "Узел",
        "det.route.range": "Диапазон",
        "det.route.type": "Тип",
        "det.route.cost": "Стоимость",
        "det.route.reason": "Причина",
        "det.run.start": "Запустить модель (Run)",
        "det.run.stop": "Остановить модель",
        "det.inference.hint": "R8–R11: критические слои должны быть локальными или у надёжных пиров; KV-cache остаётся на владельце диапазона.",
        "det.status_line": "Статус: {status} · готовность {pct:.1f}%{pieces} · слоёв {ready}/{total} · здоровье: {health}",
        "det.pieces_note": " · кусков {ready}/{total}",
        "det.trust": "Подпись: {label} ({signer}) · лицензия: {license}",
        "det.bundle_prefix": "Бандл",
        "det.files_count": "файлов {n}",
        "det.info": "Размер {size} · кусок {piece} · сиды {seeds} · пиры {peers} · ETA {eta} · ratio {ratio}",
        "det.speed_line": "↓ {dl}   ↑ {ul}   скачано {down}   отдано {up}",
        "det.limits": "Лимиты: ↓ {dl} КБ/с · ↑ {ul} КБ/с",
        "det.plan_line": "Готовность: {ready} — {reason}\nЛокальных слоёв: {local} · удалённых: {remote} · стоимость: {cost} · {route_reason}",
        "det.plan_default_reason": "все критические слои доступны",
        "det.remote_word": "удалённый",
        "det.local_word": "локальный",
        "det.perf_hint": "R9: удалённые узлы получают только активации; промпты не передаются в каталог.",
        "det.state.local": "локально",
        "det.state.downloading": "загрузка",
        "det.state.none": "нет данных",
        "det.holders_peers": "у {n} пиров",
        "det.peer_line": "{layers} слоёв · очередь {queue} · загрузка {load}% · {alive}",
        "det.alive": "жив",
        "det.unavailable": "недоступен",
        "det.mem_download": "Проверено {local}/{total} слоёв · {bytes} из {total_size} · {pct}%",
        "det.mem_ram": "В ОЗУ/VRAM {warm}/{local} проверенных слоёв · {pct}%",
        "det.mem_not_started": " · модель ещё не запущена (Run)",
        "det.mem_summary": "Готовность модели: {local}/{total} слоёв на HDD · {warm}/{total} в ОЗУ/VRAM",
        "det.mem_ok": "Готовность ОК: все слои проверены, копия на HDD подтверждена, модель загружена в ОЗУ/VRAM. Можно открывать чат.",
        "det.mem_disk_ok": "Копия на HDD подтверждена. Нажмите «Запустить модель (Run)», чтобы загрузить проверенные слои в ОЗУ/VRAM.",
        "det.mem_healing": "Идёт докачка: проверено {local}/{total} слоёв. Проверенные слои уже лежат на HDD, непроверенные не раздаются.",
        "det.fd_real": "Распределённый forward: реальный",
        "chat.mode_demo": "Режим: демо-генератор (диагностика, не модель)",
        "chat.mode_real": "Режим: распределённый реальный forward",
        "chat.mode_fallback": "Режим: демо-протокол (fallback): {why}",
        "chat.mode_llama": "Режим: llama-server (внешний рантайм)",
        "chat.mode_openai": "Режим: OpenAI-совместимый API",
        "det.fd_noprobe": "нет пробы",
        "det.fd_probe_error": "ошибка пробы",
        "det.fd_fallback": "Распределённый forward: демо-протокол (fallback): {why}",
        "det.fd_demo": "Режим: демо-генератор (диагностика, не модель)",
        "det.fd_mode": "Режим инференса: {mode}",
        "modelstatus.new": "новый",
        "modelstatus.checking": "проверка",
        "modelstatus.downloading": "скачиваю",
        "modelstatus.queued": "в очереди",
        "modelstatus.paused": "пауза",
        "modelstatus.seeding": "сидирую",
        "modelstatus.ready": "готов",
        "modelstatus.running": "инференс",
        "modelstatus.unverified": "без подписи",
        "modelstatus.partial": "недокачанная",
        "modelstatus.healing": "лечение",
        "modelstatus.error": "ошибка",
        "orch.no_releases": "Нет релизов для наблюдения",
        "orch.unavailable": "Оркестратор недоступен: {exc}",
        "orch.disk_no_quota": "{used} · квота не задана",
        "orch.summary": "Релиз: {name} · локально слоёв {local}/{total} · тёплых {warm} · сеть: {mode} · пинги {probes} (сбоев {failures}) · маршруты {routes} (перестроений {reroutes}) · клонов дотянуто {replicated} · токены ↓{req} ↑{served} · узел: очередь {queue}, загрузка {load}%, полоса {bandwidth} · диск {disk} · свободно {free}",
        "orch.route_line": "{ready} · пинг {ping} · стоимость {cost} · {reason} · {why}",
        "orch.seed_line": "{purpose} · слой {layer} · {address} · {reason}",
        "orch.hot_tip": "Горячий слой: {reason} репликации",
        "orch.hot_demand_load": "спрос и нагрузка выше порогов",
        "orch.hot_demand": "спрос выше порога",
        "orch.peer_share": "Готовность выбранной модели на пире: {pct}%",
        "orch.thresholds": "Порог пинга: {ping} мс · бюджет маршрута: {budget} мс · цель репликации: {target}",
        "orch.help.title": "Оркестратор: как это работает",
        "orch.help.body": "Клон — копия слоя модели на другом узле. «Клоны» — сколько живых копий найдено, «Цель» — сколько нужно для устойчивости, «Дефицит» — сколько копий не хватает.\n\n«Спрос» растёт, когда маршрут генерации использует удалённый слой; горячие слои реплицируются раньше. «Нагрузка» — средняя занятость держателей: перегруженный узел получает штраф.\n\nМаршрут строится по пингу, очереди, загрузке, полосе, доле готовой модели и памяти (RAM/VRAM быстрее диска). Если узел исчезает или пинг превышает порог, маршрут перестраивается автоматически (R16).",
    },
    "en": {
        "window.title": "TorrAi {version} — distributed models, BitTorrent style",
        "tab.torrents": "Torrents",
        "tab.chat": "Chat",
        "tab.orchestrator": "Orchestrator",
        "tab.stats": "Statistics",
        "tab.settings": "Settings",
        "tab.rules": "Rules R1–R33",
        "action.chat": "💬 Chat",
        "action.torrents": "📦 Torrents",
        "action.nodes": "🌐 Layer nodes",
        "action.api": "API",
        "action.about": "About",
        "dock.log": "Log",
        "status.ready": "Ready",
        "status.generating": "Generating…",
        "status.stopped": "Stopped",
        "status.dht": "DHT: {seeds} seeds · {peers} peers",
        "status.network": "Network: {mode}",
        "status.tokens": "Requested from network (tokens): {requested} · Served to network (tokens): {served}",
        "status.free": "Free: {size}",
        "chat.send": "Send ▶",
        "chat.stop": "Stop",
        "chat.retry": "↻ Retry",
        "torrents.add": "+ Add",
        "torrents.by_link": "🔗 By link",
        "torrents.bundle": "📦 Pack bundle",
        "torrents.demo": "★ Demo model",
        "torrents.start": "▶ Start",
        "torrents.pause": "❚❚ Pause",
        "torrents.run_stop": "■ Run/Stop",
        "torrents.verify": "✓ Verify",
        "torrents.webseed": "⬇ Web-seed/BEP19",
        "torrents.dht": "⇩ DHT",
        "torrents.heal": "🩹 Heal",
        "torrents.help": "?",
        "torrents.seed_cache": "♻ Seed from cache",
        "torrents.publish": "📤 Publish",
        "torrents.chat": "💬 Chat",
        "torrents.remove": "✕ Delete",
        "settings.language": "Interface language",
        "size.units": "B,KB,MB,GB,TB",
        "time.sec": "{n}s",
        "time.min": "{n} min",
        "time.hour": "{n} h",
        "stats.summary": "Summary",
        "stats.total_head": "Total traffic and tokens",
        "stats.help_tip": "What the token and network counters mean",
        "stats.col.release": "Release",
        "stats.col.downloaded": "Downloaded",
        "stats.col.uploaded": "Uploaded",
        "stats.col.speed": "Speed",
        "stats.total": "Releases: {n} · completed: {done} · downloaded: {down} · uploaded: {up} · ratio: {ratio}",
        "stats.swarm": "Total ↓ {dl} · ↑ {ul} · free {free}",
        "stats.network": "Network: {mode} · requested from network (tokens): {req} · served to network (tokens): {served}",
        "stats.help.title": "Statistics: tokens and network",
        "stats.help.body": "<b>Requested from network (tokens)</b><br>How many times your computer asked remote model layers. Each such request is one token processed on a foreign node.<br><br><b>Served to network (tokens)</b><br>How many requests your node served to other participants. Serving builds reputation and seeding credits (R12/R31).<br><br><b>Network mode</b><br>LAN and Internet (DHT, peers, web-seeds) work together. TorrAi picks an available source and rebuilds routes automatically without manual mode switching.<br><br><b>Downloaded / Uploaded</b><br>Per-release data volumes. Ratio is uploaded/downloaded and counts toward reputation and credits.",
        "orch.initial": "Orchestrator has not collected telemetry yet",
        "orch.help_tip": "How to read clones, pings and routes",
        "orch.tab.layers": "Layer clones",
        "orch.tab.peers": "Clones / pings",
        "orch.tab.routes": "Routes",
        "orch.tab.seeds": "Seed selection",
        "orch.tab.events": "Events",
        "orch.h.layer": "Layer",
        "orch.h.clones": "Clones",
        "orch.h.target": "Target",
        "orch.h.deficit": "Deficit",
        "orch.h.demand": "Demand",
        "orch.h.load": "Load",
        "orch.h.best_clone": "Best clone",
        "orch.h.ping": "Ping",
        "orch.h.cost": "Cost",
        "orch.h.address": "Address",
        "orch.h.alive": "Alive",
        "orch.h.queue": "Queue",
        "orch.h.bandwidth": "Bandwidth",
        "orch.h.layers": "Layers",
        "orch.h.model": "Model",
        "orch.h.reputation": "Reputation",
        "orch.yes": "yes",
        "orch.no": "no",
        "orch.ms": "{v} ms",
        "orch.mbps": "Mbps",
        "orch.ready_word": "ready",
        "det.tab.general": "General",
        "det.tab.layers": "Layers",
        "det.tab.files": "Files",
        "det.tab.peers": "Peers",
        "det.tab.trackers": "Trackers / Web-seeds",
        "det.tab.speed": "Speed",
        "det.tab.memory": "RAM + HDD",
        "det.tab.inference": "Inference",
        "det.tab.clones": "Layer clones",
        "det.h.layer": "Layer / tensor",
        "det.h.size": "Size",
        "det.h.pieces": "Pieces",
        "det.h.holders": "Holders",
        "det.h.state": "State",
        "det.fh.file": "File",
        "det.fh.priority": "Priority",
        "det.fh.readiness": "Readiness",
        "det.ph.address": "Address",
        "det.ph.client": "Client",
        "det.ph.layers": "Layers",
        "det.speed.title": "Current speed",
        "det.speed.down": "Download",
        "det.speed.up": "Upload",
        "det.memory.title": "RAM + HDD: verified-layer cycle",
        "det.memory.help_tip": "Why RAM and HDD work together",
        "det.memory.step1": "1. Downloading verified layers within the RAM limit",
        "det.memory.step2": "2. Loading verified layers into RAM / VRAM",
        "det.memory.warning": "RAM speeds things up but is erased on shutdown or reboot. A verified copy remains on HDD in parallel, so after a restart layers are not re-downloaded — they are loaded back into RAM from disk. If space is tight, free up quota in settings first.",
        "det.memory.help.title": "RAM + HDD: how to read the cycle",
        "det.memory.help.body": "<b>1. Download within the RAM limit</b><br>First a layer arrives from the network (LAN, DHT, web-seeds, peers) and is verified by SHA-256 from the signed manifest (R1). Only after successful verification does it enter the cache — unverified bytes are neither stored nor served.<br><br><b>2. Load into RAM / VRAM</b><br>Verified layers load into memory for fast startup. While the model is not running (Run), step two progress is zero: layers sit on HDD ready to load.<br><br><b>Ready OK</b><br>The status appears when all layers are verified, the HDD copy is confirmed and the model is loaded into RAM. Chat and model launch then work without re-downloading.<br><br><b>Why RAM must be confirmed</b><br>RAM is cleared on shutdown or reboot. HDD keeps the verified copy, so TorrAi does not lose downloaded layers and quickly restores them into memory on the next launch.",
        "det.plan_none": "Layer plan not built yet",
        "det.route.node": "Node",
        "det.route.range": "Range",
        "det.route.type": "Type",
        "det.route.cost": "Cost",
        "det.route.reason": "Reason",
        "det.run.start": "Run model",
        "det.run.stop": "Stop model",
        "det.inference.hint": "R8–R11: critical layers must be local or on trusted peers; KV cache stays on the range owner.",
        "det.status_line": "Status: {status} · readiness {pct:.1f}%{pieces} · layers {ready}/{total} · health: {health}",
        "det.pieces_note": " · pieces {ready}/{total}",
        "det.trust": "Signature: {label} ({signer}) · license: {license}",
        "det.bundle_prefix": "Bundle",
        "det.files_count": "files {n}",
        "det.info": "Size {size} · piece {piece} · seeds {seeds} · peers {peers} · ETA {eta} · ratio {ratio}",
        "det.speed_line": "↓ {dl}   ↑ {ul}   downloaded {down}   uploaded {up}",
        "det.limits": "Limits: ↓ {dl} KB/s · ↑ {ul} KB/s",
        "det.plan_line": "Readiness: {ready} — {reason}\nLocal layers: {local} · remote: {remote} · cost: {cost} · {route_reason}",
        "det.plan_default_reason": "all critical layers available",
        "det.remote_word": "remote",
        "det.local_word": "local",
        "det.perf_hint": "R9: remote nodes receive only activations; prompts never enter the catalog.",
        "det.state.local": "local",
        "det.state.downloading": "downloading",
        "det.state.none": "no data",
        "det.holders_peers": "at {n} peers",
        "det.peer_line": "{layers} layers · queue {queue} · load {load}% · {alive}",
        "det.alive": "alive",
        "det.unavailable": "unavailable",
        "det.mem_download": "Verified {local}/{total} layers · {bytes} of {total_size} · {pct}%",
        "det.mem_ram": "In RAM/VRAM {warm}/{local} verified layers · {pct}%",
        "det.mem_not_started": " · model not started yet (Run)",
        "det.mem_summary": "Model readiness: {local}/{total} layers on HDD · {warm}/{total} in RAM/VRAM",
        "det.mem_ok": "Ready OK: all layers verified, HDD copy confirmed, model loaded into RAM/VRAM. Chat is available.",
        "det.mem_disk_ok": "HDD copy confirmed. Press \"Run model\" to load verified layers into RAM/VRAM.",
        "det.mem_healing": "Healing in progress: verified {local}/{total} layers. Verified layers are on HDD; unverified ones are never served.",
        "det.fd_real": "Distributed forward: real",
        "chat.mode_demo": "Mode: demo generator (diagnostics, not a model)",
        "chat.mode_real": "Mode: distributed real forward",
        "chat.mode_fallback": "Mode: demo protocol (fallback): {why}",
        "chat.mode_llama": "Mode: llama-server (external runtime)",
        "chat.mode_openai": "Mode: OpenAI-compatible API",
        "det.fd_noprobe": "no probe",
        "det.fd_probe_error": "probe error",
        "det.fd_fallback": "Distributed forward: demo protocol (fallback): {why}",
        "det.fd_demo": "Mode: demo generator (diagnostics, not a model)",
        "det.fd_mode": "Inference mode: {mode}",
        "modelstatus.new": "new",
        "modelstatus.checking": "checking",
        "modelstatus.downloading": "downloading",
        "modelstatus.queued": "queued",
        "modelstatus.paused": "paused",
        "modelstatus.seeding": "seeding",
        "modelstatus.ready": "ready",
        "modelstatus.running": "inference",
        "modelstatus.unverified": "unverified",
        "modelstatus.partial": "partial",
        "modelstatus.healing": "healing",
        "modelstatus.error": "error",
        "orch.no_releases": "No releases to observe",
        "orch.unavailable": "Orchestrator unavailable: {exc}",
        "orch.disk_no_quota": "{used} · no quota set",
        "orch.summary": "Release: {name} · local layers {local}/{total} · warm {warm} · network: {mode} · pings {probes} (failures {failures}) · routes {routes} (reroutes {reroutes}) · clones fetched {replicated} · tokens ↓{req} ↑{served} · node: queue {queue}, load {load}%, bandwidth {bandwidth} · disk {disk} · free {free}",
        "orch.route_line": "{ready} · ping {ping} · cost {cost} · {reason} · {why}",
        "orch.seed_line": "{purpose} · layer {layer} · {address} · {reason}",
        "orch.hot_tip": "Hot layer: {reason} replication",
        "orch.hot_demand_load": "demand and load above thresholds",
        "orch.hot_demand": "demand above threshold",
        "orch.peer_share": "Selected-model completeness on peer: {pct}%",
        "orch.thresholds": "Ping threshold: {ping} ms · route budget: {budget} ms · replication target: {target}",
        "orch.help.title": "Orchestrator: how it works",
        "orch.help.body": "A clone is a copy of a model layer on another node. \"Clones\" — live copies found, \"Target\" — copies needed for resilience, \"Deficit\" — copies missing.\n\n\"Demand\" grows when a generation route uses a remote layer; hot layers replicate earlier. \"Load\" is average holder occupancy: overloaded nodes get penalised.\n\nRoutes are built from ping, queue, load, bandwidth, model completeness and memory (RAM/VRAM faster than disk). If a node vanishes or ping exceeds the threshold, the route rebuilds automatically (R16).",
    },
}


def _normalize(language: str | None) -> str:
    code = str(language or "ru").strip().lower()
    return code if code in LANGUAGES else "ru"


class I18n:
    """Текущий язык UI и подписчики на смену (без перезапуска)."""

    def __init__(self, language: str = "ru") -> None:
        self._language = _normalize(language)
        self._callbacks: list[Callable[[], None]] = []

    @property
    def language(self) -> str:
        return self._language

    def set_language(self, language: str | None) -> None:
        normalized = _normalize(language)
        if normalized == self._language:
            return
        self._language = normalized
        for callback in list(self._callbacks):
            callback()

    def subscribe(self, callback: Callable[[], None]) -> None:
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    def unsubscribe(self, callback: Callable[[], None]) -> None:
        if callback in self._callbacks:
            self._callbacks.remove(callback)

    def t(self, key: str, **kwargs: object) -> str:
        template = STRINGS[self._language].get(key) or STRINGS["ru"].get(key) or key
        if not kwargs:
            return template
        try:
            return template.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            return template


_current = I18n()


def t(key: str, **kwargs: object) -> str:
    return _current.t(key, **kwargs)


def language() -> str:
    return _current.language


def set_language(language: str | None) -> None:
    _current.set_language(language)


def subscribe(callback: Callable[[], None]) -> None:
    _current.subscribe(callback)


def unsubscribe(callback: Callable[[], None]) -> None:
    _current.unsubscribe(callback)


def install(language: str | None) -> None:
    """Установить язык при старте приложения (до создания окон)."""
    _current.set_language(language)


def available_languages() -> tuple[str, str]:
    return LANGUAGES


__all__ = [
    "LANGUAGES",
    "STRINGS",
    "I18n",
    "t",
    "language",
    "set_language",
    "subscribe",
    "unsubscribe",
    "install",
    "available_languages",
]
