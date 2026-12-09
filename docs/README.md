# Документация TorrAi · TorrAi documentation

> 🌐 **Русский** · [English](#english) · [Корень репозитория](../README.md)

## Русский

### Навигация

| Документ | Описание |
|---|---|
| [Краткий обзор](../README.md) | что это, ключевые возможности, быстрый старт |
| [Подробное описание](README.ru.md) | все подсистемы, настройки, очереди, API и ограничения |
| [Архитектура](ARCHITECTURE.ru.md) | схемы Mermaid: компоненты, жизненный цикл релиза, инференс, модули, доверие |
| [Правила R1–R33 и W1–W7](RULES.md) | нормативные правила, workflow репозитория и где они реализованы |
| [План развития](PLAN.md) | приоритеты, задачи с ID, критерии приёмки и спецификация интерфейса |
| [GitHub Pages](index.md) | публичная страница документации |
| [AGENTS.md](../AGENTS.md) · [CONTRIBUTING.md](../CONTRIBUTING.md) · [SECURITY.md](../SECURITY.md) | обязательный workflow, коммиты, безопасность |

### Быстрый старт

```powershell
python -m pip install -r requirements.txt
python run.py
```

Тесты и имитации:

```powershell
python -m unittest discover -s tests -v
python tests/smoke_ui.py
$env:PYTHONPATH='.'; python tests/simulate_process.py
```

### Структура репозитория

```text
torr_ai/
  core/       модели данных, EventBus, правила R1–R19
  trust/      подписи, хеши, вердикты, репутация, кредиты, R12/R20–R33
  storage/    квоты, sparse-файлы, hardlink, GGUF-парсер
  swarm/      libtorrent/симуляция, web-seeds, LAN-обнаружение, DHT BEP44
  inference/  планировщик, узлы слоёв, адаптеры, чат-гейтвей, OpenAI API
  app/        SQLite, настройки, каталог, оркестратор
  ui/         главное окно, таблица, детали, чат, настройки, статистика
  pack/       сборка бандлов «модель + агент», загрузка архивов
docs/         подробная документация RU/EN, схемы и GitHub Pages
tests/        unit/integration, smoke UI, сквозная имитация
tools/        check_docs.py и sync_github.ps1 (проверка и синхронизация)
run.py        точка входа
run.bat       запуск на Windows
```

---

## English

### Navigation

| Document | Description |
|---|---|
| [Short overview](../README.md) | what it is, highlights, quick start |
| [Detailed guide](README.en.md) | all subsystems, settings, queues, API and limitations |
| [Architecture](ARCHITECTURE.en.md) | Mermaid diagrams: components, release lifecycle, inference, modules, trust |
| [Rules R1–R33 and W1–W7](RULES.en.md) | normative rules, repository workflow and where they are implemented |
| [Development plan](PLAN.en.md) | priorities, tasks with IDs, acceptance criteria and the interface specification |
| [GitHub Pages](index.md) | public documentation page |
| [AGENTS.md](../AGENTS.md) · [CONTRIBUTING.md](../CONTRIBUTING.md) · [SECURITY.md](../SECURITY.md) | mandatory workflow, commits, security |

### Quick start

```powershell
python -m pip install -r requirements.txt
python run.py
```

Tests and simulations:

```powershell
python -m unittest discover -s tests -v
python tests/smoke_ui.py
$env:PYTHONPATH='.'; python tests/simulate_process.py
```

### Repository layout

```text
torr_ai/
  core/       data models, EventBus, rules R1–R19
  trust/      signatures, hashes, verdicts, reputation, credits, R12/R20–R33
  storage/    quotas, sparse files, hardlinks, GGUF parser
  swarm/      libtorrent/simulation, web-seeds, LAN discovery, BEP44 DHT
  inference/  planner, layer nodes, adapters, chat gateway, OpenAI API
  app/        SQLite, settings, catalog, orchestrator
  ui/         main window, table, details, chat, settings, statistics
  pack/       model + agent bundle packer, archive fetching
docs/         detailed RU/EN documentation, diagrams and GitHub Pages
tests/        unit/integration, UI smoke, end-to-end simulation
tools/        check_docs.py and sync_github.ps1 (checks and GitHub sync)
run.py        entry point
run.bat       Windows launcher
```
