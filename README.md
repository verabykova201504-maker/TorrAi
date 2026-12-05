# TorrAi

**Распределённое хранение и запуск локальных ИИ-моделей в стиле BitTorrent.**
**Torrent-style distribution and local execution of AI models.**

![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey)
![Status](https://img.shields.io/badge/status-working%20prototype-orange)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

🌐 **Русский** · [English](#english) · [GitHub Pages](https://verabykova201504-maker.github.io/TorrAi/) · [Подробная документация (RU)](docs/README.ru.md) · [Detailed documentation (EN)](docs/README.en.md) · [Архитектура](docs/ARCHITECTURE.ru.md) · [Architecture](docs/ARCHITECTURE.en.md) · [Правила R1–R33](docs/RULES.md)

---

## Русский

### Кратко

TorrAi — настольное приложение на PySide6 и локальный OpenAI-совместимый API, которые
хранят, проверяют, раздают и запускают ИИ-модели как торренты. Модель нарезается на слои,
каждый слой можно держать локально или запрашивать у других узлов; интерфейс повторяет
uTorrent — список релизов, пиры, карта слоёв, скорости, сидинг, чат с потоковым выводом.

### Возможности

- **uTorrent-подобный UI** — таблица релизов, вкладки «Общее / Слои / Файлы / Пиры / Трекеры / Скорость / Инференс», статистика, лог.
- **BitTorrent-хранилище** — sparse-файлы, квоты HDD/SSD, hardlink-сидинг, `libtorrent 2.1` или встроенная симуляция, DHT, web-seeds и BEP19.
- **Доверие** — подписи Ed25519, SHA-256 файлов/кусков/слоёв, карантин, вердикты, репутация, кредиты и правила R1–R33.
- **Распределённый инференс** — планировщик делит слои на локальные и удалённые, RPC идёт по TLS + HMAC, KV-кэш живёт на владельце слоя.
- **Логический оркестратор** — клоны слоёв на диске и в RAM/VRAM, пинг/очередь/нагрузка, репликация редких слоёв, выбор сида и перестроение маршрута R16; наблюдение в UI и `/v1/orchestrator/state`.
- **Бандлы** — модель и код агента упаковываются в один подписанный релиз с хешами компонентов и `.torrent`.
- **Локальный API** — `/v1/models`, `/v1/status`, `/v1/orchestrator/state`, `/v1/chat/completions` (SSE), `/v1/images/generations`, `/v1/audio/speech`.
- **Демо-режим** — проверка UI, стриминга, API и статистики без настоящих весов.

### Быстрый старт

Требуется Python 3.10+.

```powershell
python -m pip install -r requirements.txt
python run.py
```

Альтернатива для Windows: `run.bat`.

При первом запуске создаётся `~/.torrai` с моделями, торрентами, ключами, каталогом и SQLite.
Демо-релиз добавляется автоматически, поэтому интерфейс и чат можно проверить сразу.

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
| Правила R1–R33 и W1–W6 | [docs/RULES.md](docs/RULES.md) | [docs/RULES.en.md](docs/RULES.en.md) |
| История изменений | [CHANGELOG.md](CHANGELOG.md) | [CHANGELOG.md](CHANGELOG.md) |
| GitHub Pages | [docs/index.md](docs/index.md) | [docs/index.md](docs/index.md) |
| Участие и безопасность | [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) | [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) |

### Статус

Это работающий сквозной прототип, а не production P2P-сеть. Настоящие веса не входят в
репозиторий: демо-манифест синтетический и проверяет механику подписи, квот и слоёв.
Полная криптографическая уникальность узлов и глобальный консенсус каталога остаются
открытыми задачами. Подробности — в [ограничениях](docs/README.ru.md#ограничения-текущей-версии).

---

## English

### In short

TorrAi is a PySide6 desktop app plus a local OpenAI-compatible API that stores, verifies,
seeds and runs AI models like torrents. A model is split into layers; each layer can live
locally or be requested from other nodes. The UI follows uTorrent: releases, peers, a layer
map, speeds, seeding and a streaming chat.

### Highlights

- **uTorrent-like UI** — release table, tabs for overview / layers / files / peers / trackers / speed / inference, statistics and a log.
- **BitTorrent storage** — sparse files, HDD/SSD quotas, hardlink seeding, `libtorrent 2.1` or the built-in simulation, DHT, web-seeds and BEP19.
- **Trust** — Ed25519 signatures, SHA-256 for files, pieces and layers, quarantine, verdicts, reputation, credits and rules R1–R33.
- **Distributed inference** — the planner splits layers into local and remote ones, RPC uses TLS + HMAC, and the KV cache stays on the layer owner.
- **Logical orchestrator** — layer clones on disk and in RAM/VRAM, ping/queue/load telemetry, rare-layer replication, seed choice and R16 rerouting; visible in the UI and `/v1/orchestrator/state`.
- **Bundles** — a model plus agent code packed into one signed release with component hashes and a `.torrent`.
- **Local API** — `/v1/models`, `/v1/status`, `/v1/orchestrator/state`, `/v1/chat/completions` (SSE), `/v1/images/generations`, `/v1/audio/speech`.
- **Demo mode** — exercise the UI, streaming, API and statistics without real weights.

### Quick start

Python 3.10+ is required.

```powershell
python -m pip install -r requirements.txt
python run.py
```

Windows shortcut: `run.bat`.

The first launch creates `~/.torrai` with models, torrents, keys, the catalog and SQLite.
A demo release is added automatically, so the UI and chat work immediately.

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
| Rules R1–R33 and W1–W6 | [docs/RULES.md](docs/RULES.md) | [docs/RULES.en.md](docs/RULES.en.md) |
| Changelog | [CHANGELOG.md](CHANGELOG.md) | [CHANGELOG.md](CHANGELOG.md) |
| GitHub Pages | [docs/index.md](docs/index.md) | [docs/index.md](docs/index.md) |
| Contributing and security | [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) | [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) |

### Status

This is a working end-to-end prototype, not a production P2P network. Real weights are not
included: the demo manifest is synthetic and only exercises signing, quotas and layer
mechanics. Full cryptographic node uniqueness and global catalog consensus remain open
problems. See [limitations](docs/README.en.md#limitations-of-the-current-version) for details.

---

## Участие · Contributing

Обязательный workflow для агентов и контрибьюторов: [AGENTS.md](AGENTS.md) ·
[CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md). После каждого значимого
изменения обновляйте документацию RU/EN, делайте атомарный коммит и отправляйте его в
`origin/main` (правила W1–W6).

Mandatory workflow for agents and contributors: [AGENTS.md](AGENTS.md) ·
[CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md). After every meaningful change,
update the RU/EN docs, make an atomic commit and push it to `origin/main` (rules W1–W6).

## Лицензия · License

MIT — см. [LICENSE](LICENSE). / MIT — see [LICENSE](LICENSE).

## Ключевые слова · Keywords

TorrAi, torrent AI models, P2P LLM, distributed inference, distributed AI, local AI, local LLM,
GGUF, llama.cpp, BitTorrent for models, DHT BEP44, Ed25519, OpenAI-compatible API, PySide6, Qt,
Python, decentralized AI, peer-to-peer inference, model distribution, uTorrent-style UI,
layer orchestration, rare-layer replication, ping-based routing,
распределённый запуск ИИ-моделей, торрент-раздача моделей, локальные LLM, P2P-инференс,
оркестратор слоёв, репликация редких слоёв, маршрутизация по пингу.

