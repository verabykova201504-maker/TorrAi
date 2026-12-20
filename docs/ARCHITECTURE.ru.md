# Архитектура TorrAi (RU)

> 🌐 **Язык / Language:** **Русский** · [English](ARCHITECTURE.en.md) · [Краткий обзор](../README.md) · [Подробно](README.ru.md) · [Правила R1–R33](RULES.md)

Документ описывает крупные компоненты, потоки данных и точки доверия. Схемы используют
Mermaid и отображаются на GitHub без дополнительных плагинов.

## 1. Компоненты системы

```mermaid
flowchart TB
    subgraph Clients["Клиенты"]
        USER["Пользователь"]
        EXT["Внешний OpenAI-клиент"]
    end

    subgraph UI["Интерфейс и API"]
        QT["PySide6 UI<br/>Торренты · Чат · Статистика · Настройки"]
        API["Local API<br/>/v1/models · /v1/chat/completions · /v1/status"]
    end

    subgraph APP["ApplicationService — оркестратор"]
        ORCH["Каталог · настройки · SQLite"]
        GW["ChatGateway<br/>сессии · стриминг · очередь"]
        PLAN["Планировщик слоёв<br/>R7 · R8"]
        RT["RuntimeManager<br/>openai · llama-server · distributed"]
    end

    subgraph TRUST["Доверие"]
        SIGN["Подписи Ed25519<br/>SHA-256 · карантин"]
        REP["Репутация · кредиты<br/>R12 · R20–R33"]
    end

    subgraph STORAGE["Хранилище"]
        ST["StorageManager<br/>sparse · квоты · hardlink"]
        GGUF["GGUF v3<br/>парсер и ядро"]
    end

    subgraph SWARM["Сварм"]
        LT["libtorrent / симуляция"]
        WS["Web-seeds · BEP19"]
        DHT["DHT BEP44 · LAN multicast"]
    end

    subgraph NODES["Узлы слоёв"]
        LNS["LayerNodeServer<br/>TLS + HMAC + SHA-256"]
        RLC["RemoteLayerClient"]
    end

    subgraph EXTNET["Внешние системы"]
        PEERS["Пиры и трекеры"]
        DHTNET["Публичный DHT"]
        HTTP["HTTP(S) web-seeds"]
        LLM["llama-server / Ollama / OpenAI"]
    end

    USER --> QT
    EXT --> API
    QT --> ORCH
    API --> GW
    ORCH --> GW
    ORCH --> ST
    ORCH --> SIGN
    ORCH --> LT
    ORCH --> DHT
    GW --> PLAN
    GW --> RT
    GW --> REP
    PLAN --> RLC
    RT --> LLM
    RLC --> LNS
    LT --> PEERS
    WS --> HTTP
    DHT --> DHTNET
    LT --> ST
    WS --> ST
    ST --> GGUF
    LNS --> GGUF
    SIGN --> ST
```

### Ключевые связи

| Компонент | Отвечает за | Основные файлы |
|---|---|---|
| `UI` | онбординг, окно, таблица релизов, детали (включая ОЗУ + HDD), чат, настройки, статистика, правила | `torr_ai/ui/*` |
| `ApplicationService` | сборка подсистем, каталог, настройки, SQLite, фоновые задачи | `torr_ai/app/service.py` |
| `SwarmService` | загрузка/раздача, очередь загрузок, приоритеты, сидинг | `torr_ai/swarm/service.py` |
| `ChatGateway` | сессии, стриминг, отмена, очередь генерации, метрики | `torr_ai/inference/gateway.py` |
| `Планировщик` | критические слои, rarest-first, маршрут local/remote, пинг/очередь/нагрузка/память | `torr_ai/inference/planner.py` |
| `Оркестратор` | телеметрия клонов, цель репликации, выбор сидов, перестроение маршрута R16, снимок наблюдения | `torr_ai/inference/orchestrator.py` |
| `Trust` | подписи, хеши, вердикты, репутация, кредиты, R12/R20–R33 | `torr_ai/trust/*` |
| `Storage` | квоты, sparse-файлы, hardlink-сидинг, GGUF | `torr_ai/storage/*` |
| `Сварм` | libtorrent/симуляция, DHT, web-seeds, LAN-обнаружение | `torr_ai/swarm/*` |
| `Узлы слоёв` | публикация/поиск узлов, RPC слоёв, KV, TLS+HMAC | `torr_ai/inference/node.py`, `torr_ai/swarm/dht.py` |
| `Local API` | OpenAI-совместимые эндпоинты | `torr_ai/inference/api.py` |

## 2. Жизненный цикл релиза

```mermaid
sequenceDiagram
    autonumber
    actor U as Пользователь
    participant APP as ApplicationService
    participant TR as Trust
    participant SW as Swarm
    participant ST as Storage

    U->>APP: Добавить .torrent / magnet / бандл
    APP->>TR: Проверить подпись манифеста
    TR-->>APP: Вердикт R1/R2
    APP->>ST: Выделить sparse-файл, проверить квоту R5
    APP->>SW: Поставить в очередь загрузки R6/R7
    SW->>ST: Записать куски и проверить SHA-256/SHA-1
    U->>APP: «Перепроверить»
    APP->>TR: Сверить наличные куски с подписанными хешами
    TR-->>APP: Готово R1/R6
    APP->>ST: Создать hardlink-сидинг
    APP-->>U: Можно запускать R13 и публиковать
```

Порядок важен: сеть не считается источником истины. Куски принимаются только после проверки
против подписанного манифеста, а сидинг и публикация — только после полной проверки.

## 2.1. Логический оркестратор торрент-слоя

`LayerOrchestrator` наблюдает за каталогом клонов каждого слоя: какие узлы держат слой на диске, какие уже имеют его в RAM/VRAM, какой пинг/очередь/нагрузка у клона, сколько живых копий есть в рое. На основе этого он:

- считает целевую репликацию `layer_replication_target..max_target` и поднимает приоритет редких/критических слоёв, горячих слоёв с высоким спросом (`hot_layer_demand_threshold`) и перегруженных клонов (`hot_layer_load_threshold`), не путая затухание спроса с точностью системных часов;
- выбирает сид по минимальной стоимости `пинг + очередь + нагрузка + холодный диск + штраф за неполную модель` минус бонус за полосу, распределяя нагрузку между равными клонами (`seed_usage_penalty_ms`) и предпочитая RAM/VRAM;
- учитывает долю готовой модели у пира (`release_totals`, `release_shares`, `release_memory_shares`) и обновляет её из `/v1/node/info`, поэтому узел с половиной слоёв не выглядит равным полной копии;
- строит маршрут инференса с минимальной суммарной стоимостью, предпочитая длинные локальные сегменты уже скачанной модели;
- считает `route_ping_budget_ms` по чистому сетевому RTT, а очередь/нагрузку/холодный диск учитывает отдельно в `total_cost_ms`;
- перестраивает маршрут при отказе клона или деградации пинга выше порога, сохраняя работающие сегменты;
- сбрасывает счётчик отказов и обновляет задержку после успешного RPC (`mark_success`), а `observe` применяет EMA к `latency_ms`;
- сопоставляет телеметрию по точному `host:port`, не смешивая узлы на одном хосте, и троттлит репликацию отдельно для каждого релиза;
- отдаёт снимок телеметрии (клоны, диск/RAM, доля модели, пинги/RTT/полоса, нагрузка, очереди, маршруты, квоты, токены, события) в `/v1/status`, `GET /v1/orchestrator/state` и во вкладку UI «Оркестратор».

Ключевые настройки: `max_hop_latency_ms`, `route_ping_budget_ms`, `route_transition_ms`, `queue_wait_ms`, `load_penalty_ms`, `cold_layer_penalty_ms`, `incomplete_model_penalty_ms`, `bandwidth_bonus_ms`, `reference_bandwidth_mbps`, `seed_usage_penalty_ms`, `hot_layer_demand_threshold`, `hot_layer_load_threshold`, `prefer_local_ping_ms`, `layer_replication_target`, `layer_replication_max_target`, `auto_replicate_layers`, `replication_interval_s`, `orchestrator_interval_s`, `ping_probe_timeout_ms`, `hybrid_network`.

### 2.2. Онбординг, ОЗУ + HDD и счётчики токенов

До `service.start()` UI показывает `WelcomeDialog`, если в настройках нет `onboarding_accepted`. Диалог не даёт продолжить без согласия, при принятии сохраняет `onboarding_accepted`, `hybrid_network`, `remote_nodes_allowed`, `discovery_enabled`, `layer_node_dht` и `webseeds_enabled`, после чего движок стартует. Ручного выбора LAN/Интернет нет: `network_mode` в `ApplicationService` всегда сообщает гибридный режим, а источники и R16-маршрут выбираются автоматически.

Вкладка «ОЗУ + HDD» использует `model_completeness()` и `local_ready_layers()`: первый прогресс — проверенные слои на HDD, второй — загруженные в RAM/VRAM, статус «Готовность ОК» требует полной проверки, `runtime_loaded` и совпадения warm/local. Счётчики `token_counters()` складываются из `RemoteLayerClient.requested_tokens` (forward-RPC к удалённым слоям) и `LayerNodeServer.telemetry().served_tokens` (forward-RPC, обслуженные вашим узлом); они попадают в статус-бар, сводку оркестратора, чат, статистику и окно докачки. Телеметрия узла отдаёт `bandwidth_mbps` в Мбит/с, UI переводит её в байты/с.

### 2.3. Публичный каталог релизов (PUB-01)

`ApplicationService.publish_release()` после проверки согласия и подписи манифеста передаёт его в `DhtLayerDiscovery.publish_catalog()`. Каталог хранится в публичном DHT (BEP44) отдельно от каталога узлов:

- 8 слотов BEP44 (`torr-ai-release-catalog-v1:<slot>`, до 4 записей в слоте, TTL 3600 с) содержат HMAC-подписанные `mesh_secret` метаданные релиза (имя, размер, число слоёв, лицензия, infohash, ключ издателя, число чанков и SHA-256 сжатого манифеста);
- сам подписанный манифест сжимается gzip и раскладывается на HMAC-подписанные чанки (560 байт, до 64) под солью `torr-ai-release-manifest-v1:<release>:<index>`, чтобы уложиться в лимит BEP44;
- `search_catalog()` опрашивает все слоты, проверяет HMAC, Ed25519-подпись DHT-записи и свежесть; `fetch_catalog_manifest()` собирает чанки, сверяет SHA-256 и gzip, а `import_catalog_release()` проверяет Ed25519-подпись самого манифеста, закрепляет ключ издателя в `pinned_public_keys` (R3) и отклоняет дубли по release_id/infohash. Подменённые слоты и чанки без секрета сети отбрасываются;
- UI-кнопка «🌐 Каталог сети» (`PublicCatalogDialog` в `ui/dialogs.py`) запускает фоновый поиск, показывает таблицу релизов и после подтверждения ключа издателя импортирует релиз и пытается скачать слои через `download_from_dht()`;
- `start()` предупреждает, если публичный DHT включён, `layer_node_host` пуст, а рекламируется локальный/приватный адрес: TorrAi сначала пытается определить публичный IP автоматически (HTTPS); если определить не удалось, из интернета такой адрес недоступен — нужен ручной внешний IP/hostname и проброс TCP-порта узла и UDP-порта DHT; дополнительно TorrAi best-effort пробует открыть TCP/UDP порты через UPnP IGD и пишет в лог результат (без UPnP/при CGNAT нужен ручной проброс);
- публикация считается успешной только если транспорт DHT подтвердил запись хотя бы на одном удалённом узле (`dht_put_alert.num_success > 0`); нулевой результат — не успех, `LibtorrentDhtSession.put()` повторяет запись до дедлайна (OPS-15). Повтор ограничен интервалом 2 с: каждая BEP44-публикация отправляет get+put всем узлам, а встроенный DOS-blocker libtorrent банит IP с частотой выше 5 пакетов/с на 300 с (на Ubuntu три loopback-сессии делят один IP и переставали отвечать). Слот каталога не публикуется, пока не приняты все чанки манифеста. Проверено на реальном libtorrent DHT (`RealDhtCatalogTests`: три loopback-сессии, publish→search→fetch многочанкового подписанного манифеста), но физический проброс портов между двумя машинами требует ручной проверки.
- поиск каталога в UI (`_CatalogSearchWorker`) отменяется при закрытии диалога и удерживается `_ThreadKeeper` до `finished`, а `LibtorrentDhtSession` сериализует `put/get/add_node/stop/_drain` через `RLock`: фоновый публикатор и поиск не крадут алерты друг друга через `pop_alerts()`. Те же правила жизни QThread действуют для URL- и локального импорта (ERR-14).

Ограничение: записи слотов и чанков не имеют CAS (BEP44 read-modify-write), поэтому при одновременной публикации в один слот запись может временно перетереться; TTL 1 час требует переопубликации (фоновая задача делает её периодически). Видимость через интернет зависит от NAT/файрвола и одинакового `mesh_secret` на обеих машинах.

## 3. Путь инференса

```mermaid
sequenceDiagram
    autonumber
    participant C as Чат / API
    participant G as ChatGateway
    participant P as Планировщик
    participant L as Локальные слои
    participant R as Удалённый узел
    participant K as KV-кэш владельца

    C->>G: prompt + priority
    G->>P: build_plan()
    P-->>G: local/remote + route
    G->>L: forward по локальным слоям
    L->>K: читать и обновить KV
    G->>R: POST /v1/forward (TLS + HMAC + ваучер)
    R->>K: KV диапазона слоёв
    R-->>G: активации + KV + подпись
    G->>G: проверить SHA-256 R1/R9
    G-->>C: SSE-чанки · Stop · метрики
```

- Локальные и удалённые слои выбирает планировщик; маршрут группируется по узлам.
- KV-кэш живёт на владельце диапазона слоёв и не передаётся целиком.
- Удалённый ответ проверяется по подписи и хешу; при потере узла генерация прерывается (R16).
- `Stop` отменяет генерацию в рантайме, даже если адаптер не прислал финальный чанк (R15).

## 4. Карта модулей

```mermaid
flowchart LR
    subgraph core["core"]
        MODELS["models.py<br/>Manifest · LayerInfo · Settings"]
        RULES["rules.py<br/>R1–R19"]
        EVENTS["events.py<br/>EventBus"]
        AUTO["autoconfig.py"]
        MULTI["multimodal.py"]
        PATHS["paths.py · pieces.py"]
    end

    subgraph app["app"]
        SERVICE["service.py"]
        STATE["state.py"]
        CATALOG["catalog.py"]
        SETTINGS["settings_store.py"]
    end

    subgraph swarm["swarm"]
        BACKEND["backend.py"]
        SERVICE2["service.py"]
        BEP19["bep19.py"]
        WEBSEED["webseed.py"]
        DISCOVERY["discovery.py"]
        DHT["dht.py"]
    end

    subgraph inference["inference"]
        ADAPTERS["adapters.py"]
        GATEWAY["gateway.py"]
        PLANNER["planner.py"]
        NODE["node.py"]
        GGUF["gguf.py"]
        API["api.py"]
        SCHED["scheduler.py"]
        TLS["tls.py"]
    end

    subgraph trust["trust"]
        SIGNING["signing.py"]
        REPUTATION["reputation.py"]
        CREDITS["credits.py"]
        OBSERVER["observer_key.py"]
    end

    subgraph storage["storage"]
        CACHE["cache.py"]
    end

    subgraph pack["pack"]
        BUNDLE["bundle.py"]
        FETCH["fetch.py"]
    end

    SERVICE --> STATE
    SERVICE --> CATALOG
    SERVICE --> SETTINGS
    SERVICE --> SERVICE2
    SERVICE --> DISCOVERY
    SERVICE --> DHT
    SERVICE --> GATEWAY
    SERVICE --> NODE
    SERVICE --> CACHE
    SERVICE --> SIGNING
    SERVICE --> BUNDLE
    GATEWAY --> ADAPTERS
    GATEWAY --> PLANNER
    GATEWAY --> SCHED
    GATEWAY --> STATE
    PLANNER --> RULES
    NODE --> SIGNING
    NODE --> REPUTATION
    NODE --> CREDITS
    NODE --> GGUF
    SERVICE2 --> BACKEND
    SERVICE2 --> BEP19
    BACKEND --> WEBSEED
    DHT --> DISCOVERY
    BUNDLE --> FETCH
    SIGNING --> MODELS
    RULES --> MODELS
```

## 5. Потоки и хранилище

- **Потоки:** сварм и генерация работают в фоновых потоках; Qt получает сигналы через мосты
  (`EventBus` → `Signal`). Таблицы обновляются с частотой 5 Гц, сетка слоёв виртуализирована.
- **Данные:** `~/.torrai/models`, `torrents`, `seeds`, `quarantine`, `trust`, `catalog.json`,
  `state/torrai.sqlite3`, `settings.json`, `chat_media`.
- **Секреты:** `trust/dev_key.key` — ключ каталога; `trust/observer_key.key` — независимый ключ
  наблюдателя; `mesh_secret` задаётся в настройках и не хранится в репозитории.
- **Сеть:** libtorrent при наличии `.torrent`, иначе симуляция; DHT и LAN-обнаружение работают
  параллельно; web-seeds используются для холодного старта и догрузки.

## 6. Точки доверия

```mermaid
flowchart LR
    MANIFEST["Подписанный манифест<br/>Ed25519 + SHA-256"] --> VERIFY["Проверка R1/R2/R4"]
    VERIFY --> QUARANTINE["Карантин<br/>до проверки"]
    VERIFY --> CACHE["Рабочий кэш"]
    CACHE --> SEED["Сидинг R6"]
    CACHE --> RUN["Run R8/R13"]
    RUN --> RPC["Удалённый RPC<br/>TLS + HMAC R9"]
    RPC --> HASH["Сверка SHA-256 слоя R1"]
    HASH --> GEN["Генерация R14–R16"]
    REP["Репутация и кредиты<br/>R12/R20–R33"] --> RPC
    REP --> SEED
```

Ни один сетевой ответ не попадает в рабочий кэш без проверки хеша и подписи. Репутация и
кредиты влияют на выбор узлов, но не заменяют криптографическую проверку.

## 6.1. Исследование CAS/консенсуса каталога (TRUST-04)

Текущий каталог DHT обновляется read-modify-write: чтение индекса,
слияние со своей записью, запись обратно. В libtorrent 2.1 нет CAS для
BEP44 mutable items, поэтому при одновременной публикации двумя узлами
один из них может потерять запись до следующего переопубликования
(частично смягчается R28-слотами и персональными шардами).

Варианты для будущего прототипа:

| Вариант | Идея | Плюсы | Минусы/риски |
|---|---|---|---|
| Append-only журнал в DHT | Каждая публикация — отдельная запись под ключом `H(release, seq)`, читатель собирает union и выбирает max seq | Нет гонок записи; работает на существующем BEP44 | Рост числа ключей; нужна компакция/привязка к подписям |
| CRDT поверх DHT | Состояние каталога как grow-only set с монотонными счётчиками, слияние коммутативно | Естественная сходимость без координатора | Семантика «удаления» узла требует tombstone'ов |
| CAS в новой версии BEP44 / замена DHT | Атомарный compare-and-swap на записи каталога | Сильная согласованность индекса | Нет в libtorrent 2.1; зависит от транспорта |
| Внешний каталог (HTTP) | Подписанный индекс на доверенном хосте с ETag/версиями | Простая атомарность | Централизация, противоречит P2P-цели |

Рекомендуемый следующий шаг прототипа — **append-only журнал** (минимальный
транспортный риск): записи публикуются под монотонными seq, читатель
детерминированно выбирает свежайшую подписанную запись и игнорирует
устаревшие/неподписанные; R28-слоты остаются как шардинг поверх журнала.
Полноценный Byzantine-консенсус каталога вне области прототипа (см.
«Границы доверия» в RULES): gossip-репликация с ограниченным весом уже
закрывает наблюдаемые угрозы без предположения о глобальном PKI.

## 7. Связанные документы

- [Подробное описание](README.ru.md)
- [Правила R1–R33](RULES.md)
- [English architecture](ARCHITECTURE.en.md)
