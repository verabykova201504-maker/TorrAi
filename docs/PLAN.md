# TorrAi — план развития (функциональность и интерфейс)

> 🌐 **Язык / Language:** **Русский** · [English](PLAN.en.md) · [Правила](RULES.md) · [Архитектура](ARCHITECTURE.ru.md) · [Подробно](README.ru.md)

**Статус:** живой документ. Обновляется в том же коммите, что и код (правило W7).
**Версия плана:** 2.21 · 2026-12-20
**Цель:** довести TorrAi от сквозного демо-прототипа до полностью рабочего
локального и распределённого прототипа с понятным, предсказуемым интерфейсом.

---

## 0. Как пользоваться планом

План — единственный источник приоритетов. Перед началом работы агент обязан прочитать
этот файл (и его английское зеркало), выбрать задачу по приоритету и отметить её статус.

### 0.1. Легенда

| Обозначение | Значение |
|---|---|
| ✅ | готово и проверено тестами |
| 🟨 | в работе (указан исполнитель/ветка в PR) |
| ⬜ | запланировано |
| ⛔ | заблокировано (указана причина) |
| 🧪 | реализовано, но требует проверки на реальных данных |
| **P0** | блокер: без этого прототип не работает |
| **P1** | обязательное для «полностью рабочего прототипа» |
| **P2** | важное улучшение, можно после P0/P1 |
| **P3** | развитие и исследования |

### 0.2. Правила ведения плана

1. У каждой работы есть ID (`FIX-01`, `MODEL-03`, `UI-07`, …), приоритет и критерии приёмки.
2. PR/коммит ссылается на ID задачи; статус в плане меняется в том же коммите.
3. Новую работу нельзя начинать «вне плана»: сначала добавьте задачу с ID и критериями.
4. Нельзя закрыть задачу, не выполнив её критерии приёмки и не обновив RU/EN документацию.
5. P0 выполняется раньше P1, P1 — раньше P2. Исключение — явное решение пользователя.
6. Русская и английская версии плана должны совпадать по смыслу и ID.

---

## 1. Определение готовности прототипа (Definition of Done)

Прототип считается «полностью рабочим», когда одновременно выполнено следующее.

### 1.1. Функциональность

- [ ] Чистая установка на Windows 10/11 + Python 3.10+ по `requirements.txt`, запуск `run.py`.
- [ ] Реальная GGUF-модель импортируется из файла, `.torrent`, magnet или HTTP(S)-ссылки.
- [ ] Импорт проверяет SHA-256, подпись манифеста, квоту и лицензию; прогресс, пауза,
      возобновление, отмена и докачка работают без потери данных.
- [ ] Из импортированной модели собирается корректный `.torrent`; libtorrent видит тот же
      расклад файлов, что и манифест, и не сбрасывает прогресс в 0.
- [ ] Второй экземпляр приложения находит релиз (LAN/DHT/web-seed), скачивает, проверяет
      и запускает его.
- [ ] Чат выдаёт реальные токены минимум в одном режиме (`llama-server` или `openai`),
      стриминг, Stop, повтор и ошибки работают предсказуемо.
- [ ] Распределённый режим (`distributed`) либо выдаёт реальный текст на поддерживаемой
      модели, либо честно помечен как экспериментальный и не имитирует ответ.
- [ ] Локальный OpenAI-совместимый API отвечает на `/v1/models`, `/v1/status`,
      `/v1/chat/completions` (SSE) и корректно отдаёт ошибки.
- [ ] Публикация и сидинг требуют явного согласия; карантин и правила R1–R33 не ослаблены.

### 1.2. Интерфейс

- [ ] Нет «мёртвых» кнопок, вкладок-заглушек и пунктов меню без действия.
- [ ] У каждого долгого действия есть прогресс, отмена и понятная ошибка.
- [ ] Пустые, загрузочные и ошибочные состояния оформлены и переведены.
- [ ] Интерфейс переключается между русским и английским без перезапуска.
- [ ] Клавиатурная навигация, фокус, подписи для скринридеров и масштаб шрифта работают.
- [ ] Светлая и тёмная темы; интерфейс не ломается при 125–200% масштабе и узком окне.

### 1.3. Качество

- [ ] `python tools/check_docs.py` — без ошибок.
- [ ] `python -m unittest discover -s tests -v` — зелёный.
- [ ] `python tests/smoke_ui.py` — зелёный.
- [ ] `$env:PYTHONPATH='.'; python tests/simulate_process.py` — все сценарии проходят.
- [ ] CI на GitHub Actions повторяет эти проверки на Windows и Linux (где применимо).
- [ ] Нет mojibake (`?????`), секретов, весов и торрентов в репозитории.

---

## 2. Текущее состояние и разрыв

### 2.1. Проверенная база (на момент аудита)

- Локальный `main` совпадает с `origin/main` (коммит `c7debe2`).
- 147 unit/integration тестов проходят; `tests/smoke_ui.py` и `tests/simulate_process.py` проходят.
- `python tools/check_docs.py` проходит.
- Демо-режим, UI, подписи, квоты, планировщик, оркестратор и локальный API в целом работают.

### 2.2. Блокеры P0 (подтверждены по коду)

| ID | Дефект | Где | Последствие | Что сделать |
|---|---|---|---|---|
| FIX-01 | `FileInfo` используется, но не импортирован | `torr_ai/app/service.py:727` (импорт на `:13`) | `NameError` при импорте по URL | Импортировать `FileInfo` из `torr_ai.core.models` |
| FIX-02 | Импорт несуществующего модуля `torr_ai.pack.bencode` | `torr_ai/app/service.py:738` | `ModuleNotFoundError` при импорте по URL | Использовать `torr_ai.swarm.bep19.encode_bencode` (или добавить тонкий реэкспорт) |
| FIX-03 | Манифест подписывается до заполнения `infohash` | `service.py:735` → `:747` | Подпись становится недействительной | Считать `infohash`, заполнить поле и только потом подписывать |
| FIX-04 | Расклад `.torrent` не совпадает с манифестом | `service.py:739-747` | libtorrent пишет не туда, прогресс сбрасывается в 0 | Единый расклад: multi-file torrent с корнем `release_id` и файлом `model/<name>`, согласованный `save_path`; тест на реальном libtorrent |
| FIX-05 | `Path` не импортирован | `torr_ai/inference/adapters.py:635` | Режим `llama-server` падает при запуске | `from pathlib import Path` + тест запуска |
| FIX-06 | Mojibake `?????` в строках | `service.py:468-558,826-842`, `swarm/backend.py:127,154` | Пользователь видит `?????` вместо текста | Восстановить UTF-8 строки; добавить статическую проверку |
| FIX-07 | Импорт по URL строит синтетическую карту слоёв | `service.py:715-728` | Слои не соответствуют реальному GGUF | Использовать `parse_gguf_layers()`; синтетику оставить только как fallback с предупреждением |
| FIX-08 | Нет регрессионных тестов на импорт по URL и llama-server | `tests/` | Дефекты воспроизводятся снова | Добавить тесты с локальным HTTP-сервером и фейковым бинарником |

### 2.3. Функциональные пробелы

| Область | Сейчас | Нужно для прототипа |
|---|---|---|
| Импорт модели | URL-импорт сломан; файл/`.torrent`/magnet — частично | Единый мастер импорта: файл, `.torrent`, magnet, URL, Hugging Face; проверка и предпросмотр |
| Раскладка и торрент | Расклад манифеста и торрента расходится | Один источник истины для путей, кусков и `save_path` |
| Докачка | Частичная загрузка есть, но хрупкая | Возобновление после перезапуска, проверка каждого куска, понятный статус |
| Реальный GGUF | Парсер есть, но URL-импорт его не использует | Карта слоёв из тензоров, проверка квантования, предупреждения |
| Локальный инференс | `llama-server` сломан; `openai` и `demo` работают | Стабильный запуск/остановка, health-check, логи, таймауты, перезапуск |
| Распределённый инференс | Детерминированная имитация; нет токенизатора, эмбеддингов, LM-head и сэмплера | Реальный forward: токенизатор → эмбеддинги → слои → LM-head → сэмплер → детокенизация |
| Токенизатор | Отсутствует | Чтение токенизатора из GGUF (BPE/SentencePiece) или опциональная зависимость |
| Сэмплер | Отсутствует | temperature, top-p, top-k, repetition penalty, seed, stop-строки |
| Доверие | Много правил R12–R33, но нет глобального консенсуса | Честно документировать границы; прототип не должен обещать Byzantine-консенсус |
| API | Базовый OpenAI-совместимый набор | Валидация параметров, коды ошибок, отмена, OpenAPI-схема |
| Пакетирование | Запуск из исходников | Портативная сборка и установщик Windows |

### 2.4. Пробелы интерфейса и UX

| Область | Сейчас | Нужно |
|---|---|---|
| Локализация UI | Строки зашиты по-русски | Переключатель RU/EN без перезапуска |
| Мастер импорта | Один диалог с минимумом состояний | Пошаговый мастер, прогресс, пауза, отмена, ошибки, лицензия |
| Таблица релизов | 13 колонок, но нет фильтров/настроек | Поиск, фильтры, сортировка, выбор колонок, контекстные действия |
| Детали релиза | Часть вкладок только для чтения | Реальные данные, пустые состояния, «открыть папку», «перепроверить» |
| Чат | Работает, но ошибки не всегда понятны | Готовность модели, баннеры ошибок, повтор, редактирование, drag&drop |
| Настройки | Много плоских переключателей | Группы, поиск, валидация, сброс, импорт/экспорт |
| Оркестратор | Таблица есть | Фильтры, объяснение маршрута, действия с клонами |
| Доступность | Не проверялась | Клавиатура, фокус, контраст, скринридеры, масштаб |
| Темы | Одна тема | Светлая/тёмная, системная |
| Уведомления | Лог | Тосты, центр ошибок, «не беспокоить» |

---

## 3. Дорожная карта

| Веха | Цель | Выходной критерий | Приоритет |
|---|---|---|---|
| **M0. Стабилизация** | Убрать P0-дефекты и закрыть их тестами | URL-импорт и `llama-server` работают; mojibake нет; тесты зелёные | P0 |
| **M1. Жизненный цикл модели** | Реальный импорт, проверка, раскладка, докачка, сидинг | Модель проходит путь файл/URL → проверка → торрент → второй узел | P0/P1 |
| **M2. Локальный инференс** | Надёжный `llama-server`/`openai` и только реальный forward | Реальные токены, стриминг, Stop, ошибки, метрики | P1 |
| **M3. Распределённый инференс** | Реальный forward по слоям | Токенизатор + эмбеддинги + LM-head + сэмплер + RPC | P1 |
| **M4. Интерфейс и UX** | Полный, понятный, локализованный UI | Definition of Done §1.2 | P1 |
| **M5. Доверие и кредиты** | Честные границы и устойчивость | Нет ложных обещаний; критические сценарии покрыты | P2 |
| **M6. Релиз и CI** | Воспроизводимая сборка и проверки | CI, портативная сборка, установщик, релизные заметки | P2 |

---

## 4. Задачи по вехам

> Формат: `ID · P · задача → критерий приёмки (файлы)`.
> Статус по умолчанию ⬜, если не указано иное.

### M0. Стабилизация (P0)

| ID | P | Статус | Задача и критерий приёмки | Файлы |
|---|---|---|---|---|
| FIX-01 | P0 | ✅ | Импортировать `FileInfo`; URL-импорт не падает с `NameError` | `torr_ai/app/service.py` |
| FIX-02 | P0 | ✅ | Заменить импорт bencode на `torr_ai.swarm.bep19`; `.torrent` собирается | `torr_ai/app/service.py`, `torr_ai/swarm/bep19.py` |
| FIX-03 | P0 | ✅ | Подписывать манифест после `infohash`; `verify_manifest()` проходит | `torr_ai/app/service.py`, `torr_ai/trust/signing.py` |
| FIX-04 | P0 | ✅ | Единый расклад торрента и манифеста; libtorrent не сбрасывает прогресс; интеграционный тест | `service.py`, `pack/bundle.py`, `swarm/backend.py`, `tests/` |
| FIX-05 | P0 | ✅ | Импортировать `Path`; `llama-server` проходит `ensure()` с фейковым бинарником | `torr_ai/inference/adapters.py`, `tests/` |
| FIX-06 | P0 | ✅ | Убрать все `?????`; строки читаемы в UI и логах | `service.py`, `swarm/backend.py` |
| FIX-07 | P0 | ✅ | URL-импорт использует `parse_gguf_layers()` для `.gguf`; fallback логируется | `service.py`, `storage/cache.py` |
| FIX-08 | P0 | ✅ | Тесты: URL-импорт (локальный HTTP), llama-server, отсутствие mojibake | `tests/test_all.py` или новый модуль |
| FIX-09 | P0 | ✅ | `python -m compileall torr_ai` и статическая проверка не находят неопределённых имён | CI/`tools/` |

### M1. Жизненный цикл модели (P0/P1)

| ID | P | Задача и критерий приёмки | Файлы |
|---|---|---|---|
| MODEL-01 | P0 | ✅ Мастер импорта `ImportWizardDialog` (источник → параметры → проверка, кнопка «Далее» блокируется до валидного источника): URL открывается в существующем диалоге с прогрессом (пресет полей), локальный `.gguf` — фоновый воркер с прогрессом, `.torrent`/magnet — синхронно; единая валидация и диспетчер `ApplicationService.import_model` + `validate_import_source` (+ `parse_magnet_infohash` hex/base32); старые диалоги сохранены | `ui/dialogs.py`, `ui/torrents_view.py`, `app/service.py`, `swarm/bep19.py`, `tests/` |
| MODEL-02 | P1 | ✅ Импорт из Hugging Face: `normalise_huggingface_url` (`blob`/`raw` → `resolve`, `hf.co` → `huggingface.co`) применяется в валидации источника, URL-импорте и загрузке агента; страница репозитория без файла отклоняется понятной ошибкой; имя файла — из прямой ссылки | `pack/fetch.py`, `service.py`, `tests/` |
| MODEL-03 | P1 | ✅ Карта слоёв из GGUF-тензоров (общий индекс `_read_gguf_tensor_index` с dtype); смещения в `[data_offset, total)` и положительные размеры слоёв проверяются с понятной ошибкой (fallback в синтетику — с логом); `gguf_tensor_summary` считает типы тензоров и при неизвестных кодах dtype импорт логирует предупреждение | `storage/cache.py`, `inference/gguf.py`, `tests/` |
| MODEL-04 | P0 | ✅ Расклад: каталог релиза (`.../models--<id>/snapshots`) + `model/<name>` — один источник истины (`torr_ai/core/paths.py`: `model_relative_path`, `torrent_root_name`, `torrent_save_path`; общий `build_torrent_bytes` в `swarm/bep19.py`) для манифеста, торрента и `save_path`; magnet-манифесты тоже под `model/`; интеграционный тест URL-импорта | `core/models.py`, `core/paths.py`, `pack/bundle.py`, `swarm/backend.py`, `swarm/bep19.py`, `tests/` |
| MODEL-05 | P1 | ✅ Докачка: после перезапуска фоновая проверка синхронизирует hash-проверенные куски (`verify_piece_map`, статус PARTIAL с «кусков N/M», прогресс по факту с диска) и снова ставит релиз в `_wait_for_peers` для автопродолжения; `heal_incomplete` работает в статусе HEALING и завершается PARTIAL/READY; в деталях — счётчик готовых кусков | `service.py`, `swarm/`, `trust/signing.py`, `ui/details_panel.py`, `tests/` |
| MODEL-06 | P1 | ✅ Проверка/перепроверка: структурированный `ApplicationService.recheck_report` (подпись/вердикт, SHA-256 файлов, `verify_piece_map` по кускам, `layer_integrity_map` по слоям) и многострочный отчёт в диалоге «Проверка» вместо обрезанного списка ошибок | `trust/signing.py`, `app/service.py`, `ui/torrents_view.py`, `tests/` |
| MODEL-07 | P1 | ✅ Сидинг: публикация только с явным согласием (`publish_release(consent=...)`, без него PermissionError R3; UI — диалог согласия, автопубликация — флажок пользователя); лицензия NC/gated блокируется в `can_seed` (R12); hardlink-вид ставит read-only на fallback-копии (hardlink делит inode с кэшем); лимит upload применяется к живой libtorrent-сессии без перезапуска (`set_upload_limit` + хук в настройках) | `service.py`, `core/rules.py`, `storage/cache.py`, `swarm/backend.py`, `ui/`, `tests/` |
| MODEL-08 | P1 | ✅ Каталог: дедупликация по infohash в `save`/`load`/`upsert` (последняя версия выигрывает); `export_manifest`/`import_manifest_file` и сервисные `export_manifest`/`import_manifest` с отказом при дубле по infohash и опциональным строгим гейтом подписи (`require_valid_signature`) | `app/catalog.py`, `app/service.py`, `tests/` |
| MODEL-09 | P2 | ✅ Рекомендации по модели: `import_recommendations(total_size)` (кусок 1/4/16/32 МБ и слои 8/16/32/64 по размеру); мастер импорта подставляет их для локальных .gguf/.torrent, пока пользователь не изменил параметры вручную | `storage/cache.py`, `ui/dialogs.py`, `tests/` |
| MODEL-10 | P2 | ✅ Удаление релиза: `remove_torrent(delete_files=...)` — по умолчанию только список/БД, с флагом также кэш, seed-вид, .torrent, ядро и сессии чатов релиза; диалог удаления с чекбоксом полного удаления и тостом результата | `service.py`, `app/state.py`, `storage/cache.py`, `inference/node.py`, `ui/torrents_view.py`, `tests/` |
| PUB-01 | P1 | ✅ Публичный каталог опубликованных релизов в DHT: `publish_release()` ставит подписанный манифест в слоты BEP44 (8 слотов × 4 записи, TTL 3600 с) и сжатые gzip-чанки манифеста (560 байт, до 64) под HMAC `mesh_secret`; `search_public_catalog()` опрашивает все слоты и проверяет HMAC/свежесть, `import_catalog_release()` собирает чанки с проверкой SHA-256, проверяет Ed25519-подпись манифеста, закрепляет ключ издателя (R3) и отклоняет дубли по release_id/infohash; UI «🌐 Каталог сети» в тулбаре торрентов (фон-поиск, таблица, подтверждение ключа издателя, импорт + DHT-докачка); стартовое предупреждение при локальном адресе без `layer_node_host`. Критерии: `PublicCatalogTests` (chunking/tamper/wrong-secret, publish→search→import→pin→duplicate), двухсервисный E2E через каталог, smoke диалога. Оговорка: для связи через интернет обе машины должны иметь одинаковый `mesh_secret`, включённый публичный DHT, внешний адрес и проброшенные TCP/UDP порты для скачивания слоёв | `swarm/dht.py`, `app/service.py`, `ui/dialogs.py`, `ui/torrents_view.py`, `ui/i18n.py`, `tests/` |
| PUB-02 | P1 | ✅ Проверка PUB-01 на реальном транспорте libtorrent DHT: `LibtorrentDhtSession.put` исправлен — `dht_put_alert` с `num_success=0` теперь возвращает False (раньше строка «DHT put complete» принималась за успех); `_publish_catalog_entry` не пишет слот каталога, если не опубликован хотя бы один чанк манифеста; `RealDhtCatalogTests` на трёх loopback-сессиях libtorrent проверяет publish→search→fetch многочанкового подписанного манифеста, а `PublicCatalogTests` — отказ put без пиров и при сбое чанка. Оговорка: реальные две машины через интернет всё ещё требуют ручной проверки NAT/проброса портов | `swarm/dht.py`, `tests/`, `docs/` |
| PUB-04 | P2 | ✅ Автоопределение публичного IP для публичного DHT: если `layer_node_host` не задан, при старте TorrAi пробует определить внешний IP через HTTPS (ipify/checkip/ifconfig.me, таймаут, валидация `is_global`) и использует его в объявлениях слоёв/DHT; при успехе пишет понятное предупреждение про проброс TCP/UDP портов, при неудаче — предупреждение с подсказкой указать адрес вручную. В настройках добавлена кнопка «Определить» рядом с полем внешнего адреса. Критерий: на машине с интернетом и пустым внешним адресом DHT рекламирует публичный IP без ручного ввода; ручной адрес/hostname имеет приоритет; при отсутствии интернета старт не блокируется и остаётся fallback на LAN IP | `core/net.py`, `app/service.py`, `ui/settings_view.py`, `ui/i18n.py`, `tests/` |
| PUB-05 | P2 | ✅ Best-effort автопроброс портов для публичного DHT/узла слоёв: при старте (если `layer_node_dht` включён) TorrAi пытается открыть TCP `layer_node_port` и UDP `layer_node_dht_port` через UPnP IGD (stdlib, без новых зависимостей), пишет в лог успех/причину неудачи; не блокирует старт. Сборка portable/exe дополнительно собирает нативные файлы `libtorrent` (`collect_all`) для публичного DHT. Критерий: на роутере с включённым UPnP порты маппятся автоматически; при отсутствии UPnP/CGNAT приложение не падает и оставляет понятную подсказку про ручной проброс | `core/net.py`, `app/service.py`, `tools/build_portable.spec`, `tests/` |

### M2. Локальный инференс (P1)

| ID | P | Задача и критерий приёмки | Файлы |
|---|---|---|---|
| INFER-01 | P1 | ✅ `llama-server`: запуск с аргументами из настроек (`-m/--host/--port`, GPU-оверрайд), поллинг `GET /health` до `llama_health_timeout_s` (503 = загрузка), порт — поле `Settings.llama_port`, stdout/stderr в `logs/llama-server.log` с хвостом последней строки в ошибке раннего выхода, остановка terminate/kill и перезапуск нездорового активного процесса; по таймауту процесс останавливается | `inference/adapters.py`, `core/models.py`, `tests/` |
| INFER-02 | P1 | ✅ `llama-server`: crash/timeout даёт понятную ошибку (ранний выход — с хвостом лога, таймаут — с портом и путём лога, отказ соединения в стриме — с подсказкой про `logs/llama-server.log`); флаг `llama_auto_restart` включает один повторный запуск, счётчик `restarts`, публичный `restart()`; нездоровый активный процесс перезапускается в `ensure()` | `inference/adapters.py`, `core/models.py`, `tests/` |
| INFER-03 | P1 | ✅ `openai`: self-loop guard и таймауты (были), retry до получения ответа (refused/reset/timeout/502/503/504, без дублей стрима), `list_models()` по `GET /models`, модальности image/audio/transcribe (были) | `inference/adapters.py`, `tests/` |
| INFER-04 | P1 | ✅ Было: `demo`-ответы честно помечались (`GenerationStats.demo`, UI/API). Закрыто задачей DEMO-01: демо-режим удалён полностью, `GenerationStats.demo` и поле `demo` в API больше не существуют; старые записи статистики с ключом `demo` фильтруются при загрузке | `inference/adapters.py`, `ui/chat_view.py`, `inference/api.py`, `app/state.py`, `tests/` |
| INFER-05 | P1 | ✅ Стриминг: Stop/отмена во всех адаптерах завершается финальным чанком с метриками (distributed отмена в prefill больше не возвращает голый `return` без финального чанка; OpenAI — финальный чанк после break); TTFT и tok/s в финальной статистике | `gateway.py`, `api.py`, `chat_view.py`, `inference/adapters.py`, `tests/` |
| INFER-06 | P1 | ✅ Ошибки: `GenerationChunk.error/error_code` (`runtime_timeout`, `runtime_unavailable`, `runtime_http_<код>`, `layer_rpc_error`, `model_not_ready`, `route_lost`, `inference_error`…), подсказки в тексте, кнопка «↻ Повторить» в чате после ошибки, `error{code,message}` в SSE API | `inference/`, `ui/chat_view.py`, `tests/` |
| INFER-07 | P1 | ✅ GGUF-ядро: `SUPPORTED_DTYPES`/`is_supported_dtype` (F32/F16/BF16/Q4_0/Q4_1/Q5_0/Q5_1/Q8_0/Q4_K/Q5_K/Q6_K), чтение тензоров через per-call mmap с fallback на seek/read, `supports()` требует поддерживаемых dtype всех тензоров слоя, `ensure_layer_kernel` логирует предупреждение при fallback в stub вместо молчаливого исключения | `inference/gguf.py`, `node.py`, `tests/` |
| INFER-08 | P2 | ✅ GPU-offload слоёв по VRAM: `llama_server_args` пробрасывает `-ngl/--main-gpu/--tensor-split` из настроек GPU/VRAM/tensor_split; применяется в RuntimeManager при запуске llama-server | `core/autoconfig.py`, `inference/adapters.py`, `tests/` |
| INFER-09 | P2 | ✅ Мультимодальность OpenAI-режима: image_url/input_audio content parts, генерация image/audio и транскрипция в адаптере, лимит размера вложений `max_attachment_mb` в `load_attachment` | `core/multimodal.py`, `inference/adapters.py`, `tests/` |
| DEMO-01 | P1 | ✅ Полное удаление демо-режима: нет `DemoAdapter`, режима `demo`, демо-релиза/кнопки/bootstrap, `Catalog.sample_manifest`, `ApplicationService.add_demo`, `GenerationStats.demo`, `Settings.demo_tokens_per_sec`, демо-медиа и демо-фолбэков; `inference_mode` по умолчанию `distributed`, старые `"demo"` в `settings.json` мигрируют в `"distributed"`; `ChatGateway.set_mode` отвергает неизвестный режим; `StateStore.load_messages` игнорирует легаси-ключ `demo` в статистике; distributed без реального GGUF/слоёв возвращает явный `real_forward_unavailable`/`tokenizer_error`, а не имитацию. Критерии: `grep -ri demo torr_ai/` пуст (кроме миграции/комментариев), 316 unit/integration тестов, UI smoke и все simulate-* зелёные, RU/EN документация обновлена | `inference/`, `app/`, `ui/`, `tools/`, `tests/`, `docs/` |

### M3. Распределённый инференс (P1)

Целевой путь: pipeline-parallel по диапазонам слоёв. Координатор держит токенизатор,
эмбеддинги, LM-head и сэмплер; узлы применяют свои диапазоны слоёв и возвращают активации
и обновлённый KV. Если слои или веса недоступны, возвращается явная ошибка, а не имитация.

| ID | P | Задача и критерий приёмки | Файлы |
|---|---|---|---|
| DIST-01 | P1 | ✅ Загрузка токенизатора из GGUF (`GgufTokenizer.from_gguf`: vocab, merges, scores, special/bos/eos/unk), byte-level BPE encode/decode с llama-претокенизацией, SentencePiece fallback без merges, `tokenizer_for_model` | `inference/tokenizer.py` (новый), `inference/gguf.py`, `tests/` |
| DIST-02 | P1 | ✅ Эмбеддинги и LM-head: `GgufFile.embedding_info` (2D/dtype/hidden/vocab сверки, tied embeddings, ожидаемый размер словаря), `GGUFLayerKernel.embedding_vector/logits`, `ensure_layer_kernel` отклоняет несогласованные embedding/output с предупреждением | `inference/gguf.py`, `node.py`, `tests/` |
| DIST-03 | P1 | ✅ Сэмплер `inference/sampler.py`: `SamplingParams.from_chat_params` (ChatParams дополнен top_k/repetition_penalty/stop), temperature→top-k→top-p, repetition penalty, seed-детерминизм, `truncate_at_stop`/`partial_stop_suffix_len` для стриминга | `inference/sampler.py` (новый), `core/models.py`, `tests/` |
| DIST-04 | P1 | ✅ Реальный forward: при наличии токенизатора+ядра GGUF координатор делает encode → embedding lookup → слои по плану (локально через ядро / удалённо RPC) → LM-head → сэмплер → стриминг декодированных токенов со stop-обработкой; embed/output слои не применяются дважды; без реального GGUF/слоёв возвращается явная ошибка `real_forward_unavailable`, а не заглушка | `inference/adapters.py`, `inference/node.py`, `inference/gateway.py`, `tests/` |
| DIST-05 | P1 | ✅ KV-кэш на владельце: серверное LRU-хранилище сессий (`session` в RPC, без передачи KV в теле), скользящее окно при load/store, проверка `kv_sha256` на клиенте; без session — прежний stateless режим | `inference/node.py`, `inference/adapters.py`, `tests/` |
| DIST-06 | P1 | ✅ RPC hardening: TLS+HMAC (было), таймауты (было), retry транзиентных сбоев с переподписью запроса на каждой попытке, HTTP-ошибки с телом ответа, параметр cancel (проверка перед попыткой), лимиты переходов R10/R16 в планировщике/gateway (были) | `inference/node.py`, `inference/adapters.py`, `tests/` |
| DIST-07 | P1 | ✅ Тест корректности: фиксированный seed (детерминизм двух прогонов), независимый референс блока на позиции 0 и сверка с настоящим бинарём llama.cpp b12977 (`tools/compare_llama.py`): токены жадной генерации совпали по id на 6 шагов, вероятности первого шага — с diff ≤4e-4. По ходу исправлены ggml-layout тензоров, SwiGLU, interleaved RoPE и финальный norm; в CI бинаря нет, сверка остаётся ручным шагом | `tests/`, `inference/gguf.py`, `tools/compare_llama.py` |
| DIST-08 | P1 | ✅ UI честно показывает режим до отправки: `ChatGateway.real_forward_probe` (кэш по пути/mtime) → подпись в чате («реальный forward» / «real forward недоступен: причина») и строка в табе «Инференс» деталей релиза | `inference/gateway.py`, `ui/chat_view.py`, `ui/details_panel.py`, `tests/` |
| DIST-09 | P2 | ✅ Явный отказ для неподдерживаемых квантов: общий хвост импорта проверяет типы тензоров GGUF и отклоняет Q2_K/Q3_K/IQ и т.п. с понятным сообщением (поддерживаются F32/F16/BF16/Q4_0/Q4_1/Q5_0/Q5_1/Q8_0/Q4_K/Q5_K/Q6_K); неизвестные коды dtype остаются предупреждением | `app/service.py`, `storage/cache.py`, `tests/` |
| DIST-10 | P2 | ✅ Бенчмарк распределённого тракта: `tools/benchmark.py` меряет forward (токены/с) и RPC RTT; отдельный двухпроцессный прогон `tests/simulate_two_nodes.py` — генерация через RPC к основному узлу, убийство процесса, ошибка в стриме, телеметрия clone-down → reroute на запасной клон → тот же текст; юнит-тест `DistributedRerouteTests`. Оговорка: два процесса на одной машине, физические две машины не проверялись | `tools/benchmark.py`, `tests/`, `ui/statistics_view.py` |
| DIST-11 | P2 | ✅ RPC-активации реальных размерностей: `MAX_ACTIVATION_DIM` 256 → 16384 (как `GGUFLayerKernel.MAX_DIM`), `MAX_FORWARD_BODY` 2 → 16 МБ. До фикса распределённая генерация SmolLM2 падала с «активация должна содержать 1..256 чисел»; после — тот же текст « Paris.», что локально, за 4.0 с; тесты валидации и широкого RPC-forward зелёные. Stateless-KV при огромном hidden всё равно ограничен телом запроса — для него нужен сессионный KV (DIST-05) | `inference/node.py`, `tests/` |
| DIST-12 | P2 | ✅ Мульти-слойный RPC-диапазон на реальной модели: SmolLM2-135M, удалены 15 подряд идущих блоков (blk.10–blk.24, сессионный KV на владельце слоя по 135 RPC-вызовам) — текст «Paris. Paris is» совпал с локальной генерацией за 8.2 с; ручная проверка на скачанной модели (в CI веса нет, механика покрыта `DistributedRerouteTests`/DIST-05) | `inference/node.py`, `inference/adapters.py`, `tests/` |
| DIST-13 | P2 | ✅ Полная выгрузка блоков на узел: SmolLM2-135M со всеми 30 блоками по RPC (`benchmark.py --distributed --remote-start 0 --remote-count 30`, сессионный KV, 270 вызовов) — текст совпал с локальным за 12.9 с, ошибок 0; координатор оставляет себе только embedding/LM-head | `tools/benchmark.py`, `inference/node.py`, `tests/` |
| DIST-14 | P2 | ✅ Не слать KV в теле RPC при сессионном режиме: клиент шлёт `kv=[]`, сервер и так игнорирует тело и берёт KV из своего хранилища (DIST-05); обратно совместимо (старые узлы тоже игнорируют тело в session-режиме). Замер на SmolLM2 (15 блоков, 32 токена): 44.9 → 36.9 с (~18%), текст тот же; тест захвата payload зелёный | `inference/node.py`, `tests/` |

### M4. Интерфейс и UX (P1)

| ID | P | Задача и критерий приёмки | Файлы |
|---|---|---|---|
| UI-01 | P1 | ✅ Локализация RU/EN без перезапуска: словарь `ui/i18n.py` (паритет ключей в тестах), `Settings.ui_language`, переключатель в настройках; мигрированы главное окно, все вьюхи, все диалоги, таблицы, статус-бар, единицы размера/времени и статусы модели; оставшиеся русские строки — только docstring'и/комментарии и служебные логи сервиса | `ui/i18n.py` (новый), `ui/`, `tests/` |
| UI-02 | P1 | ✅ Мастер импорта: шаги с живой валидацией (MODEL-01), прогресс и скорость в диалоге загрузки, добавлены ETA, кнопка «Пауза» (`pause_cb` в сервисе, воркер с флагом паузы), отмена и повторный старт после ошибки | `ui/dialogs.py`, `app/service.py`, `tests/` |
| UI-03 | P1 | ✅ Таблица релизов: поиск по имени/ID/лицензии/infohash, фильтр по статусу, сортировка по любой колонке (числовые ключи), выбор видимых колонок, контекстное меню (чат/пауза/старт/проверить/сидинг/публикация/открыть папку/копировать magnet и ID/удалить) | `ui/torrents_view.py`, `tests/` |
| UI-04 | P1 | ✅ Детали: реальные данные (были), кнопки «Открыть папку», «Перепроверить», «Докачать» в табе «Общее», честное пустое состояние без выбранного релиза; заодно добавлен отсутствовавший `DetailsPanel.set_entry` (вызывался из импорта и падал бы) | `ui/details_panel.py`, `tests/` |
| UI-05 | P1 | ✅ Чат: готовность и баннеры причин (были), повтор после ошибки (INFER-06), drag&drop вложений с определением типа по расширению и лимитом размера, кнопка «Изменить» у пользовательских сообщений (предзаполняет ввод) | `ui/chat_view.py`, `tests/smoke_ui.py` |
| UI-06 | P1 | ✅ Настройки: группы (были), поиск по подписанным строкам (прячет неподходящие строки форм), валидация при сохранении (llama-server путь, папки HDD/SSD не файлы, web-seed URL только http(s)), сброс авто-настроек (был), экспорт/импорт JSON без секретов (`mesh_secret` исключён, импорт не перезаписывает секреты, вкладка пересоздаётся) | `ui/settings_view.py`, `tests/` |
| UI-07 | P1 | ✅ Оркестратор: текстовый фильтр по таблицам клонов/пиров и спискам маршрутов/сидов/событий, объяснение выбранного маршрута под списком (причина + хопы), кнопка «Реплицировать выбранный слой» через публичный `ApplicationService.replicate_layer` | `ui/orchestrator_view.py`, `app/service.py`, `tests/` |
| UI-08 | P1 | ✅ Онбординг: ресурсы/нагрузка, сеть (гибрид без ручного выбора), что будет загружено, обязательное согласие, выбор квоты места до старта; папка хранения — через настройки диска (`storage_tier`, применяется с перезапуском) | `ui/app.py`, `ui/dialogs.py`, `tests/smoke_ui.py` |
| UI-09 | P1 | ✅ Доступность: масштаб интерфейса `Settings.ui_font_scale` (применение без перезапуска), видимый фокус в stylesheet, accessibleName/Description у таблицы торрентов, поиска, ввода чата и таблиц деталей/оркестратора/статистики (следуют языку), клавиатура: Ctrl+1–6 вкладки, Ctrl+F поиск, Delete удаление, Esc стоп; контраст палитр dark/light ≥ WCAG AA (тест) | `ui/theme.py`, `ui/main_window.py`, `ui/torrents_view.py`, `ui/chat_view.py`, `core/models.py`, `tests/` |
| UI-10 | P1 | ✅ Светлая/тёмная/системная тема: параметризованный stylesheet (палитры dark/light), `resolve_theme/apply_theme`, `Settings.ui_theme`, переключатель в настройках применяется без перезапуска ко всему приложению | `ui/theme.py`, `ui/main_window.py`, `ui/settings_view.py`, `tests/` |
| UI-11 | P1 | ✅ Тосты (`ui/toasts.py`: ToastHost-оверлей с автозакрытием) и центр ошибок (ErrorLog на 100 записей, диалог со списком/копированием/очисткой, бейдж «⚠ Ошибки (N)» в статус-баре); подключены импорт/фоновый импорт, бандл, сидинг, публикация, перепроверка, ошибки из лога | `ui/toasts.py` (новый), `ui/main_window.py`, `ui/torrents_view.py`, `tests/` |
| UI-12 | P2 | ✅ Статистика: экспорт CSV по релизам (UTF-8 BOM для Excel); графики скоростей — в табе «Скорость» деталей, отдельной визуализации трендов нет | `ui/statistics_view.py`, `tests/` |
| UI-13 | P2 | ✅ Лог: фильтр по уровню (все/ошибки/предупреждения) и поиску по тексту, копирование в буфер, сохранение в файл; строки буферизуются для перефильтрации | `ui/main_window.py`, `tests/` |
| UI-14 | P2 | ✅ Узкое окно и высокий DPI: минимальный размер главного окна снижен до 520×340 (MinSize/FitToScreen/панель деталей), проверка запуска на 520×340 без обрезки в smoke-сценарии | `ui/main_window.py`, `ui/theme.py`, `ui/torrents_view.py`, `tests/` |
| CHAT-01 | P1 | ✅ Удаление последнего чата больше не создаёт новый: `ChatView` стартует с черновиком `ChatSession(id="")` и не сохраняет сессию при открытии/удалении; сессия создаётся только по первому сообщению (`_ensure_session`) или явной кнопке «Новый чат»; после удаления последнего чата список остаётся пустым, а ввод показывает черновик. Смена модели обновляет черновик без записи в БД. Критерии: регрессия в `tests/smoke_ui.py` (удалить последний чат → `sessions() == []`), unit-тест черновика, smoke зелёный | `ui/chat_view.py`, `tests/smoke_ui.py`, `tests/test_all.py` |

### M5. Доверие и кредиты (P2)

| ID | P | Задача и критерий приёмки | Файлы |
|---|---|---|---|
| TRUST-01 | P2 | ✅ Документировать границы R12–R33: раздел «Границы доверия» в RULES RU/EN (gossip с ограниченным весом, не Byzantine-консенсус и не глобальный PKI; CAS и уникальность личности — открыты) | `docs/RULES.*.md` |
| TRUST-02 | P2 | ✅ Экспорт/импорт кредитов и репутации: подписанный Ed25519-снапшот (`trust/export_import.py`, R26 node_id), импорт только улучшает балансы узлов (монотонные максимумы), подделка отклоняется; сервисные `export_trust`/`import_trust` | `trust/export_import.py` (новый), `app/service.py`, `tests/` |
| TRUST-03 | P2 | ✅ Лицензии и takedown: `license_decisions` (лицензия NC/gated + takedown-список `Settings.blocked_releases` по release_id/infohash), блокировка в `can_seed`, журнал решений в деталях релиза, сервис `block_release`, поле списка в настройках | `core/rules.py`, `app/service.py`, `ui/details_panel.py`, `ui/settings_view.py`, `tests/` |
| TRUST-04 | P3 | ✅ Исследование CAS/консенсуса каталога: варианты (append-only журнал, CRDT, CAS в новом BEP44, внешний HTTP-каталог), рекомендация append-only журнала; реализация — отдельная задача при продолжении прототипа | `docs/ARCHITECTURE.*.md` |

### M6. Релиз, CI и документация (P2)

| ID | P | Задача и критерий приёмки | Файлы |
|---|---|---|---|
| OPS-01 | P1 | ✅ GitHub Actions (`.github/workflows/ci.yml`, заменил docs-only): jobs docs + test на Windows и Ubuntu — install, compileall, mojibake, F821, unit, UI smoke, simulation | `.github/workflows/` |
| OPS-02 | P1 | ✅ Обязательные `compileall` и `python tools/check_mojibake.py` (+ flake8 F821 на неопределённые имена) в CI и локально | CI/`tools/check_mojibake.py` |
| OPS-03 | P2 | ✅ Портативная сборка: `tools/build_portable.spec` + `tools/build_portable.ps1` (PyInstaller onedir, windowed, иконка `tools/torrai.ico`), проверена реальным запуском `dist/TorrAi/TorrAi.exe`; установщик Inno — отдельная задача при необходимости | `tools/`, `docs/` |
| OPS-04 | P2 | ✅ Версионирование и релизные заметки: единый источник версии в `torr_ai/__init__.py` + `MyAppVersion` в installer синхронизируются `tools/release.py` (patch/minor/major/cut, `--dry-run`); история нарезана как `[0.1.0] - 2026-12-10` в `CHANGELOG.md` (существующий тег `v0.1.0` на начальном коммите не двигался); тесты `ReleaseScriptTests` | `CHANGELOG.md`, `docs/`, `tools/release.py` |
| OPS-05 | P2 | ✅ Бенчмарки: `tools/benchmark.py` — синтетика (импорт, forward, RPC RTT) и real-режим `--model PATH.gguf` (жадная генерация на настоящей модели); проверено на SmolLM2-135M-Instruct Q4_K_M: токены совпали с llama.cpp b12977, ~0.35 tok/s генерации на машине разработчика (Python-ядро кэширует деквантованные тензоры — PERF-01); цифры зависят от машины. Статус повышен с 🧪 до ✅: проверка на реальных данных выполнена (SmolLM2 сверен с llama.cpp b12977, двухпроцессный E2E зелён в CI на Windows и Linux) — машинная зависимость цифр это свойство бенчмарков, а не непроверенность | `tools/benchmark.py`, `docs/` |
| OPS-06 | P2 | ✅ OpenAPI-схема локального API: `openapi_schema()` (OpenAPI 3.0.3, все маршруты /v1/*) + эндпоинт `GET /openapi.json` | `inference/api.py`, `tests/` |
| OPS-07 | P2 | ✅ Установщик Windows: `tools/installer.iss` + `tools/build_installer.ps1` (Inno Setup 6, EN/RU, ярлыки), проверен реальной компиляцией в `dist/TorrAi-Setup.exe` (~46 МБ) | `tools/` |
| DHT-01 | P2 | ✅ Append-only журнал каталога DHT (реализация рекомендации TRUST-04): записи `journal:<node>:<seq>` по монотонной ver, чтение union со свежайшей seq, без гонок записи общего индекса | `swarm/dht.py`, `tests/` |
| OPS-08 | P2 | ✅ Двухпроцессный E2E в CI: шаг `Two-node E2E simulation` в Windows-job `.github/workflows/ci.yml` запускает `tests/simulate_two_nodes.py` (как существующие smoke/simulation) и падает при его exit≠0; локально сценарий exit 0, F821 чист, YAML валиден; облачный прогон `9f99d91` — success | `.github/workflows/ci.yml`, `tests/` |
| OPS-09 | P2 | ✅ Шаг `Two-node E2E simulation` также на Linux-job (снять `if: Windows`): сценарий платформонезависим (subprocess, эфемерные порты, `PYTHONPATH` выставляет сам); критерий выполнен — прогон `ceba2b9`: шаг `completed/success` и на `ubuntu-latest`, и на `windows-latest` (jobs API) | `.github/workflows/ci.yml`, `tests/` |
| OPS-10 | P2 | ✅ UI smoke также на Linux-job: снят `if: Windows` с шага `UI smoke test` (скрипт offscreen-only, CI уже ставит Qt-библиотеки и `QT_QPA_PLATFORM=offscreen`); критерий выполнен — прогон `dc8c539`: шаг `completed/success` на `ubuntu-latest` и `windows-latest` (jobs API) | `.github/workflows/ci.yml`, `tests/smoke_ui.py` |
| OPS-11 | P2 | ✅ Process simulation также на Linux-job: снят `if: Windows` с шага `Process simulation` (скрипт без платформенных API: потоки, localhost HTTP, simulated backend); критерий выполнен — прогон `d1881f1`: шаг `completed/success` на `ubuntu-latest` и `windows-latest` (jobs API) | `.github/workflows/ci.yml`, `tests/simulate_process.py` |
| OPS-12 | P2 | ✅ Linux portable-сборка в CI: отдельный job `portable-linux` собирает PyInstaller onedir на `ubuntu-latest`, smoke-запускает бинарь (offscreen, жив через 25 с) и публикует `TorrAi-linux-x64.tar.gz` артефактом; spec: icon только Windows, UPX только при наличии бинаря. Критерий выполнен — прогон `eef6aa3`: job `portable-linux` success на `ubuntu-latest` (jobs API); Windows-сборка локально не сломалась | `.github/workflows/ci.yml`, `tools/build_portable.spec` |
| OPS-13 | P2 | ✅ macOS portable-сборка в CI: job `portable-macos` на `macos-latest` собирает PyInstaller onedir, smoke-запускает бинарь (offscreen, жив через 20 с) и публикует `TorrAi-macos-arm64.tar.gz` артефактом (bundle `.app` или папка onedir — что найдётся в `dist/`). Критерий выполнен — прогон `d7bd87c`: job `portable-macos` success (jobs API) | `.github/workflows/ci.yml`, `tools/build_portable.spec` |
| OPS-14 | P2 | ✅ Windows portable-сборка в CI: job `portable-windows` на `windows-latest` собирает PyInstaller onedir по тому же spec, smoke-запускает `TorrAi.exe` (offscreen, жив через 25 с — ловит замороженные стартовые краши класса ERR-12) и публикует `TorrAi-windows-x64.zip` артефактом. Критерий выполнен — прогон `ac87840`: job `portable-windows` success (jobs API) | `.github/workflows/ci.yml`, `tools/build_portable.spec` |
| OPS-15 | P0 | ✅ Зелёный CI после PUB-02/ERR-14: на Ubuntu job `test (ubuntu-latest)` падал в `RealDhtCatalogTests.test_public_catalog_roundtrip_over_real_libtorrent_dht` (`num_success=0`). Причина найдена по `dht_log`/`dht_pkt_alert`: частые повторы `dht_put_mutable_item` (каждые 0.25 с) отправляли get+put каждому узлу и превышали встроенный лимит libtorrent 5 пакетов/с на IP — DOS-blocker банил общий loopback-IP на 300 с, после чего ответы не приходили. `put()` повторяет до дедлайна с интервалом 2 с и по-прежнему объявляет успех только при `num_success > 0`; real-DHT тест использует таймауты 20 с, проверка «нет пиров → False» сохранена. Критерий выполнен — прогон `27b399d`: `test (ubuntu-latest)` и `test (windows-latest)` в статусе `success` (jobs API), temporary diagnostics удалены | `torr_ai/swarm/dht.py`, `tests/test_all.py`, `docs/ARCHITECTURE.*.md` |
| PERF-01 | P2 | ✅ Кэш деквантованных тензоров в `GgufFile.tensor()`: LRU с лимитом 256M элементов float32 (≈1 ГБ худший случай; меньший лимит бесполезен — циклический доступ по слоям даёт нулевой hit-rate). Результат на SmolLM2-135M: 24.9 с → 4.3 с на префилл+4 токена (×5.8), токены те же («Paris. Paris is»); тесты ядра зелёные | `inference/gguf.py`, `tests/` |
| PERF-02 | P2 | ✅ Distributed-режим бенчмарка: `tools/benchmark.py --model --distributed --remote-start/--remote-count` меряет генерацию с RPC-диапазоном блоков на настоящей модели (продуктовизация ручной проверки DIST-12: `benchmark_distributed_forward`). SmolLM2, 15 удалённых блоков: 7.9 с, текст «Paris. Paris is», ошибок 0; юнит-тест на фикстуре (`remote_layers=[1]`, текст совпал) зелёный | `tools/benchmark.py`, `tests/` |
| PERF-03 | P2 | ✅ Парсинг заголовка GGUF один раз: кэш метаданных/тензорного индекса по (path, mtime_ns, size) в `GgufFile` (токенизатор+ядро+бенчмарк больше не парсят ~100k элементов по 2–3 раза) и bulk-чтение числовых массивов в `cache._read_value`. Замер: повторный вызов в том же процессе 4.80 → 4.09 с; CLI-прогон в шуме ±0.5 с (4.19 против 4.27 до фикса, токены те же) — выигрыш детерминирован по числу парсингов (3 → 1 на процесс), а не по стене; тесты заголовка/токенизатора/кэша зелёные | `inference/gguf.py`, `storage/cache.py`, `tests/` |
| PERF-04 | P2 | ✅ Векторизация горячего пути ядра: numpy-RoPE (interleaved пары батчем), батчевое внимание по головам (einsum + GQA-индекс), numpy-округления вместо python `round` по элементам. Замер на SmolLM2 (16 токенов): 6.98 → 5.77 с (~17%), текст тот же; `compare_llama.py` PASS с тем же diff 0.00036; тесты ядра и эквивалентности RoPE зелёные | `inference/gguf.py`, `tests/` |
| PERF-05 | P2 | ✅ Векторизация чистки KV/активаций и greedy-сэмплера: `_clean_activation`/`_kv_rows` через один numpy `asarray`+`isfinite` вместо Python-циклов по элементам (профиль: ~2.5 с кумулятивно на 16 токенов), greedy-`argmax` через numpy; мёртвый prefix-only `download_model_from_url` без вызовов удалён. Замер на SmolLM2 (32 токена): 8.70 → 7.55 с (~13%), текст тот же; тесты зелёные | `inference/node.py`, `inference/sampler.py`, `app/service.py`, `tests/` |
| PERF-06 | P2 | ✅ KV не возвращается в ответе при сессионном режиме: клиент шлёт `kv_accept`, сервер отвечает `kv=[]` + `kv_len` (хеш KV по-прежнему в ответе, тело целиком под HMAC); старые клиенты/узлы не ломаются (флаг опционален, без него — прежний полный KV). Замер на SmolLM2 (15 блоков, 32 токена): 35.8 → 19.1 с (~46%), текст тот же; тесты payload/сессии зелёные | `inference/node.py`, `tests/` |
| PERF-07 | P2 | ✅ Не хэшировать KV в omit-режиме: сервер при `kv_accept` ставит `kv_sha256=""` и пропускает `canonical_json(updated_kv)` (клиент в omit-ветке хеш не сверяет, тело покрыто HMAC). Замер на SmolLM2 (15 блоков, 32 токена): 18.6 → 13.5 с (~27%), текст тот же; тесты payload/сессии зелёные | `inference/node.py`, `tests/` |
| TEST-01 | P2 | ✅ Два сервиса E2E одной машины: `tests/simulate_two_services.py` — сервис A импортирует GGUF, публикует релиз (хеши слоёв) и слои в DHT (FakeDhtSession), сервис B (отдельный data_dir, пин ключа A) докачивает все слои, файл сходится побайтно, куски сверены, чат отвечает; сценарий exit 0. Попутно исправлены: `SwarmService.add` затирал VERIFIED куски импорта, `LayerInfo.offset` (слои одного куска перезаписывали друг друга), пометка куска VERIFIED только при полной побайтной комплектности, устаревший список квантов DIST-09. Оговорка: одна машина/процесс, физические машины не проверялись | `tests/`, `swarm/service.py`, `app/service.py`, `inference/node.py`, `storage/cache.py`, `core/models.py` |
| TEST-02 | P2 | ✅ Рефреш верификации после докачки: `download_from_dht`/`download_from_webseeds` после полной загрузки кусков пересчитывают `entry.verification` через `_refresh_verification_after_download` (иначе integrity=False с момента add_torrent блокирует R13-run при STATUS READY); критерий выполнен — в двухсервисном сценарии `Verified/integrity=True` после докачки + тест `test_verification_refreshed_after_full_dht_download` | `app/service.py`, `tests/` |
| TEST-03 | P2 | ✅ Web-seed диапазон по offset слоя: `WebSeedClient.candidates()` запрашивает `[layer.offset, +size)` вместо диапазона кусков (слои одного куска больше не получают чужие байты); двухсервисный E2E `tests/simulate_webseed_services.py` (A отдаёт файл по HTTP Range, B докачивает все слои через web-seed, файл сходится побайтно, верификация рефрешится) + юнит-тест диапазона; сценарий добавлен в CI вместе с `simulate_two_services.py` | `swarm/webseed.py`, `tests/`, `.github/workflows/ci.yml` |
| TEST-04 | P2 | ✅ Аудит переходов по режимам: поток №11 в `tests/simulate_process.py` гоняет openai/llama-server/distributed туда-обратно на одном сервисе (готовый/неготовый релиз → `model_not_ready`, мёртвый сервер → чистый error-чанк, отсутствие бинаря → `runtime_unavailable`, fake-процесс llama, отмена стрима ровно один терминальный чанк, pause/resume/seed/publish/recheck/remove); попутный фикс — ошибка токенизатора в distributed-real forward становится чистым чанком `tokenizer_error` вместо общего крэша стрима (регрессия в `RealForwardTests`). Все 11 потоков зелёные в CI на обеих ОС | `tests/`, `inference/adapters.py` |
| TEST-05 | P2 | ✅ Кросс-процессный wide-RPC: `tests/simulate_two_nodes.py --wide` — та же двухпроцессная схема (primary kill → clone-down → reroute) на фикстуре hidden=64/ff=128/2 блока, где RPC-активации шире старого лимита 256; критерий выполнен — exit 0 локально и в CI на обеих ОС (прогон `ed1fabe`, шаг E2E `completed/success` ×2) | `tests/`, `.github/workflows/ci.yml` |
| TEST-06 | P2 | ✅ Проверка SmolLM2-360M из каталога: локальный первый шаг против llama.cpp b12977 — токенизация совпала, top-1 «Paris» и множество топ-5 совпали (префилл ~18 с); статус в `docs/MODELS.*.md` поднят со «ссылка жива» до «проверено локально» | `docs/MODELS.*.md` |
| TEST-07 | P2 | ✅ Проверка Qwen2.5-1.5B из каталога: файл скачан (1.04 ГиБ), токенизация совпала, top-1 «Paris» и топ-4 совпали с llama.cpp b12977 (префилл ~116 с на CPU-ядре); статус в каталоге поднят до «проверено локально» | `docs/MODELS.*.md` |
| TEST-08 | P2 | ✅ «Кусочек» для Qwen2.5-0.5B — отрицательный результат: префикс не работает, т.к. конвертер кладёт `output.weight` (5.9 МБ) и `token_embd` (150.6 МБ) в начале, а `output_norm` — в самом конце файла (491.396 МБ); при префиксе 256 МБ локальные блоки 0–1 есть, но генерация падает на обрезанном `output_norm`. Ограничение честно описано в каталоге (sparse-режим по тензорным диапазонам — отдельная возможная задача) | `docs/MODELS.*.md` |
| TEST-09 | P2 | ✅ Sparse-кусочек по тензорным диапазонам: частичный URL-импорт сохраняет заголовок + embedding/output/output_norm + блоки в пределах лимита разрежённым файлом (`partial_keep_ranges`, стриминг с пробным парсингом заголовка); на Qwen2.5-0.5B: лимит 0.26 ГБ → диапазоны 264 МиБ, embedding побайтно совпал, распределённая генерация с отдельным процессом-узлом дала тот же «Paris.»; каталог обновлён | `storage/cache.py`, `app/service.py`, `tests/` |
| TEST-10 | P2 | ✅ Sparse-кусочек для остальных моделей каталога: SmolLM2-360M (лимит 0.09 ГБ → 89 МиБ диапазонов, текст совпал с локальным «Paris,») и Qwen2.5-1.5B (лимит 0.45 ГБ → 449 МиБ диапазонов, текст «Paris.» совпал) — частичный URL-импорт + распределённая генерация с отдельным процессом-узлом; каталог обновлён | `docs/MODELS.*.md` |
| TEST-11 | P2 | ✅ Лимит места и для локального файла: `import_local_model_file` принимает `max_size_gb`/`allow_partial` и делает sparse-кусочек как URL-путь; воркеры мастера и URL-диалога передают лимит и `allow_partial=True` (foreground URL-импорт раньше отклонял превышение вместо partial); регрессия тестом локального sparse-импорта | `app/service.py`, `ui/dialogs.py`, `tests/` |
| TEST-12 | P2 | ✅ UI-переключение режимов в smoke: `tests/smoke_ui.py` гоняет openai → llama-server → distributed на живом окне (тип адаптера gateway, текст подсказки режима, доступность ввода без бинаря llama-server, подсказка real/unavailable для distributed) в CI на обеих ОС | `tests/smoke_ui.py` |
| TEST-13 | P2 | ✅ LAN-IP путь нодового RPC: probe + fetch_layer по не-loopback IPv4 этого же компьютера (ближайшая к двум физическим машинам проверка, достижимая на одном хосте) — TLS с pinned-сертификатом и `check_hostname=False` проходит по LAN-адресу, бинд 0.0.0.0; тест скипается только при отсутствии не-loopback интерфейса; локально по 192.168.x.x — probe/fetch OK; оговорка: вторая физическая машина по-прежнему не проверялась | `tests/test_all.py` (LayerNodeTests) |
| TEST-14 | P2 | ✅ Стресс переключения моделей в UI-smoke: второй синтетический релиз, 12 циклов `selectRow` между моделями + вкладка «Пиры» при живом таймере главного окна (регрессия ERR-11: до фикса offscreen это зависало в processEvents, на оконном бэкенде — нативный краш) — smoke ×2 локально зелёный | `tests/smoke_ui.py` |
| TEST-15 | P2 | ✅ Клик-стресс в UI-smoke: настоящие клики мыши (QTest) по строкам таблицы и вкладкам деталей — путь пользователя из-под оконного бэкенда (soak на реальных данных: 15 циклов кликов, таймер включён, выживает). Критерий выполнен — smoke ×2 локально и прогон `41716fd` (UI smoke success на обеих ОС, jobs API) | `tests/smoke_ui.py` |
| ERR-01 | P2 | ✅ Ошибки эксплуатации из реального `~/.torrai`: (1) отменённый/упавший URL-импорт оставляет многогигабайтный `.part` в downloads — уборка в finally (найденный в пользовательских данных `.part` на 4.52 ГБ не удалён автоматически — решение за владельцем); (2) sparse-partial после перезапуска помечался UNVERIFIED вместо PARTIAL (размер файла = полный, size-проверка не видела частичности) — фоновая верификация пересчитывает куски по хешам и возвращает PARTIAL при частичной комплектности; регрессии тестами (cleanup на cancel, restart partial) | `app/service.py`, `tests/` |
| ERR-02 | P2 | ✅ Ошибки эксплуатации из реального `~/.torrai`: (1) фоновый URL-импорт писал placeholder-манифест (total_size=0, без файлов) в БД до загрузки — после ошибки воркера запись оставалась навсегда («призрачный» релиз `local/url/qwen4…` в БД при пустом каталоге): placeholder не персистится, а на старте такие записи вычищаются; (2) стартовая загрузка уже скачанных релизов падала по квоте R5 (17+17 повторов «Не удалось загрузить торрент… квота исчерпана» в events): `reserve()` считал свои же файлы дважды (без исключения release_id), а `add_torrent` при загрузке из БД проверял полный размер вместо недостающих байтов — загрузка существующих записей квотой не гейтится, `reserve` считает только недостающие байты без учёта своих; регрессии тестами (failed background import не персистится, purge ghost на старте, повторный reserve без double-count, старт при крошечной квоте) — все зелёные, полный набор 293 теста | `app/service.py`, `storage/cache.py`, `tests/` |
| ERR-03 | P2 | ✅ Ошибки эксплуатации из реального `~/.torrai`: 184 повтора «репликация: … не отдал слой … HTTP 404» в events — пир рекламирует слой, которого у него нет; `mark_failure` не останавливал повторный выбор, потому что `observe()` воскрешал пира по свежей DHT-рекламе (`alive=True`, сброс failures) в каждом цикле: cooldown по паре (релиз, слой, пир) с экспоненциальным backoff (база `replication_retry_s`, потолок 3600 с) в `select_seed(purpose=replication)`/`auto_replicate` + дедупликация одинаковых отказов в логе сервиса (окно 600 с); регрессии тестами (cooldown пира после 404 с fallback на здорового, только плохой пир — слой пропускается без fetch, повторный отказ не спамит лог) — все зелёные, полный набор 296 тестов | `inference/orchestrator.py`, `app/service.py`, `tests/` |
| ERR-04 | P2 | ✅ Ошибки эксплуатации из реального `~/.torrai`: 76 повторов «R1: у слоя нет SHA-256…» в events (3–6 дек; сейчас манифесты хеши имеют, но механизм жив) — `heal_incomplete` по циклу на каждом проходе логировал пропуск каждого слоя без SHA в `download_from_webseeds`/`download_from_dht`/`fetch_layer`/`_replicate_layer`: единый `ApplicationService._log_once` (дедупликация по ключу с окном 600 с, тот же механизм, что ERR-03) для всех R1-точек; регрессии тестами (повторные heal-проходы с слоем без SHA дают одну строку лога, `_replicate_layer` аналогично) — все зелёные, полный набор 298 тестов | `app/service.py`, `tests/` |
| ERR-05 | P2 | ✅ Корень replication-404 из ERR-03: `Orchestrator.observe()` объединял слои пира union-ом навсегда — слой, удалённый владельцем, оставался «доступным» в телеметрии сессии и снова выбирался для репликации (404). Probe-снимок — авторитетный полный список слоёв узла: при `source="probe"` непустой список заменяет телеметрию вместо union; DHT/LAN-объявления по одному релизу сохраняют union; регрессия тестом (probe без слоя убирает его, DHT-объявление не затирает чужие слои) — зелёная, полный набор 299 тестов | `inference/orchestrator.py`, `tests/` |
| ERR-06 | P2 | ✅ Мёртвый контрол мастера импорта: чекбокс «allow_partial» (`ImportWizardDialog`) никуда не доходил — `_ImportUrlWorker`, `_LocalImportWorker` и фоновый путь URL-диалога хардкодили `allow_partial=True`, а preset мастера в `ImportModelUrlDialog` значение не переносил; снятый чекбокс молча игнорировался (нарушение DoD «нет мёртвых контролов»). Воркеры читают `options["allow_partial"]` (default True для самостоятельного URL-диалога, TEST-11), `_options()` URL-диалога переносит значение из preset; регрессии тестами (оба воркера с False/default, preset в _options) — все зелёные, полный набор 302 теста | `ui/dialogs.py`, `tests/` |
| ERR-07 | P2 | ✅ Мёртвые настройки (аудит всех 128 полей `Settings`): `refresh_hz`, `trusted_peers`, `banned_peers` нигде не читаются (ни логика, ни UI, ни тесты) — удалены из `Settings`; попутно усилен `SettingsStore.load` — неизвестные ключи старого JSON отфильтровываются вместо падения в молчаливый откат ко всем дефолтам (`Settings(**json)` TypeError): удаление/переименование полей больше не теряет пользовательские настройки; регрессии тестами (load с лишними ключами сохраняет значения, мёртвых полей нет) — все зелёные, полный набор 305 тестов | `core/models.py`, `app/settings_store.py`, `tests/` |
| ERR-08 | P2 | ✅ Мёртвые ключи локализации (аудит всех 729 ключей RU/EN): `dlg.refresh` и `set.min_suffix` не встречаются ни в коде, ни в тестах (остальные «unused» по литералу оказались динамическими конструкциями — f-строки `modelstatus.*` и списки ключей колонок/настроек); ключи удалены из обоих словарей, в `I18nTests` добавлен страж `test_no_dead_dictionary_keys` (литерал ключа или f-префикс в исходниках `torr_ai/` вне i18n.py) — зелёный, полный набор 306 тестов | `ui/i18n.py`, `tests/` |
| ERR-09 | P2 | ✅ Мёртвое поле `ChatParams.context_policy` (аудит всех полей: ни одного чтения в коде/тестах/доках) удалено; попутно усилен `StateStore._normalize_params` — неизвестные ключи старого JSON сессий отфильтровываются перед `ChatParams(**raw)` вместо TypeError при загрузке списка сессий (та же хрупкость, что ERR-07); регрессии тестами (старый JSON с context_policy грузится, поле отсутствует) — все зелёные, полный набор 308 тестов; живая БД пользователя (копия) грузит сессию новым кодом | `core/models.py`, `app/state.py`, `tests/` |
| ERR-10 | P2 | Краш приложения (подтверждён журналом Windows): access violation 0xc0000005 в Qt6Core при выборе модели/клике по вкладкам, воспроизведён локально на реальных данных (python.exe, тот же модуль и код исключения; без offscreen — с окном). Гонка вокруг 200-мс таймера главного окна: `details.update()` полностью перестраивал все таблицы на каждом тике, модальный `QMessageBox.question` открывался из таймера при переходе в READY, исключения из Python `lessThan`/`data` могли лететь в C++ сортировку. Укрепления: тяжёлый update деталей троттлится (смена выбора или раз в 5 тиков), готовность модели объявляется тостом вместо модалки из таймера, `lessThan`/`data` не выпускают исключения в Qt, заливка таблиц — с выключенными обновлениями, таймер тостов привязан к контексту жизни хоста; регрессии тестами (троттлинг update, без модалки при готовности, lessThan не бросает) — все зелёные, полный набор 311 тестов, UI-smoke OK; эмпирически: до фикса краш воспроизводился на оконном бэкенде на реальных данных (3 события AV в журнале Windows), после — 3/3 прогона полного сценария вкладок выжили (дампы только от принудительного завершения процесса) | `ui/torrents_view.py`, `ui/details_panel.py`, `ui/toasts.py`, `ui/i18n.py`, `tests/` |
| ERR-11 | P2 | ✅ Краш продолжается после ERR-10 (подтверждено журналом Windows 16:13–16:19, тот же offset 0x33d6ce в Qt6Core, запуск через run.bat = текущий код): бисект на реальном окне и данных показал виновника — `TorrentTableModel.refresh()` эмитил голый `layoutChanged` каждые 200 мс из таймера; при переключениях выделения в таблице это приводило к нативному AV в Qt6Core (режимы без эмитa и без refresh таблицы выживают все 30 переключений). Фикс: смена состава строк — `beginResetModel/endResetModel` по сигнатуре id записей, неизменный состав — `dataChanged` по диапазону; регрессии тестами (dataChanged при том же составе, reset при смене, без layoutChanged) — все зелёные, полный набор 312 тестов, UI-smoke OK; эмпирически: до фикса краш на 0-м переключении, после — 3/3 прогона по 30 переключений выжили | `ui/torrents_view.py`, `tests/` |
| ERR-12 | P2 | ✅ Замороженная сборка не стартует («Unhandled exception in script» в диалоге PyInstaller при установке 0.4.3, поймано проверкой установщика): отложенные вердикты строились как `VerificationVerdict(False, ["причина"], [])` — в `integrity` попадал список, и `ok` возвращал список; `ChatView._update_availability` присваивал его в `enabled` и падал на строгом `QWidget.setEnabled(list)`. Фикс: `VerificationVerdict.ok` всегда bool, все отложенные конструкции — именованные (`label/signer/integrity/origin/reasons`), `enabled` в чате принудительно bool во всех режимах; регрессии тестами (ok строго bool на легаси-конструкции, отложенный вердикт из add_torrent — bool) — все зелёные, полный набор 314 тестов, smoke OK; замороженная сборка с фиксом запускается (заголовок «TorrAi 0.4.3», установка/удаление чистые) | `core/models.py`, `app/service.py`, `ui/chat_view.py`, `tests/` |
| ERR-13 | P2 | ✅ Программа не запускается после удаления всех релизов (12.12 удалены обе модели; 13.12 три запуска умирают до окна, трейсбек воспроизведён из run.py): (1) demo-bootstrap в `start()` вызывал `add_torrent(demo)` без try/except — ошибка квоты R5 рушила весь старт; (2) в кэше накопились 4 осиротевших демо-файла по 2.1 ГБ (`models--hf_demo_*`): каждый клик «демо» создавал новый random-id релиз со своим файлом, удаление записи без файлов оставляло каталог, а `used_bytes` считает логический размер — 10.5 ГБ при квоте пользователя 7 ГБ. Фикс: bootstrap обёрнут (старт продолжается без демо, ошибка в лог), `add_demo` переиспользует существующий демо-релиз, старт логирует предупреждение о каталогах кэша без записей с суммарным размером; добавлены `orphan_cache_dirs`/`cleanup_orphan_cache` и кнопка «Очистить кэш без записей» в настройках (сироты определяются по родителю `snapshots` — `models--<release>`, поэтому живые релизы не задеваются); регрессии тестами (старт при крошечной квоте и пустой БД не падает, add_demo повторно возвращает тот же релиз, предупреждение о сиротах, очистка удаляет сироту и сохраняет живой релиз) — все зелёные, полный набор 318 тестов + UI smoke; запуск на живых данных пользователя доходит до «TorrAi готов» без трейсбека | `app/service.py`, `ui/settings_view.py`, `ui/i18n.py`, `tests/` |
| ERR-14 | P1 | ✅ Краш при закрытии публичного каталога / фоновых QThread-диалогов: `PublicCatalogDialog` запускал `_CatalogSearchWorker(QThread)`, закрытие окна во время поиска оставляло поток живым, а объект QThread уничтожался вместе с диалогом — Qt аварийно завершал процесс (`QThread: Destroyed while thread is still running`, `0xC0000409`); тот же риск был у `ImportModelUrlDialog`/`_ImportUrlWorker`. Плюс UI-поиск и фоновый публикатор делили одну `LibtorrentDhtSession` без блокировки и крали `dht_put_alert` в `pop_alerts()`, из-за чего публикация чанка манифеста 2/3 падала при открытом поиске. Фикс: `_ThreadKeeper`/`keep_qthread_alive()` удерживает QThread до `finished` и удаляет через `deleteLater`, `shutdown_qthread_workers()` отменяет и ждёт воркеры перед выходом; диалоги в `done`/`closeEvent` отменяют воркер и отключают сигналы; воркеры используют Event-отмену, `search_public_catalog`/`search_catalog` проверяют `cancel` между слотами каталога; `LibtorrentDhtSession` сериализует `put/get/add_node/stop/_drain` через `RLock`. Регрессии: subprocess-тест закрытия обоих диалогов с медленным воркером (до фикса `-1073740791`), тест сериализации конкурентных put/get, тест отмены между слотами; полный набор + UI smoke | `ui/dialogs.py`, `ui/torrents_view.py`, `ui/app.py`, `swarm/dht.py`, `app/service.py`, `tests/` |
| ERR-15 | P1 | ✅ Крэш при повторном поиске каталога после завершения воркера: `PublicCatalogDialog.start_search()` вызывал `isRunning()` на stale Python-обёртке, когда C++-объект QThread уже удалён через `finished/deleteLater` (`RuntimeError: Internal C++ object (_CatalogSearchWorker) already deleted`, воспроизведено на машине без libtorrent). Фикс: `_is_worker_running()` перехватывает `RuntimeError` и очищает ссылку; `_on_results/_on_failed` тоже обнуляют ссылку; тот же guard добавлен в диалог URL-импорта. Критерий: после завершения/удаления воркера повторный поиск не падает и создаёт новый воркер | `torr_ai/ui/dialogs.py`, `tests/test_all.py` |
| BETA-01 | P2 | ✅ Бета 0.3.0: каталог моделей с прямыми ссылками (`docs/MODELS.ru.md`/`MODELS.en.md`, ссылки проверены HEAD), простое описание «кусочек вместо всей модели» в README/index и доказательство на SmolLM2 (48 МБ префикс локально + 23 блока на отдельном процессе-узле = тот же текст), поддержка qwen2 (arch-метаданные, NeoX-RoPE, q/k/v bias; фикс капа 100k в `_read_value` для словарей >100k), релизный порез 0.3.0 (minor, тег `v0.3.0`) + пересборка установщика с установкой-запуском (заголовок «TorrAi 0.3.0»; первый запуск сразу после установки один раз поймал гонку AV-сканирования DLL — повторный запуск той же копии чистый) | `docs/`, `inference/gguf.py`, `storage/cache.py`, `README.md`, `tools/release.py` |

---

## 5. Спецификация интерфейса (UI/UX)

### 5.1. Принципы

1. **Честность.** Пользователь всегда видит, что реально, а что нет; имитаций нет.
2. **Обратимость.** Любое долгое действие можно остановить; удаление — с подтверждением.
3. **Предсказуемость.** Одинаковые состояния выглядят и называются одинаково.
4. **Прогресс.** Долгая операция показывает этап, проценты, скорость и ETA.
5. **Доступность.** Управление с клавиатуры, читаемый контраст, масштабируемый шрифт.
6. **Двуязычность.** RU/EN переключаются на лету, тексты не обрезаются.

### 5.2. Информационная архитектура

```text
Главное окно
├── Меню: Файл · Правка · Вид · Сеть · Инструменты · Справка
├── Тулбар: Добавить · Импорт по URL · Пауза · Стоп · Перепроверить · Узлы · Настройки
├── Список релизов (таблица + поиск + фильтры)
├── Панель деталей (вкладки)
│   ├── Общее
│   ├── Слои
│   ├── Файлы
│   ├── Пиры
│   ├── Трекеры
│   ├── Скорость
│   ├── ОЗУ + HDD
│   ├── Инференс
│   └── Оркестратор
├── Нижняя панель: Чат · Статистика · Лог
└── Статус-бар: сеть · скорость · токены · баланс · версия
```

### 5.3. Экраны и состояния

#### Онбординг

- Кратко: что делает TorrAi, какие данные и куда сохраняются.
- Ресурсы: CPU, GPU/VRAM, RAM, диск, сеть.
- Папка хранения и квота; кнопка «Изменить».
- Сеть: LAN + DHT + web-seeds (по умолчанию), без ручного выбора режима.
- Обязательное согласие; кнопка «Продолжить» неактивна без него.
- «Подробнее» — раскрывает детали, не блокирует основной путь.

#### Главное окно

- Пустое состояние: «Нет релизов» + «Добавить модель».
- Загрузка: скелетон/прогресс, а не пустой экран.
- Ошибка: баннер с текстом, кодом и кнопкой «Повторить».

#### Список релизов

- Колонки: имя, статус, прогресс, размер, скачано, отдано, скорость ↓/↑, пиры, сиды,
  рейтинг, лицензия, режим, обновлено.
- Поиск по имени/ID, фильтры по статусу/лицензии/режиму.
- Сортировка по любой колонке, сохранение раскладки.
- Контекстное меню: открыть, пауза, перепроверить, докачать, опубликовать, удалить.
- Массовые действия для выбранных строк.
- Бейджи: «частично», «карантин», «проверено», «сидинг».

#### Детали релиза

- «Общее»: подпись, хеши, инфохеш, лицензия, источник, кнопки действий.
- «Слои»: виртуальная сетка, статус каждого слоя, копирование SHA-256.
- «Файлы»: пути, размеры, хеши, «открыть папку».
- «Пиры»: адрес, клиент, прогресс, скорость, репутация, страна (если есть).
- «Трекеры»: URL, статус, ошибка, ручное обновление.
- «Скорость»: график ↓/↑ за интервал.
- «ОЗУ + HDD»: два прогрессбара, предупреждение о волатильности RAM, токены.
- «Инференс»: режим, модель, готовность, первый токен, tok/s, очередь.
- «Оркестратор»: клоны, ping, очередь, нагрузка, доля модели, причина выбора.

#### Мастер импорта

1. Источник: файл, `.torrent`, magnet, URL, Hugging Face.
2. Проверка: размер, квантование, лицензия, свободное место.
3. План: папка, куски, слои, частичная загрузка.
4. Загрузка: прогресс, скорость, ETA, пауза/продолжить, отмена, retry.
5. Проверка: SHA-256, подпись, отчёт.
6. Готово: «Открыть в чате», «Опубликовать», «Показать в списке».

#### Чат

- Левая колонка: сессии и модели; поиск, переименование, удаление с подтверждением. Удаление последнего чата оставляет пустой черновик и не создаёт новую сессию.
- Центр: диалог, потоковый вывод, Stop, повтор, редактирование последнего сообщения.
- Правая колонка: параметры (Auto/ручной), метрики, маршрут слоёв.
- Вложения: drag&drop, предпросмотр, лимит размера, понятная ошибка.
- Баннеры: «модель не готова», «реальный forward недоступен», «нет связи с узлом», «остановлено».
- Экспорт `.md` и копирование ответа.

#### Настройки

- Группы: Общие, Хранение, Сеть, Инференс, Доверие, API, Внешний вид, Дополнительно.
- Поиск по настройкам.
- Валидация на месте: путь, порт, URL, число, диапазон.
- «Применить» и «Сбросить группу»; предупреждение о перезапуске, если нужно.
- Импорт/экспорт настроек без секретов.

#### Оркестратор

- Живая таблица: узел, клоны, диск/RAM/VRAM, ping, очередь, нагрузка, доля модели.
- Фильтры по слою/узлу/состоянию.
- Объяснение маршрута: почему выбран этот узел, почему случился reroute.
- Действия: включить/выключить узел, закрепить, реплицировать слой.

#### Статистика и лог

- Статистика: скачано/отдано, токены, кредиты, успешные/неуспешные узлы, экспорт CSV.
- Лог: уровни, фильтр, поиск, копирование, сохранение, автоскролл с паузой.

### 5.4. Обратная связь и состояния

| Состояние | Требование |
|---|---|
| Пусто | Объяснение + основное действие |
| Загрузка | Прогресс/скелетон, без зависания UI |
| Успех | Краткий тост + обновление данных |
| Ошибка | Что случилось, почему, что сделать, «Повторить»/«Подробнее» |
| Оффлайн | Понятный статус, локальные функции доступны |
| Карантин | Красный бейдж, Run недоступен, причина видна |

### 5.5. Доступность

- Полная навигация с клавиатуры, видимый фокус, логичный порядок Tab.
- Подписи `accessibleName`/`accessibleDescription` для иконок и таблиц.
- Контраст не ниже WCAG AA; не полагаться только на цвет.
- Масштаб шрифта и высокий DPI без обрезки; минимальный размер окна.
- Уважать системные настройки анимации (уменьшение движения).

### 5.6. Локализация

- Все строки — через `ui/i18n.py`; никаких литералов в виджетах.
- Переключение RU/EN без перезапуска; выбранный язык сохраняется.
- Плюрализация и форматирование чисел/дат/размеров через locale.
- Документация и UI используют одну терминологию (слой, кусок, релиз, сидинг).

### 5.7. Визуальная система

- Тёмная тема по умолчанию, светлая и системная — опционально.
- Единые отступы, радиусы, типографика и иконки.
- Цветовые токены для статусов: успех, предупреждение, ошибка, информация.
- Графики и прогрессбары читаемы в обеих темах.

---

## 6. Тестирование и CI

### 6.1. Уровни

| Уровень | Что проверяет | Команда |
|---|---|---|
| Unit | модели, правила, подписи, куски, планировщик | `python -m unittest discover -s tests -v` |
| Integration | импорт URL, торрент-расклад, libtorrent, dокачка | `tests/` + локальный HTTP |
| UI smoke | запуск окна, вкладки, чат без падения | `python tests/smoke_ui.py` |
| Simulation | сквозные сценарии процесса | `$env:PYTHONPATH='.'; python tests/simulate_process.py` |
| Docs | ссылки, fences, обязательные файлы, RU/EN | `python tools/check_docs.py` |
| Static | `compileall`, неопределённые имена, mojibake | CI |
| E2E (P2) | два узла: импорт → сидинг → скачивание → чат | `python tests/simulate_two_nodes.py` (distributed RPC + потеря узла + reroute) и `python tests/simulate_two_services.py` (два сервиса: импорт → публикация → DHT-докачка → чат; физические машины не покрыты) |

### 6.2. Обязательные регрессии

- URL-импорт: `FileInfo`, bencode, порядок подписи, расклад, прогресс.
- `llama-server`: `ensure()` с фейковым бинарником и без пути.
- Отсутствие `?????` в исходниках и UI-строках.
- Токенизатор/сэмплер: фиксированный seed, эталонные токены.
- API: SSE, отмена, коды ошибок.

### 6.3. CI

- GitHub Actions: Windows (основной) и Linux (docs/unit, где возможно).
- Шаги: install → compileall → docs → unit → smoke → simulation.
- Кэш pip; артефакты логов при падении.
- Запрет merge при красном CI.

---

## 7. Риски и меры

| Риск | Вероятность | Влияние | Мера |
|---|---|---|---|
| Реальные веса нельзя хранить в репозитории | Высокая | Среднее | Скачивание/импорт, модели с лицензией, тестовые GGUF-фикстуры |
| libtorrent недоступен на машине | Средняя | Высокое | Симуляция + явный статус, интеграционные тесты опциональны |
| Распределённый forward сложнее, чем кажется | Высокая | Высокое | Сначала токенизатор/сэмплер, эталон llama.cpp, маленькая модель |
| NAT/файрвол мешает DHT/LAN | Средняя | Среднее | LAN fallback, web-seeds, понятные ошибки |
| Разные GPU/кванты | Высокая | Среднее | Поддержка подмножества, явный отказ, fallback |
| Безопасность RPC | Средняя | Высокое | TLS+HMAC, SHA-256, лимиты, запрет внешнего RPC |
| Разрастание UI-скоупа | Высокая | Среднее | Приоритеты, Definition of Done, поэтапность |
| Mojibake возвращается | Средняя | Низкое | Статическая проверка в CI |

---

## 8. Первый спринт (2 недели)

Цель: закрыть M0 и подготовить M1.

| День | Работа | Результат |
|---|---|---|
| 1–2 | FIX-01…FIX-03, FIX-05 | URL-импорт и `llama-server` не падают |
| 3–4 | FIX-04 + интеграционный тест | libtorrent видит правильный расклад |
| 5 | FIX-06, FIX-09 | Нет mojibake и неопределённых имён |
| 6–7 | FIX-07, FIX-08 | Реальная карта слоёв + регрессии |
| 8–9 | MODEL-01, MODEL-04 | Мастер импорта и единый расклад |
| 10 | UI-02 (черновик) | Прогресс/пауза/отмена в мастере |
| 11 | OPS-01, OPS-02 | CI с docs/unit/compileall |
| 12 | Обновление плана и документации | Статусы, CHANGELOG, RU/EN |

Критерий выхода спринта: все P0 закрыты, тесты и CI зелёные, мастер импорта
работает для файла и URL на реальной модели.

---

## 9. Обязанности агента (правило W7)

1. Прочитать `docs/PLAN.md` и `docs/PLAN.en.md` перед началом работы.
2. Выбрать задачу с наибольшим приоритетом; не начинать P1, пока открыты P0.
3. Проверить, что задача есть в плане; если нет — сначала добавить её с ID и критериями.
4. Реализовать задачу, выполнить критерии приёмки, добавить/обновить тесты.
5. Обновить статус задачи и, при необходимости, план в том же коммите.
6. Обновить RU/EN документацию (W1), включая `docs/PLAN.*.md`.
7. Запустить `python tools/check_docs.py` и релевантные тесты (W6).
8. Сделать атомарный коммит `feat|fix|docs|test|refactor|chore: ... (ID)` и push в `origin/main` (W2/W3).
9. Не маскировать сбой: если задача заблокирована, поставить ⛔ и указать причину.
10. Не ослаблять R1–R33 и не выдавать имитацию за реальный результат.

---

## 10. Журнал изменений плана

| Версия | Дата | Изменение |
|---|---|---|
| 1.0 | 2026-12-09 | Первая версия: аудит, M0–M6, UI-спецификация, W7 |
| 1.1 | 2026-12-10 | MODEL-04 ✅: единая раскладка релиза/торрента/`save_path` в `core/paths.py` + общий `build_torrent_bytes`; тесты `ModelLayoutTests` |
| 1.2 | 2026-12-10 | MODEL-01 ✅: мастер импорта (URL/`.gguf`/`.torrent`/magnet), единая валидация `import_model`, импорт локального файла; тесты `ImportSourceTests` |
| 1.3 | 2026-12-10 | MODEL-02 ✅: нормализация Hugging Face ссылок (`blob`/`raw` → `resolve`) в `pack/fetch.py` + валидация; тесты в `ImportSourceTests` |
| 1.4 | 2026-12-10 | MODEL-03 ✅: проверки смещений/размеров в `parse_gguf_layers`, `gguf_tensor_summary` с предупреждением о неизвестных dtype; тесты `GgufLayerMapTests` |
| 1.5 | 2026-12-10 | MODEL-05 ✅: resume после перезапуска с per-piece проверкой, статус HEALING, восстановление wait-for-peers; тесты `PartialHealTests` |
| 1.6 | 2026-12-10 | MODEL-06 ✅: `recheck_report` (файлы/куски/слои) + `layer_integrity_map`, отчёт в UI; тесты `RecheckReportTests` |
| 1.7 | 2026-12-10 | MODEL-07 ✅: consent-гейт публикации, лицензия в `can_seed`, read-only fallback в hardlink-view, runtime upload-лимит; тесты `SeedingGateTests` |
| 1.8 | 2026-12-10 | MODEL-08 ✅: дедупликация каталога по infohash, импорт/экспорт `manifest.json` с гейтом подписи; тесты `CatalogDedupeTests` |
| 1.9 | 2026-12-10 | INFER-01 ✅: llama-server health-check/логи/порт/аргументы, ранний выход с хвостом лога; тесты `LlamaServerRuntimeTests` |
| 1.10 | 2026-12-10 | INFER-02 ✅: понятные crash/timeout ошибки, опциональный автоперезапуск `llama_auto_restart`, `restart()`; тесты в `LlamaServerRuntimeTests` |
| 1.11 | 2026-12-10 | INFER-03 ✅: retry до первого байта и `list_models()` в OpenAI-адаптере; тесты `OpenAiRetryTests` |
| 1.12 | 2026-12-10 | INFER-04 ✅: `GenerationStats.demo` + пометки в UI/API, демо не маскируется под реальный ответ; тесты `DemoHonestyTests` |
| 1.13 | 2026-12-10 | INFER-05 ✅: отмена стриминга всегда с финальным чанком и метриками; тесты `StreamingCancelTests` |
| 1.14 | 2026-12-10 | INFER-06 ✅: единый формат ошибок с кодами, кнопка «Повторить» в чате, error в SSE; тесты `UnifiedErrorTests` |
| 1.15 | 2026-12-10 | INFER-07 ✅: mmap-чтение тензоров, строгий dtype-гейт в `supports()`, warning при stub-fallback; тесты `GgufKernelFallbackTests` |
| 1.16 | 2026-12-10 | DIST-01 ✅: токенизатор из GGUF (BPE + SentencePiece fallback, encode/decode, specials); тесты `GgufTokenizerTests` |
| 1.17 | 2026-12-10 | DIST-02 ✅: embedding_info/embedding_vector/logits с проверками размерностей; тесты `GgufEmbeddingTests` |
| 1.18 | 2026-12-10 | DIST-03 ✅: сэмплер (temperature/top-k/top-p/repetition penalty/seed/stop); тесты `SamplerTests` |
| 1.19 | 2026-12-10 | DIST-04 ✅: реальный autoregressive forward по слоям (локально и через RPC) со стримингом токенов, fallback в stub; тесты `RealForwardTests` |
| 1.20 | 2026-12-10 | DIST-05 ✅: сессионный KV на владельце слоя (LRU, окно, SHA-256); тесты `KvSessionTests` |
| 1.21 | 2026-12-10 | DIST-06 ✅: retry транзиентных сбоев RPC с переподписью, HTTP-детали, cancel; тесты `DistRpcRetryTests` |
| 1.22 | 2026-12-10 | DIST-07 🧪: независимый референс блока + детерминизм по seed (бинарь llama.cpp недоступен); тесты в `RealForwardTests` |
| 1.23 | 2026-12-10 | DIST-08 ✅: `real_forward_probe` + индикаторы real/demo в чате и деталях; тесты `RealForwardProbeTests` |
| 1.24 | 2026-12-10 | OPS-01/02 ✅: полный CI (Windows+Linux: docs/compileall/mojibake/F821/unit/smoke/simulation), `tools/check_mojibake.py` |
| 1.25 | 2026-12-10 | UI-01 🟨: i18n-инфраструктура и главное окно/тулбары/чат переведены на словарь, язык переключается без перезапуска; тесты `I18nTests` + smoke |
| 1.26 | 2026-12-10 | UI-01 🟨 (продолжение): statistics/orchestrator/details/theme мигрированы на словарь, единицы времени/размера следуют языку; остались диалоги, чат и настройки |
| 1.27 | 2026-12-10 | UI-01 🟨 (продолжение): все диалоги, таблица торрентов и окна API/About мигрированы на словарь; остались тело чата и настройки |
| 1.28 | 2026-12-10 | UI-01 ✅: тело чата и настройки мигрированы, локализация завершена (переключатель без перезапуска) |
| 1.29 | 2026-12-10 | UI-10 ✅: тёмная/светлая/системная тема, применение без перезапуска; тесты `ThemeTests` + smoke |
| 1.30 | 2026-12-10 | UI-11 ✅: тосты и центр ошибок с бейджем в статус-баре; тесты `ToastLogTests` + smoke |
| 1.31 | 2026-12-10 | UI-03 ✅: поиск/фильтр/сортировка/колонки/контекстное меню таблицы торрентов; тесты `TorrentFilterTests` + smoke |
| 1.32 | 2026-12-10 | UI-09 ✅: масштаб шрифта, фокус, доступные имена, горячие клавиши, контраст AA; тесты `ThemeTests` + smoke |
| 1.33 | 2026-12-10 | UI-06 ✅: поиск по настройкам, валидация путей/URL, импорт/экспорт без секретов; тесты `SettingsExchangeTests` + smoke |
| 1.34 | 2026-12-10 | UI-02 ✅: пауза/возобновление загрузки и ETA в мастере импорта; тест pause_cb в `ImportSourceTests` |
| 1.35 | 2026-12-10 | UI-04 ✅: действия в деталях релиза, пустое состояние, фикс отсутствующего `set_entry`; smoke |
| 1.36 | 2026-12-10 | UI-05 ✅: drag&drop вложений и редактирование сообщений в чате; smoke |
| 1.37 | 2026-12-10 | UI-07 ✅: фильтр оркестратора, объяснение маршрута, репликация выбранного слоя; тест `OrchestratorActionTests` + smoke |
| 1.38 | 2026-12-10 | UI-08 ✅: квота места в онбординге до согласия; smoke |
| 1.39 | 2026-12-10 | MODEL-10 ✅: полное удаление релиза с очисткой кэша/seed-вида/истории; тесты `ReleaseDeleteTests` |
| 1.40 | 2026-12-10 | MODEL-09 ✅: рекомендации куска/слоёв по размеру модели в мастере импорта; тест `ImportRecommendationTests` |
| 1.41 | 2026-12-10 | DIST-09 ✅: явный отказ импорта для неподдерживаемых квантов (Q2_K/Q3_K/IQ…); тест в `GgufTokenizerTests` |
| 1.42 | 2026-12-10 | UI-12/13 ✅: CSV-экспорт статистики, фильтр/копирование/сохранение лога; тесты `LogFilterAndCsvTests` |
| 1.43 | 2026-12-10 | UI-14 ✅: минимальный размер окна 520×340 для узких экранов и DPI; CI полностью зелёный (ран #20) |
| 1.44 | 2026-12-10 | TRUST-02 ✅: подписанный экспорт/импорт кредитов и репутации с монотонным импортом; тесты `TrustExportImportTests` |
| 1.45 | 2026-12-10 | TRUST-03 ✅: takedown-список, журнал лицензионных решений в деталях; тесты `TakedownTests` |
| 1.46 | 2026-12-10 | OPS-06 ✅: OpenAPI-схема и эндпоинт `/openapi.json`; тесты `OpenApiSchemaTests` |
| 1.47 | 2026-12-10 | TRUST-01 ✅: раздел границ доверия R12–R33 в RULES RU/EN |
| 1.48 | 2026-12-10 | OPS-03 ✅: портативная сборка PyInstaller (onedir), проверена запуском бинаря |
| 1.49 | 2026-12-10 | OPS-05/DIST-10 🧪: `tools/benchmark.py` — импорт/forward/RPC RTT на синтетической фикстуре |
| 1.50 | 2026-12-10 | INFER-08/09 ✅: формализованы GPU-offload аргументы и лимит вложений тестами |
| 1.51 | 2026-12-10 | TRUST-04 ✅: исследование CAS/консенсуса каталога в ARCHITECTURE RU/EN (рекомендация — append-only журнал) |
| 1.52 | 2026-12-10 | OPS-07 ✅: установщик Windows (Inno Setup), проверен компиляцией |
| 1.53 | 2026-12-10 | DHT-01 ✅: append-only журнал каталога DHT с чтением union по seq |
| 1.54 | 2026-12-10 | DIST-07 ✅: сверка с бинарём llama.cpp b12977 (token-for-token), ggml-layout/SwiGLU/RoPE/final-norm в ядре, `tools/compare_llama.py` |
| 1.55 | 2026-12-10 | OPS-05 🧪: real-режим бенчмарка на SmolLM2-135M (совпал с llama.cpp); деквантовка Q4_1/Q5_0/Q5_1 и исправленный Q4_0, снят лимит 256 у локального ядра, `parse_gguf_layers` по offset-порядку |
| 1.56 | 2026-12-10 | DIST-10 ✅: двухпроцессный E2E (`tests/simulate_two_nodes.py`) — потеря узла, clone-down, reroute на запасной клон; `DistributedRerouteTests` |
| 1.57 | 2026-12-10 | OPS-08 ✅: `simulate_two_nodes.py` добавлен шагом в CI (Windows), сценарий зелён локально |
| 1.58 | 2026-12-10 | OPS-09 ✅: двухпроцессный E2E также на Linux-CI (прогон `ceba2b9` success на обеих ОС); OPS-05 🧪→✅ (реальные данные проверены) |
| 1.59 | 2026-12-10 | PERF-01 ✅: LRU-кэш деквантованных тензоров (256M элементов); SmolLM2-135M 24.9 с → 4.3 с на префилл+4 токена |
| 1.60 | 2026-12-10 | OPS-04 ✅: `tools/release.py` (bump/cut, синхронизация версии), changelog нарезан как `[0.1.0] - 2026-12-10`; `ReleaseScriptTests` |
| 1.61 | 2026-12-10 | TEST-01 ✅: два сервиса E2E (`simulate_two_services.py`); фиксы `SwarmService.add`, `LayerInfo.offset`, полноты куска при докачке слоёв, списка квантов DIST-09 |
| 1.62 | 2026-12-10 | TEST-02 ✅: рефреш верификации после DHT/web-seed докачки (stale integrity больше не блокирует R13) |
| 1.63 | 2026-12-10 | DIST-11 ✅: RPC-активации до 16384 и тело forward до 16 МБ; распределённая SmolLM2-135M работает (hidden=576) |
| 1.64 | 2026-12-10 | Релиз 0.2.0: нарезка `tools/release.py minor`, версии синхронизированы (`__version__` + installer), changelog `[0.2.0] - 2026-12-10`, тег `v0.2.0` |
| 1.65 | 2026-12-10 | DIST-12 ✅: распределённая генерация SmolLM2 с 15 RPC-слоями подряд (blk.10–24, сессионный KV) — текст совпал с локальным |
| 1.66 | 2026-12-10 | PERF-02 ✅: `benchmark.py --distributed` — RPC-диапазон блоков одной командой; SmolLM2 15 блоков за 7.9 с, текст совпал |
| 1.67 | 2026-12-10 | TEST-03 ✅: web-seed Range по `layer.offset`; двухсервисный web-seed E2E в CI (вместе с two-services) |
| 1.68 | 2026-12-10 | Релиз 0.2.1: `tools/release.py patch` (DIST-12/PERF-02/TEST-03), тег `v0.2.1`, установщик пересобран и проверен установкой |
| 1.69 | 2026-12-10 | DIST-13 ✅: полная RPC-выгрузка SmolLM2 (все 30 блоков, сессионный KV) — текст совпал с локальным |
| 1.70 | 2026-12-10 | OPS-10 ✅: UI smoke также на Linux-CI (прогон `dc8c539` success на обеих ОС) |
| 1.71 | 2026-12-10 | OPS-11 ✅: process simulation также на Linux-CI (прогон `d1881f1` success на обеих ОС); Windows-only шагов в CI не осталось |
| 1.72 | 2026-12-10 | PERF-03 ✅: кэш заголовка GGUF (mtime/size) и bulk-чтение числовых массивов; парсинг заголовка один на процесс вместо трёх |
| 1.73 | 2026-12-10 | PERF-04 ✅: векторизация RoPE/attention/округлений в ядре; SmolLM2 16 токенов 6.98 → 5.77 с, сверка с llama.cpp PASS |
| 1.74 | 2026-12-10 | TEST-04 ✅: аудит переходов по всем режимам (поток №11 в simulate_process) + чистый `tokenizer_error` в distributed-real forward |
| 1.75 | 2026-12-10 | DIST-14 ✅: KV не дублируется в теле RPC при сессионном режиме; SmolLM2 distributed 44.9 → 36.9 с |
| 1.76 | 2026-12-10 | TEST-05 ✅: двухпроцессный wide-RPC (hidden=64) в CI на обеих ОС |
| 1.77 | 2026-12-10 | BETA-01 ✅: бета 0.3.0 — каталог моделей с прямыми ссылками, «кусочек» доказан кросс-процессно, поддержка qwen2, тег `v0.3.0`, установщик проверен установкой |
| 1.78 | 2026-12-10 | TEST-06 ✅: SmolLM2-360M из каталога сверен с llama.cpp (top-1 «Paris»), статус в каталоге обновлён |
| 1.79 | 2026-12-10 | TEST-07 ✅: Qwen2.5-1.5B из каталога сверен с llama.cpp (top-1 «Paris») |
| 1.80 | 2026-12-10 | TEST-08 ✅: «кусочек» для Qwen2.5 не работает префиксом (output_norm в конце файла) — ограничение задокументировано в каталоге |
| 1.81 | 2026-12-10 | TEST-09 ✅: sparse-кусочек по тензорным диапазонам (частичный URL-импорт); Qwen2.5-0.5B 264 МиБ локально + блоки на узле = тот же текст |
| 1.84 | 2026-12-10 | PERF-05 ✅: numpy-чистка KV/активаций и greedy-argmax; SmolLM2 32 токена 8.70 → 7.55 с; мёртвый `download_model_from_url` удалён |
| 1.85 | 2026-12-10 | PERF-06 ✅: KV не возвращается в сессионных RPC-ответах (`kv_accept`/`kv_len`, обратно совместимо); SmolLM2 distributed 35.8 → 19.1 с |
| 1.86 | 2026-12-10 | Релиз 0.4.0: `tools/release.py minor` (sparse-импорт TEST-09, лимит для локальных файлов TEST-11, PERF-05/06), тег `v0.4.0`, установщик пересобран и проверен установкой |
| 1.87 | 2026-12-10 | PERF-07 ✅: без хэша KV в omit-ответах RPC; SmolLM2 distributed 18.6 → 13.5 с |
| 1.88 | 2026-12-10 | TEST-12 ✅: UI smoke гоняет все четыре режима вживую (адаптер/подсказка/доступность) на обеих ОС |
| 1.89 | 2026-12-10 | OPS-12 ✅: Linux portable-сборка отдельным CI-job (артефакт + smoke-запуск), spec с платформенными условностями |
| 1.90 | 2026-12-10 | OPS-13 ✅: macOS portable-сборка отдельным CI-job (артефакт + smoke-запуск) |
| 1.91 | 2026-12-10 | ERR-01 ✅: уборка `.part` после отменённого URL-импорта; sparse-partial после перезапуска снова PARTIAL, а не UNVERIFIED |
| 1.92 | 2026-12-10 | ERR-02 ✅: placeholder фонового URL-импорта больше не персистится (ghost-записи вычищаются на старте); скачанные релизы загружаются без квотного гейта, reserve считает только недостающие байты |
| 1.93 | 2026-12-10 | ERR-03 ✅: cooldown пары (пир, слой) с экспоненциальным backoff в репликации + дедупликация одинаковых отказов в логе — конец спаму «не отдал слой … 404» |
| 1.94 | 2026-12-10 | ERR-04 ✅: единый `_log_once` для R1-пропусков слоёв без SHA-256 — heal-циклы больше не спамят лог одинаковыми строками |
| 1.95 | 2026-12-11 | ERR-05 ✅: probe-снимок заменяет телеметрию слоёв вместо union — удалённые владельцем слои больше не остаются доступными в сессии |
| 1.96 | 2026-12-11 | Release 0.4.1: `tools/release.py patch` (ERR-01…ERR-05), тег `v0.4.1`, установщик пересобран и проверен установкой-запуском-удалением (заголовок «TorrAi 0.4.1») |
| 1.97 | 2026-12-11 | ERR-06 ✅: чекбокс allow_partial мастера импорта теперь работает во всех путях (файл/URL/фон) вместо хардкода True |
| 1.98 | 2026-12-11 | TEST-13 ✅: нодовый RPC проверен по не-loopback LAN-IP (probe+fetch мимо 127.0.0.1) |
| 1.99 | 2026-12-11 | ERR-07 ✅: удалены мёртвые настройки refresh_hz/trusted_peers/banned_peers; SettingsStore фильтрует неизвестные ключи вместо отката ко всем дефолтам |
| 2.00 | 2026-12-11 | ERR-08 ✅: удалены мёртвые ключи локализации dlg.refresh/set.min_suffix; тесты стерегут словарь от мёртвых ключей |
| 2.01 | 2026-12-11 | ERR-09 ✅: удалено мёртвое поле ChatParams.context_policy; _normalize_params фильтрует неизвестные ключи старого JSON сессий |
| 2.02 | 2026-12-11 | ERR-10 ✅: краш Qt6Core при выборе модели/вкладок — троттлинг update деталей, тост вместо модалки из таймера, защита lessThan/data, updates-off при заливке таблиц, контекст таймера тостов |
| 2.03 | 2026-12-11 | Release 0.4.2: `tools/release.py patch` (ERR-06…ERR-10, TEST-13), тег `v0.4.2`, установщик пересобран и проверен установкой-запуском-удалением (заголовок «TorrAi 0.4.2») |
| 2.04 | 2026-12-11 | ERR-11 ✅: настоящий виновник краша — голый layoutChanged каждые 200 мс; refresh модели переведён на reset/dataChanged по сигнатуре строк |
| 2.05 | 2026-12-11 | TEST-14 ✅: UI-smoke стрессово переключает модели и вкладку «Пиры» при живом таймере (регрессия ERR-11) |
| 2.06 | 2026-12-11 | ERR-12 ✅: VerificationVerdict.ok всегда bool; отложенные вердикты строятся именованно; чат не падает на setEnabled в замороженной сборке |
| 2.07 | 2026-12-11 | Release 0.4.3: `tools/release.py patch` (ERR-11, ERR-12, TEST-14), тег `v0.4.3`, установщик пересобран и проверен установкой-запуском-удалением (заголовок «TorrAi 0.4.3») |
| 2.08 | 2026-12-12 | OPS-14 ✅: Windows portable-сборка отдельным CI-job (артефакт + smoke-запуск замороженного exe) |
| 2.09 | 2026-12-12 | TEST-15 ✅: клик-стресс переключения моделей во smoke (QTest, путь пользователя) |
| 2.10 | 2026-12-13 | ERR-13 ✅: старт не падает на demo-bootstrap при превышенной квоте; add_demo переиспользует демо; старт предупреждает о сиротах кэша |
| 2.11 | 2026-12-13 | ERR-13 ✅ (UI): кнопка «Очистить кэш без записей» в настройках; корректное определение сирот по `models--<release>` (живые релизы не задеваются) |
| 2.12 | 2026-12-14 | DEMO-01 ✅: демо-режим удалён полностью (адаптер, настройки, релиз, медиа, фолбэки, API-поле); `inference_mode` по умолчанию `distributed`, легаси `"demo"` мигрирует; старые записи статистики фильтруются. CHAT-01 ✅: удаление последнего чата не создаёт новый — черновик сохраняется только при первом сообщении/явном «Новый чат» |
| 2.13 | 2026-12-17 | PUB-01 ✅: публичный каталог релизов в DHT (слоты BEP44 + сжатые чанки подписанного манифеста), сервисные search/import с проверкой подписи и пином ключа, UI «🌐 Каталог сети», предупреждение о внешнем адресе; unit/E2E/smoke зелёные |
| 2.14 | 2026-12-17 | PUB-02 ✅: PUB-01 проверен на реальном libtorrent DHT (3 loopback-сессии, publish→search→fetch); put честно возвращает False при `num_success=0`; слот каталога не публикуется без всех чанков |
| 2.15 | 2026-12-17 | ERR-14 ✅: закрытие диалогов с фоновым QThread больше не роняет процесс (keeper до `finished` + отмена воркеров + ожидание перед выходом); `LibtorrentDhtSession` сериализует put/get через `RLock` — поиск каталога не крадёт алерты публикации |
| 2.16 | 2026-12-18 | OPS-15 🟨: real-DHT публикация на Ubuntu больше не возвращает False на первом `num_success=0` — `put()` повторяет до дедлайна, тест использует таймауты для loopback; ждём зелёный CI |
| 2.17 | 2026-12-18 | OPS-15 ✅: найдена причина Ubuntu-провала — DOS-blocker libtorrent банил общий loopback-IP при повторах чаще 5 пакетов/с; `put()` повторяет раз в 2 с, real-DHT тест зелёный на Ubuntu и Windows (прогон `27b399d`), диагностика удалена |
| 2.18 | 2026-12-18 | Релиз 0.5.0: `tools/release.py minor` (публичный каталог PUB-01/02, удаление демо DEMO-01, ERR-14, CHAT-01, OPS-15), версии в `__version__`/installer синхронизированы, changelog нарезан `[0.5.0]` |
| 2.19 | 2026-12-19 | ERR-15 ✅: диалог публичного каталога больше не падает на повторном поиске после удаления C++ QThread-воркера (`RuntimeError: Internal C++ object already deleted`); stale-ссылка очищается, добавлена subprocess-регрессия |
| 2.20 | 2026-12-19 | PUB-04 ✅: публичный IP для DHT определяется автоматически (HTTPS, с fallback), в настройках добавлена кнопка «Определить»; ручной адрес приоритетен |
| 2.21 | 2026-12-20 | PUB-05 ✅: best-effort UPnP автопроброс TCP/UDP портов для публичного DHT; сборка portable/exe собирает нативные файлы libtorrent |
| 1.82 | 2026-12-10 | TEST-10 ✅: sparse-кусочек доказан для SmolLM2-360M и Qwen2.5-1.5B (кросс-процессно, текст совпал с локальным) |
| 1.83 | 2026-12-10 | TEST-11 ✅: лимит места работает и для локального файла (sparse); wizard/URL-воркеры прокидывают `allow_partial` |
