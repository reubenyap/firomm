"""Firo desk colors shared by Qt stylesheets and custom-painted market data."""

from pathlib import Path
from string import Template

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QButtonGroup, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

_MARK = Path(__file__).with_name("firo-icon.svg")
_CHECK = Path(__file__).with_name("check.svg")
_CHEVRON = Path(__file__).with_name("chevron.svg")

# Dark by default. Keep quote directions separate from primary navigation.
_COLORS = {
    "base": ("#131315", "#F4F4F4"),
    "panel": ("#1E1E21", "#FFFFFF"),
    "input": ("#131315", "#FCFBFB"),
    "text": ("#F3F2F4", "#211D1E"),
    "muted": ("#BABAC2", "#625D60"),
    "heading": ("#E3E2E6", "#3D3939"),
    "line": ("#494950", "#D6D1D3"),
    "border": ("#747479", "#8B8488"),
    "button": ("#29292E", "#FFFFFF"),
    "hover": ("#3B3B41", "#F7F0F1"),
    "pressed": ("#47474E", "#EADFE2"),
    "selected": ("#51232D", "#F7F0F1"),
    "selected_line": ("#E76F84", "#9B1C2E"),
    "selected_text": ("#FFF1F4", "#7C1624"),
    "primary_line": ("#F08896", "#9B1C2E"),
    "focus": ("#98D8FF", "#1567A3"),
    "disabled": ("#222225", "#ECEAEB"),
    "disabled_text": ("#92929B", "#746E71"),
    "danger": ("#FFB19A", "#952C11"),
    "danger_fill": ("#47241E", "#FFF1ED"),
    "danger_line": ("#EE8463", "#BB492B"),
    "warning": ("#FFCD86", "#804305"),
    "warning_fill": ("#3C3022", "#FFF2DD"),
    "paper": ("#A4D2FF", "#174F87"),
    "paper_fill": ("#192F48", "#E8F3FF"),
    "buy": ("#7AE3CF", "#006853"),
    "sell": ("#FF98AB", "#A82745"),
    "bid_fill": ("#20443F", "#DAF3EB"),
    "ask_fill": ("#482E3B", "#FBE5EB"),
    "table": ("#19191C", "#FFFFFF"),
    "alternate": ("#202024", "#F8F7F7"),
    "head": ("#2C2C31", "#EFECED"),
}


def light_theme(widget):
    while widget.parentWidget() is not None:
        widget = widget.parentWidget()
    return bool(widget.property("lightTheme"))


def color(widget, role):
    return QColor(_COLORS[role][light_theme(widget)])


def number_font(widget):
    font = QFont(widget.font())
    font.setFeature(QFont.Tag("tnum"), 1)
    return font


def restyle(widget):
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


_QSS = Template("""
QMainWindow, QDialog, QMessageBox { background: $base; }
QWidget { color: $text; font-size: 13px; }
QFrame#card, QFrame#setup { background: $panel; border-radius: 10px; }
QFrame#setup { border: 1px solid $line; }
QLabel#buy { color: $buy; font-weight: 600; }
QLabel#sell { color: $sell; font-weight: 600; }
QLabel#title { font-size: 20px; font-weight: 700; }
QLabel#value { font-size: 18px; font-weight: 600; }
QLabel#value[change="gain"] { color: $buy; }
QLabel#value[change="loss"] { color: $sell; }
QLabel#muted { color: $muted; }
QLabel#subhead { color: $heading; font-weight: 600; }
QLabel#state { background: $head; color: $heading; padding: 5px 9px; border-radius: 5px; font-weight: 600; }
QLabel#warning { color: $warning; background: $warning_fill; border-radius: 6px; padding: 7px; }
QLabel#subhead[alert="true"] { color: $warning; }
QPushButton, QLineEdit, QComboBox, QRadioButton {
    background: $button; border: 1px solid $border; border-radius: 6px; padding: 7px 10px;
}
QPushButton { font-weight: 600; border-color: $line; }
QPushButton:hover, QRadioButton:hover { background: $hover; border-color: $border; }
QPushButton:pressed { background: $pressed; }
QRadioButton { spacing: 10px; padding: 4px 7px; }
QRadioButton::indicator {
    width: 12px; height: 12px; border: 1px solid $border; border-radius: 7px; background: $input;
}
QRadioButton::indicator:checked { background: $selected_line; border-color: $selected_text; }
QCheckBox { spacing: 7px; }
QCheckBox::indicator {
    width: 16px; height: 16px; background: $input; border: 1px solid $border; border-radius: 4px;
}
QCheckBox::indicator:checked {
    background: #9B1C2E; border-color: $primary_line; image: url("$check_icon");
}
QCheckBox::indicator:focus, QCheckBox::indicator:hover { border-color: $focus; }
QCheckBox::indicator:disabled { background: $disabled; border-color: $line; }
QCheckBox::indicator:disabled:checked { background: #766D70; }
QComboBox { padding-right: 26px; }
QComboBox::drop-down { width: 25px; border: none; }
QComboBox::down-arrow { image: url("$chevron_icon"); width: 12px; height: 8px; }
QPushButton:checked, QRadioButton:checked {
    background: $selected; border-color: $selected_line; color: $selected_text;
}
QPushButton#primary { background: #9B1C2E; color: white; border-color: $primary_line; }
QPushButton#primary:hover { background: #BA2A45; }
QPushButton#primary:pressed { background: #7C1624; }
QPushButton#danger { background: $danger_fill; color: $danger; border-color: $danger_line; }
QPushButton#danger:hover { background: #923119; color: white; }
QPushButton#danger:pressed { background: #713122; color: white; }
QPushButton:disabled, QPushButton#primary:disabled, QPushButton#danger:disabled {
    background: $disabled; color: $disabled_text; border-color: $line;
}
QPushButton#realMode, QPushButton#paperMode { background: $input; color: $muted; }
QPushButton#realMode { border-top-right-radius: 0; border-bottom-right-radius: 0; }
QPushButton#paperMode { border-top-left-radius: 0; border-bottom-left-radius: 0; }
QPushButton#realMode:checked { background: $warning_fill; color: $warning; border-color: $warning; }
QPushButton#paperMode:checked { background: $paper_fill; color: $paper; border-color: $paper; }
QPushButton#realMode:disabled, QPushButton#paperMode:disabled { color: $disabled_text; background: $disabled; }
QPushButton#realMode:hover:!checked, QPushButton#paperMode:hover:!checked { background: $hover; color: $text; }
QPushButton#step, QLabel#step { border: 0; border-radius: 0; border-bottom: 3px solid transparent;
    background: transparent; color: $muted; font-weight: 600; padding: 5px 10px; }
QPushButton#step:hover { background: $hover; }
QPushButton#step[current="true"], QLabel#step[current="true"] { color: $text; border-bottom-color: $selected_line; }
QPushButton#step:focus { border-bottom-color: $focus; }
QPushButton#realMode:focus, QPushButton#paperMode:focus { border-color: $focus; }
QComboBox QAbstractItemView, QLineEdit, QTextEdit, QPlainTextEdit {
    background: $input; selection-background-color: #B54359; selection-color: white;
}
QLineEdit[invalid="true"] { border-color: $danger_line; background: $danger_fill; }
QFileDialog QAbstractItemView { background: $panel; selection-background-color: #B54359; selection-color: white; }
QTextEdit, QPlainTextEdit { padding: 6px; border: 1px solid $border; border-radius: 6px; }
QScrollArea, QScrollArea > QWidget > QWidget { border: 0; background: transparent; }
QTabWidget::pane { border: 0; background: $table; }
QTabBar::tab { color: $muted; padding: 10px; border-bottom: 2px solid $line; }
QTabBar::tab:hover { background: $hover; }
QTabBar::tab:selected { background: $selected; color: $selected_text; border-bottom-color: $selected_line; }
QTableWidget { background: $table; alternate-background-color: $alternate; border: 0;
    selection-background-color: #B54359; selection-color: white; }
QHeaderView, QHeaderView::section { background: $head; border: 0; color: $heading; }
QHeaderView::section { padding: 6px; }
QTableWidget::item { padding: 0 5px; }
QScrollBar { background: $table; }
QScrollBar:vertical { width: 10px; }
QScrollBar:horizontal { height: 10px; }
QScrollBar::handle { background: $border; border-radius: 4px; min-width: 16px; min-height: 16px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: none; }
QToolTip { background: $button; color: $text; border: 1px solid $border; }
QAbstractButton:focus, QPushButton#primary:focus, QPushButton#danger:focus, QComboBox:focus,
QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QTabBar::tab:focus { border: 1px solid $focus; }
QLineEdit:read-only { background: $disabled; color: $disabled_text; border-color: $line; }
""")


def stylesheet(light=False):
    return _QSS.substitute(
        {role: values[light] for role, values in _COLORS.items()},
        check_icon=_CHECK.as_posix(),
        chevron_icon=_CHEVRON.as_posix(),
    )


def icons_ready():
    """Check the bundled artwork and the SVG image plugin used by the stylesheet."""
    return all(not QPixmap(str(icon)).isNull() for icon in (_MARK, _CHECK, _CHEVRON))


def set_theme(root, light):
    """Repaint the entire desk, including whichever trading page is currently hidden."""
    root.setProperty("lightTheme", light)
    root.setStyleSheet(stylesheet(light))
    for header in root.findChildren(DeskHeader):
        header.refresh_icons()


def _icon(svg):
    # QSvgRenderer also works in a frozen build without Qt's SVG image plugin.
    renderer = QSvgRenderer(svg)
    pixmap = QPixmap(96, 96)
    pixmap.fill(Qt.transparent)
    with QPainter(pixmap) as painter:
        renderer.render(painter)
    return QIcon(pixmap)


def _glyph(path, ink):
    return _icon(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        f'<path d="{path}" fill="none" stroke="{ink.name()}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'.encode()
    )


class DeskHeader(QWidget):
    """The same navigation and emergency action positions in both trading modes."""

    def __init__(self, exchange, switch, active, stop, *, real):
        super().__init__()
        self.stop = stop
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self.logo = _icon(str(_MARK))
        mark = QLabel()
        mark.setPixmap(self.logo.pixmap(QSize(28, 28), 2.0))
        layout.addWidget(mark)
        layout.addSpacing(4)
        name = QLabel("FiroMM")
        name.setObjectName("title")
        pair = QLabel("FIRO / USDT")
        pair.setObjectName("muted")
        identity = QVBoxLayout()
        identity.setSpacing(0)
        identity.addWidget(name)
        identity.addWidget(pair)
        layout.addLayout(identity)
        layout.addWidget(exchange)
        modes = QHBoxLayout()
        modes.setSpacing(0)
        paper_button, real_button = (switch, active) if real else (active, switch)
        real_button.setObjectName("realMode")
        paper_button.setObjectName("paperMode")
        # Keep the current mode selected even if a guarded switch is refused.
        self.modes = QButtonGroup(self)
        self.modes.addButton(active)
        active.setCheckable(True)
        active.setChecked(True)
        active.setFocusPolicy(Qt.NoFocus)
        for item in (real_button, paper_button):
            item.setAutoDefault(False)
            modes.addWidget(item)
        layout.addLayout(modes)
        self.tools = QHBoxLayout()
        self.tools.setSpacing(8)
        layout.addLayout(self.tools, 1)
        self.toggle = QPushButton()
        self.toggle.setAutoDefault(False)
        self.toggle.clicked.connect(lambda: set_theme(self.window(), not light_theme(self)))
        layout.addWidget(self.toggle)
        layout.addWidget(self.stop)
        self.refresh_icons()

    def refresh_icons(self):
        light = light_theme(self)
        name = "Use dark theme" if light else "Use light theme"
        self.toggle.setAccessibleName(name)
        self.toggle.setToolTip(name)
        moon = "M21 13A9 9 0 1 1 11 3 7 7 0 0 0 21 13Z"
        sun = "M17 12a5 5 0 1 1-10 0 5 5 0 0 1 10 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1"
        self.toggle.setIcon(_glyph(moon if light else sun, color(self, "text")))
        self.stop.setIcon(_glyph("M8 2h8l6 6v8l-6 6H8l-6-6V8zM9 9h6v6H9z", color(self, "danger")))
