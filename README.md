# TorrAi

**Распределённое хранение и запуск локальных ИИ-моделей в стиле BitTorrent.**
**Torrent-style distribution and local execution of AI models.**

![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey)
![Status](https://img.shields.io/badge/status-beta-yellowgreen)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![CI](https://github.com/verabykova201504-maker/TorrAi/actions/workflows/ci.yml/badge.svg)

🌐 **Русский** · [English](#english) · [GitHub Pages](https://verabykova201504-maker.github.io/TorrAi/) · [Подробная документация (RU)](docs/README.ru.md) · [Detailed documentation (EN)](docs/README.en.md) · [Архитектура](docs/ARCHITECTURE.ru.md) · [Architecture](docs/ARCHITECTURE.en.md) · [Правила R1–R33](docs/RULES.md)

---

## Русский

### Кратко

TorrAi — настольное приложение на PySide6 и локальный OpenAI-совместимый API, которые
хранят, проверяют, раздают и запускают ИИ-модели как торренты. Модель нарезается на слои,
каждый слой можно держать локально или запрашивать у других узлов; интерфейс повторяет
uTorrent — список релизов, пиры, карта слоёв, скорости, сидинг, чат с потоковым выводом.

**Простыми словами:** скачивать всю модель не обязательно. Импортируй её по прямой
ссылке с маленьким лимитом места — TorrAi сохранит начало файла («кусочек»), а
недостающие слои посчитают другие участники сети или TorrAi докачает их позже.
Готовые прямые ссылки на модели: [каталог моделей](docs/MODELS.ru.md).

### Возможности

- **uTorrent-подобный UI** — таблица релизов, вкладки «Общее / Слои / Файлы / Пиры / Трекеры / Скорость / Инференс», статистика, лог.
- **Упрощённый импорт по ссылке** — вставьте HTTP(S)-ссылку на `.gguf`, задайте лимит места, скачайте с прогрессом или **в фоне**; TorrAi соберёт подписанный манифест/торрент, проверит куски и предложит опубликовать/открыть чат. Загружаемая модель сразу видна в списке торрентов и в чате с прогрессом; отправить сообщение можно после полной загрузки и проверки. Если лимит места меньше размера модели, TorrAi сохранит только выделенную часть, создаст полный манифест и пометит релиз как «недокачанная» (ожидание других сидов; фоновая частичная загрузка авто-продолжится при появлении пира).
- **Публичный каталог релизов** — «Опубликовать» кладёт подписанный манифест в общий каталог BEP44 (подписанные слоты + сжатые чанки манифеста); запись каталога появляется только после публикации всех чанков, а при недоступности узлов DHT публикация считается неуспешной. На другой машине кнопка «🌐 Каталог сети» показывает опубликованные релизы, проверяет подпись Ed25519, закрепляет ключ издателя и качает слои через DHT. Нужны одинаковый `mesh_secret` и публичный DHT, а для скачивания через интернет — внешний адрес и проброс TCP/UDP портов. Диалог поиска можно закрыть в любой момент: фоновый поток отменяется и безопасно завершается, а сессия libtorrent DHT сериализует операции, поэтому поиск не мешает публикации.
- **Мастер импорта** — кнопка «＋ Добавить» открывает единый пошаговый мастер (источник → параметры → проверка) для URL, локального `.gguf`, `.torrent` и magnet с живой валидацией; импорт локального файла идёт в фоне с прогрессом.
- **BitTorrent-хранилище** — sparse-файлы, квоты HDD/SSD, hardlink-сидинг, `libtorrent 2.1` или встроенная симуляция, DHT, web-seeds и BEP19.
- **Доверие** — подписи Ed25519, SHA-256 файлов/кусков/слоёв, карантин, вердикты, репутация, кредиты и правила R1–R33.
- **Распределённый инференс** — планировщик делит слои на локальные и удалённые, RPC идёт по TLS + HMAC, KV-кэш живёт на владельце слоя.
- **Логический оркестратор** — клоны слоёв на диске и в RAM/VRAM, доля готовой модели у пира, пинг/RTT/полоса/очередь/нагрузка, репликация редких и горячих слоёв, выбор сида и перестроение маршрута R16; наблюдение в UI и `/v1/orchestrator/state`.
- **Гибридная сеть и онбординг** — при первом запуске компактное окно с описанием нагрузки на CPU/GPU/VRAM/ОЗУ/диск/сеть и обязательным согласием; LAN и Интернет (DHT, пиры, web-seeds) работают вместе, источники и маршрут переключаются автоматически.
- **ОЗУ + HDD и токены** — вкладка с двумя прогрессами (проверенные слои на диске → загрузка в ОЗУ/VRAM), статус «Готовность ОК», предупреждение об энергозависимости ОЗУ и счётчики «Запрошено из сети / Отдано в сеть (токенов)».
- **Бандлы** — модель и код агента упаковываются в один подписанный релиз с хешами компонентов и `.torrent`.
- **Локальный API** — `/v1/models`, `/v1/status`, `/v1/orchestrator/state`, `/v1/chat/completions` (SSE), `/v1/images/generations`, `/v1/audio/speech`.
- **Только реальный инференс** — ответы в чате и API приходят от настоящей модели (локально, через распределённые слои или внешний OpenAI-совместимый сервер); если модель или слой недоступны, показывается явная ошибка, а не имитация.

- **Параметры генерации в чате** — компактная таблица с флажком «Авто» для температуры, Top-P, длины ответа, контекста и seed; при включённом «Авто» ползунок скрыт, значение подставляется автоматически, описание доступно в подсказке.

### Быстрый старт

Требуется Python 3.10+.

```powershell
python -m pip install -r requirements.txt
python run.py
```

Альтернатива для Windows: `run.bat`.

При первом запуске создаётся `~/.torrai` с моделями, торрентами, ключами, каталогом и SQLite.
Пустой список релизов — нормальное состояние: добавьте модель через «＋ Добавить» (URL, файл,
`.torrent` или magnet). При первом запуске чат пуст, а удаление последнего чата больше не
создаёт новый — сессия сохраняется только после первого сообщения или явной кнопки «Новый чат».
Перед стартапом TorrAi показывает компактное окно о нагрузке на ПК и хранении данных:
продолжить можно только после согласия, режимы сети вручную не выбираются — по умолчанию
включён гибридный «LAN + Интернет (DHT/пиры/web-seeds)».

### Проверка

```powershell
python -m unittest discover -s tests -v   # unit/integration tests
python tests/smoke_ui.py                  # headless UI smoke test
$env:PYTHONPATH='.'; python tests/simulate_process.py  # end-to-end simulation
```

### Документация

| Документ | Русский | English |
|---|---|---|
| Краткий обзор | этот файл | [this file](#english) |
| Подробное описание | [docs/README.ru.md](docs/README.ru.md) | [docs/README.en.md](docs/README.en.md) |
| Архитектура и схемы | [docs/ARCHITECTURE.ru.md](docs/ARCHITECTURE.ru.md) | [docs/ARCHITECTURE.en.md](docs/ARCHITECTURE.en.md) |
| Правила R1–R33 и W1–W7 | [docs/RULES.md](docs/RULES.md) | [docs/RULES.en.md](docs/RULES.en.md) |
| План развития (функции и UI) | [docs/PLAN.md](docs/PLAN.md) | [docs/PLAN.en.md](docs/PLAN.en.md) |
| История изменений | [CHANGELOG.md](CHANGELOG.md) | [CHANGELOG.md](CHANGELOG.md) |
| GitHub Pages | [docs/index.md](docs/index.md) | [docs/index.md](docs/index.md) |
| Участие и безопасность | [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) | [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) |

### Статус

Это работающий сквозной прототип, а не production P2P-сеть. Настоящие веса не входят в
репозиторий: модель добавляется импортом, а чат отвечает только реальным forward — при
недоступной модели или слое показывается ошибка. Имитаций и «демо-ответов» нет.
Полная криптографическая уникальность узлов и глобальный консенсус каталога остаются
открытыми задачами. Подробности — в [ограничениях](docs/README.ru.md#ограничения-текущей-версии).

---

## English

### In short

TorrAi is a PySide6 desktop app plus a local OpenAI-compatible API that stores, verifies,
seeds and runs AI models like torrents. A model is split into layers; each layer can live
locally or be requested from other nodes. The UI follows uTorrent: releases, peers, a layer
map, speeds, seeding and a streaming chat.

**In short:** you do not need to download the whole model. Import it by direct link
with a small space limit — TorrAi keeps the beginning of the file (a "piece") and
other network participants compute the missing layers, or TorrAi fetches the rest
later. Ready-made direct model links: [model catalog](docs/MODELS.en.md).

### Highlights

- **uTorrent-like UI** — release table, tabs for overview / layers / files / peers / trackers / speed / inference, statistics and a log.
- **Simple URL import** — paste an HTTP(S) link to a `.gguf`, set a disk-space limit, download with progress or **in background**; TorrAi builds a signed manifest/torrent, verifies pieces and offers to publish/open chat. A downloading model is visible immediately in the torrent list and chat picker with progress; sending is enabled after the download is complete and verified. If the space limit is smaller than the model, TorrAi keeps only the allocated part, creates a full manifest and marks the release as "partial" (waiting for other seeds; background partial import auto-resumes when a peer appears).
- **Public release catalog** — Publish registers the signed manifest in a shared BEP44 catalog (signed slots + compressed manifest chunks); the catalog entry appears only after every manifest chunk is published, and when no DHT nodes are available publication is reported as failed. On another machine the **🌐 Network catalog** button lists published releases, verifies the Ed25519 manifest, pins the publisher key and downloads layers over DHT. Both machines need the same `mesh_secret` and public DHT enabled; cross-Internet layer downloads additionally require an external host and forwarded TCP/UDP ports.
- **Import wizard** — the "+ Add" button opens one stepped wizard (source → details → review) for URL, local `.gguf`, `.torrent` and magnet with live validation; local-file import runs in the background with progress.
- **BitTorrent storage** — sparse files, HDD/SSD quotas, hardlink seeding, `libtorrent 2.1` or the built-in simulation, DHT, web-seeds and BEP19.
- **Trust** — Ed25519 signatures, SHA-256 for files, pieces and layers, quarantine, verdicts, reputation, credits and rules R1–R33.
- **Distributed inference** — the planner splits layers into local and remote ones, RPC uses TLS + HMAC, and the KV cache stays on the layer owner.
- **Logical orchestrator** — layer clones on disk and in RAM/VRAM, per-peer model completeness, ping/RTT/bandwidth/queue/load telemetry, replication of rare and hot layers, seed choice and R16 rerouting; visible in the UI and `/v1/orchestrator/state`.
- **Hybrid network and onboarding** — the first launch shows a compact notice about CPU/GPU/VRAM/RAM/disk/network load with mandatory consent; LAN and Internet (DHT, peers, web-seeds) work together and sources/routes switch automatically.
- **RAM + HDD and tokens** — a tab with two progress bars (verified layers on disk → load into RAM/VRAM), a "Ready OK" status, a RAM volatility warning and "Requested from network / Served to network (tokens)" counters.
- **Bundles** — a model plus agent code packed into one signed release with component hashes and a `.torrent`.
- **Local API** — `/v1/models`, `/v1/status`, `/v1/orchestrator/state`, `/v1/chat/completions` (SSE), `/v1/images/generations`, `/v1/audio/speech`.
- **Real inference only** — chat and API answers come from a real model (locally, via distributed layers, or an external OpenAI-compatible server); if the model or a layer is unavailable, an explicit error is shown instead of an imitation.

- **Chat generation parameters** — a compact table with an **Auto** checkbox for temperature, Top-P, answer length, context, and seed; with Auto on, the slider is hidden and the value is applied automatically, while the description is available as a tooltip.

### Quick start

Python 3.10+ is required.

```powershell
python -m pip install -r requirements.txt
python run.py
```

Windows shortcut: `run.bat`.

The first launch creates `~/.torrai` with models, torrents, keys, the catalog and SQLite.
An empty release list is normal: add a model via "+ Add" (URL, file, `.torrent` or magnet).
Chat starts empty, and deleting the last chat no longer recreates one — a session is saved
only after the first message or an explicit "New chat". Before startup
TorrAi shows a compact notice about PC load and data storage: continuing requires consent, and
network modes are not chosen manually — the default is hybrid "LAN + Internet
(DHT/peers/web-seeds)".

### Tests

```powershell
python -m unittest discover -s tests -v   # unit/integration tests
python tests/smoke_ui.py                  # headless UI smoke test
$env:PYTHONPATH='.'; python tests/simulate_process.py  # end-to-end simulation
```

### Documentation

| Document | Russian | English |
|---|---|---|
| Short overview | [этот файл](#русский) | this file |
| Detailed guide | [docs/README.ru.md](docs/README.ru.md) | [docs/README.en.md](docs/README.en.md) |
| Architecture and diagrams | [docs/ARCHITECTURE.ru.md](docs/ARCHITECTURE.ru.md) | [docs/ARCHITECTURE.en.md](docs/ARCHITECTURE.en.md) |
| Rules R1–R33 and W1–W7 | [docs/RULES.md](docs/RULES.md) | [docs/RULES.en.md](docs/RULES.en.md) |
| Development plan (features and UI) | [docs/PLAN.md](docs/PLAN.md) | [docs/PLAN.en.md](docs/PLAN.en.md) |
| Changelog | [CHANGELOG.md](CHANGELOG.md) | [CHANGELOG.md](CHANGELOG.md) |
| GitHub Pages | [docs/index.md](docs/index.md) | [docs/index.md](docs/index.md) |
| Contributing and security | [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) | [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) |

### Status

This is a working end-to-end prototype, not a production P2P network. Real weights are not
included: models are added by import, and chat answers only via real forward — an unavailable
model or layer surfaces an explicit error. There are no imitations or "demo answers".
Full cryptographic node uniqueness and global catalog consensus remain open
problems. See [limitations](docs/README.en.md#limitations-of-the-current-version) for details.

---

## Участие · Contributing

Обязательный workflow для агентов и контрибьюторов: [AGENTS.md](AGENTS.md) ·
[CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md). После каждого значимого
изменения работайте по [плану развития](docs/PLAN.md), обновляйте документацию RU/EN,
делайте атомарный коммит и отправляйте его в `origin/main` (правила W1–W7).

Mandatory workflow for agents and contributors: [AGENTS.md](AGENTS.md) ·
[CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md). After every meaningful change,
follow the [development plan](docs/PLAN.en.md), update the RU/EN docs, make an atomic commit
and push it to `origin/main` (rules W1–W7).

## Лицензия · License

MIT — см. [LICENSE](LICENSE). / MIT — see [LICENSE](LICENSE).

## Ключевые слова · Keywords

TorrAi, torrent AI models, P2P LLM, distributed inference, distributed AI, local AI, local LLM,
GGUF, llama.cpp, BitTorrent for models, DHT BEP44, Ed25519, OpenAI-compatible API, PySide6, Qt,
Python, decentralized AI, peer-to-peer inference, model distribution, uTorrent-style UI,
layer orchestration, rare-layer replication, hot-layer replication, ping-based routing,
hybrid LAN and DHT networking, RAM and HDD layer cache, token counters,
распределённый запуск ИИ-моделей, торрент-раздача моделей, локальные LLM, P2P-инференс,
оркестратор слоёв, репликация редких и горячих слоёв, маршрутизация по пингу,
гибридная сеть LAN + DHT, кэш слоёв в ОЗУ и на HDD, счётчики токенов.

