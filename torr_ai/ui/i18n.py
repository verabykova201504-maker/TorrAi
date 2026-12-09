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
