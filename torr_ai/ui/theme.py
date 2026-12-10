from __future__ import annotations

from string import Template

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QScrollArea, QSizePolicy, QWidget

from . import i18n

THEMES = ("dark", "light", "system")

_PALETTES: dict[str, dict[str, str]] = {
    "dark": {
        "bg": "#1e1f22", "text": "#e6e6e6", "toolbar": "#2b2d31",
        "btn": "#35373c", "btn_hover": "#45474d", "border": "#45474d",
        "disabled": "#777", "pane": "#25262a", "pane_border": "#3a3c42",
        "tab": "#2b2d31", "tab_text": "#aaa", "accent": "#3d6fb4",
        "accent_hover": "#4a80c9", "accent_text": "white",
        "table_alt": "#292a2f", "selection": "#3d6fb4", "header_text": "#ccc",
        "input_bg": "#1b1c1f", "btn_disabled_bg": "#45474d", "btn_disabled_text": "#888",
        "danger": "#a33c3c", "group_title": "#9bb7de", "statusbar": "#2b2d31",
        "statusbar_text": "#bbb", "progress_bg": "#1b1c1f", "progress_border": "#45474d",
        "bubble_user": "#35517a", "bubble_ai": "#33353b", "hint": "#888",
        "good": "#6cc06c", "bad": "#e07a7a", "scroll_track": "#25262a",
        "scroll_thumb": "#45474d", "scroll_bg": "#1b1c1f",
    },
    "light": {
        "bg": "#eef0f3", "text": "#1c1e22", "toolbar": "#dde2ea",
        "btn": "#ffffff", "btn_hover": "#e8edf3", "border": "#b9c1cf",
        "disabled": "#9aa3b2", "pane": "#ffffff", "pane_border": "#ccd3de",
        "tab": "#e2e7ee", "tab_text": "#4a5261", "accent": "#2f6fb2",
        "accent_hover": "#3d82c4", "accent_text": "white",
        "table_alt": "#f0f3f7", "selection": "#bcd7f8", "header_text": "#333a44",
        "input_bg": "#ffffff", "btn_disabled_bg": "#dde2ea", "btn_disabled_text": "#8a94a3",
        "danger": "#b03a3a", "group_title": "#24507e", "statusbar": "#dde2ea",
        "statusbar_text": "#333a44", "progress_bg": "#dde2ea", "progress_border": "#b9c1cf",
        "bubble_user": "#cfe4fb", "bubble_ai": "#e8edf3", "hint": "#68707d",
        "good": "#1e7d32", "bad": "#b3261e", "scroll_track": "#e2e7ee",
        "scroll_thumb": "#aeb9c9", "scroll_bg": "#dde2ea",
    },
}

_TEMPLATE = Template("""
QMainWindow, QWidget { background: $bg; color: $text; font-family: 'Segoe UI', sans-serif; font-size: $font_size; }
QPushButton:focus, QToolButton:focus, QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QAbstractItemView:focus { border: 1px solid $accent; }
QToolBar { background: $toolbar; border: 0; padding: 4px; spacing: 4px; }
QToolButton { background: $btn; border: 1px solid $border; padding: 5px 9px; border-radius: 3px; color: $text; }
QToolButton:hover { background: $btn_hover; }
QToolButton:disabled { color: $disabled; }
QTabWidget::pane { border: 1px solid $pane_border; background: $pane; }
QTabBar::tab { background: $tab; color: $tab_text; padding: 7px 14px; border: 1px solid $pane_border; }
QTabBar::tab:selected { background: $accent; color: $accent_text; }
QTableView, QTreeWidget, QListWidget, QTableWidget { background: $pane; alternate-background-color: $table_alt; gridline-color: $pane_border; selection-background-color: $selection; border: 1px solid $pane_border; }
QHeaderView::section { background: $toolbar; color: $header_text; padding: 5px; border: 1px solid $pane_border; }
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit, QTextEdit { background: $input_bg; border: 1px solid $border; border-radius: 3px; padding: 5px; color: $text; }
QPushButton { background: $accent; border: 0; border-radius: 3px; padding: 6px 12px; color: $accent_text; }
QPushButton:hover { background: $accent_hover; }
QPushButton:disabled { background: $btn_disabled_bg; color: $btn_disabled_text; }
QPushButton#danger { background: $danger; }
QGroupBox { border: 1px solid $pane_border; border-radius: 4px; margin-top: 10px; padding: 12px 8px 8px 8px; }
QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 8px; top: 0px; padding: 0 4px; color: $group_title; }
QStatusBar { background: $statusbar; color: $statusbar_text; }
QProgressBar { border: 1px solid $progress_border; border-radius: 3px; text-align: center; background: $progress_bg; }
QProgressBar::chunk { background: $accent; }
QLabel#bubble_user { background: $bubble_user; border-radius: 8px; padding: 8px; }
QLabel#bubble_ai { background: $bubble_ai; border-radius: 8px; padding: 8px; }
QLabel#hint { color: $hint; }
QLabel#good { color: $good; }
QLabel#bad { color: $bad; }
QScrollArea { background: transparent; border: 0; }
QScrollBar:vertical { background: $scroll_track; width: 10px; margin: 0px; }
QScrollBar::handle:vertical { background: $scroll_thumb; border-radius: 5px; min-height: 24px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
QScrollBar:horizontal { background: $scroll_track; height: 10px; margin: 0px; }
QScrollBar::handle:horizontal { background: $scroll_thumb; border-radius: 5px; min-width: 24px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0px; }
""")


def resolve_theme(theme: str | None, system_is_light: bool | None = None) -> str:
    """UI-10: dark/light/system → конкретная палитра."""
    normalized = str(theme or "dark").strip().lower()
    if normalized == "system":
        return "light" if system_is_light else "dark"
    return normalized if normalized in _PALETTES else "dark"


def _system_is_light() -> bool:
    app = QApplication.instance()
    if app is None:
        return False
    return app.palette().color(QPalette.ColorRole.Window).lightness() >= 128


def stylesheet(theme: str = "dark", font_scale: float = 1.0) -> str:
    """UI-10/UI-09: stylesheet конкретной (или системной) темы с масштабом шрифта."""
    resolved = resolve_theme(theme, _system_is_light() if str(theme or "").lower() == "system" else None)
    scale = min(2.0, max(0.5, float(font_scale or 1.0)))
    font_px = 12.0 * scale
    font_size = f"{font_px:.0f}px" if font_px == int(font_px) else f"{font_px:.1f}px"
    return _TEMPLATE.substitute(_PALETTES[resolved], font_size=font_size)


STYLESHEET = stylesheet("dark")


def apply_theme(theme: str | None, font_scale: float = 1.0) -> str:
    """UI-10/UI-09: применить тему и масштаб шрифта ко всему приложению."""
    resolved = resolve_theme(theme, _system_is_light() if str(theme or "").lower() == "system" else None)
    app = QApplication.instance()
    if app is not None:
        app.setStyleSheet(stylesheet(resolved, font_scale))
    return resolved


def set_accessible(widget, name_key: str, desc_key: str | None = None) -> None:
    """UI-09: accessibleName/Description из словаря i18n."""
    widget.setAccessibleName(i18n.t(name_key))
    if desc_key:
        widget.setAccessibleDescription(i18n.t(desc_key))


def make_scroll_area(widget: QWidget) -> QScrollArea:
    """Обёртка с прокруткой для любого блока интерфейса."""
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    area.setWidget(widget)
    return area


def expanding(widget: QWidget) -> QWidget:
    """Позволить виджету занимать всё доступное место."""
    widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    return widget


def fit_to_screen(widget: QWidget, width: int, height: int, *, margin: int = 20) -> None:
    """Не давать окну вылезать за экран, сохраняя желаемые пропорции."""
    app = QApplication.instance()
    screen = app.primaryScreen() if app is not None else None
    if screen is None:
        widget.resize(width, height)
        return
    geo = screen.availableGeometry()
    target_w = min(width, max(520, geo.width() - margin * 2))
    target_h = min(height, max(340, geo.height() - margin * 2))
    widget.resize(target_w, target_h)


def human_size(value: float) -> str:
    # UI-01: единицы следуют текущему языку интерфейса.
    units = i18n.t("size.units").split(",")
    number = float(value or 0)
    for index, unit in enumerate(units):
        if abs(number) < 1024:
            return f"{int(number)} {unit}" if index == 0 else f"{number:.1f} {unit}"
        number /= 1024
    last = "PB" if i18n.language() == "en" else "ПБ"
    return f"{number:.1f} {last}"


def human_speed(value: float) -> str:
    suffix = "/s" if i18n.language() == "en" else "/с"
    return f"{human_size(value)}{suffix}" if value else "—"


def human_time(seconds: float) -> str:
    if seconds is None or seconds < 0:
        return "—"
    seconds = int(seconds)
    if seconds < 60:
        return i18n.t("time.sec", n=seconds)
    if seconds < 3600:
        return f"{i18n.t('time.min', n=seconds // 60)} {i18n.t('time.sec', n=seconds % 60)}"
    return f"{i18n.t('time.hour', n=seconds // 3600)} {i18n.t('time.min', n=(seconds % 3600) // 60)}"
