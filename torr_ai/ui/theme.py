from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QScrollArea, QSizePolicy, QWidget

from . import i18n

STYLESHEET = """
QMainWindow, QWidget { background: #1e1f22; color: #e6e6e6; font-family: 'Segoe UI', sans-serif; font-size: 12px; }
QToolBar { background: #2b2d31; border: 0; padding: 4px; spacing: 4px; }
QToolButton { background: #35373c; border: 1px solid #45474d; padding: 5px 9px; border-radius: 3px; color: #e6e6e6; }
QToolButton:hover { background: #45474d; }
QToolButton:disabled { color: #777; }
QTabWidget::pane { border: 1px solid #3a3c42; background: #25262a; }
QTabBar::tab { background: #2b2d31; color: #aaa; padding: 7px 14px; border: 1px solid #3a3c42; }
QTabBar::tab:selected { background: #3d6fb4; color: white; }
QTableView, QTreeWidget, QListWidget, QTableWidget { background: #25262a; alternate-background-color: #292a2f; gridline-color: #3a3c42; selection-background-color: #3d6fb4; border: 1px solid #3a3c42; }
QHeaderView::section { background: #2b2d31; color: #ccc; padding: 5px; border: 1px solid #3a3c42; }
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit, QTextEdit { background: #1b1c1f; border: 1px solid #45474d; border-radius: 3px; padding: 5px; color: #e6e6e6; }
QPushButton { background: #3d6fb4; border: 0; border-radius: 3px; padding: 6px 12px; color: white; }
QPushButton:hover { background: #4a80c9; }
QPushButton:disabled { background: #45474d; color: #888; }
QPushButton#danger { background: #a33c3c; }
QGroupBox { border: 1px solid #3a3c42; border-radius: 4px; margin-top: 10px; padding: 12px 8px 8px 8px; }
QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 8px; top: 0px; padding: 0 4px; color: #9bb7de; }
QStatusBar { background: #2b2d31; color: #bbb; }
QProgressBar { border: 1px solid #45474d; border-radius: 3px; text-align: center; background: #1b1c1f; }
QProgressBar::chunk { background: #3d6fb4; }
QLabel#bubble_user { background: #35517a; border-radius: 8px; padding: 8px; }
QLabel#bubble_ai { background: #33353b; border-radius: 8px; padding: 8px; }
QLabel#hint { color: #888; }
QLabel#good { color: #6cc06c; }
QLabel#bad { color: #e07a7a; }
QScrollArea { background: transparent; border: 0; }
QScrollBar:vertical { background: #25262a; width: 10px; margin: 0px; }
QScrollBar::handle:vertical { background: #4a4d55; border-radius: 5px; min-height: 24px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
QScrollBar:horizontal { background: #25262a; height: 10px; margin: 0px; }
QScrollBar::handle:horizontal { background: #4a4d55; border-radius: 5px; min-width: 24px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0px; }
"""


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
    target_w = min(width, max(560, geo.width() - margin * 2))
    target_h = min(height, max(360, geo.height() - margin * 2))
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
