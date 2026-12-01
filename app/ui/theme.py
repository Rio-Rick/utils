"""Colour tokens, the Qt style sheet and the theme manager.

The look is generated from a handful of tokens (dark / light, accent colour, density, font)
taken from the ``ui`` configuration, so a theme change is a style sheet swap at run time.
"""

from __future__ import annotations

import atexit
import itertools
import logging
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from string import Template

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication

from app.core.config_manager import ConfigManager

log = logging.getLogger(__name__)

THEME_KEYS = frozenset({"theme", "accent_color", "font.family", "font.size", "layout", "animations"})


# --------------------------------------------------------------------------- colour helpers
def _rgb(color: str) -> tuple[int, int, int]:
    value = QColor(color)
    return value.red(), value.green(), value.blue()


def mix(first: str, second: str, amount: float) -> str:
    """``first`` blended towards ``second`` (``amount`` 0..1) as ``#rrggbb``."""
    a, b = _rgb(first), _rgb(second)
    return "#{:02x}{:02x}{:02x}".format(*(round(x + (y - x) * amount) for x, y in zip(a, b, strict=True)))


def rgba(color: str, alpha: float) -> str:
    """``#rrggbb`` + opacity as a style sheet ``rgba()`` value."""
    r, g, b = _rgb(color)
    return f"rgba({r}, {g}, {b}, {alpha:.2f})"


def luminance(color: str) -> float:
    """Relative luminance 0..1 (WCAG)."""
    def channel(value: int) -> float:
        v = value / 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = _rgb(color)
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def readable_on(color: str) -> str:
    """Black or white, whichever is easier to read on ``color``."""
    return "#0b0d12" if luminance(color) > 0.38 else "#ffffff"


# --------------------------------------------------------------------------- tokens
@dataclass(frozen=True, slots=True)
class Palette:
    """The colours of one theme."""

    dark: bool
    background: str
    surface: str
    raised: str
    input: str
    sidebar: str
    border: str
    border_strong: str
    text: str
    muted: str
    faint: str
    accent: str
    accent_hover: str
    accent_pressed: str
    accent_text: str
    success: str
    warning: str
    danger: str

    def soft(self, color: str | None = None, alpha: float | None = None) -> str:
        """A translucent tint of ``color`` (the accent by default) for selections and badges."""
        return rgba(color or self.accent, alpha if alpha is not None else (0.20 if self.dark else 0.14))


@dataclass(frozen=True, slots=True)
class Metrics:
    """Sizes that change with the layout density."""

    control: int
    radius: int
    pad: int
    gap: int
    row: int


COMFORTABLE = Metrics(control=34, radius=8, pad=12, gap=12, row=34)
COMPACT = Metrics(control=28, radius=6, pad=8, gap=8, row=28)


def build_palette(dark: bool, accent: str) -> Palette:
    """Palette for ``dark`` / light with ``accent`` as highlight colour."""
    accent = accent if QColor(accent).isValid() else "#6c8cff"
    if dark:
        base = {
            "background": "#0f1115", "surface": "#161a21", "raised": "#1c212a", "input": "#12161c",
            "sidebar": "#12151b", "border": "#262c37", "border_strong": "#363e4d",
            "text": "#e7eaf0", "muted": "#9099a8", "faint": "#5d6676",
            "success": "#3fb97c", "warning": "#e5a63b", "danger": "#ef5b5b",
        }
        hover, pressed = mix(accent, "#ffffff", 0.16), mix(accent, "#000000", 0.18)
    else:
        base = {
            "background": "#f5f6f8", "surface": "#ffffff", "raised": "#eef0f4", "input": "#ffffff",
            "sidebar": "#eceef2", "border": "#dde1e8", "border_strong": "#c4cad5",
            "text": "#1b2130", "muted": "#626c7e", "faint": "#9aa3b2",
            "success": "#16905a", "warning": "#a9690c", "danger": "#d03a3a",
        }
        hover, pressed = mix(accent, "#000000", 0.12), mix(accent, "#000000", 0.26)
    return Palette(
        dark=dark, accent=accent, accent_hover=hover, accent_pressed=pressed, accent_text=readable_on(accent), **base
    )


# --------------------------------------------------------------------------- style sheet
_QSS = Template(
    """
* { outline: 0; }
QMainWindow, QDialog { background: $background; }
QWidget { color: $text; selection-background-color: $accent; selection-color: $accent_text; }
QWidget#Page { background: $background; }
QScrollArea { background: transparent; border: none; }
QScrollArea > QWidget > QWidget { background: transparent; }
QLabel { background: transparent; }
QLabel[role="title"] { font-size: ${title_pt}pt; font-weight: 600; }
QLabel[role="heading"] { font-size: ${heading_pt}pt; font-weight: 600; }
QLabel[role="section"] { font-size: ${small_pt}pt; font-weight: 600; color: $muted; }
QLabel[role="muted"] { color: $muted; }
QLabel[role="caption"] { color: $muted; font-size: ${small_pt}pt; }
QLabel[role="error"] { color: $danger; font-size: ${small_pt}pt; }
QLabel[role="badge"] { background: $raised; border-radius: 9px; padding: 1px 8px; color: $muted; font-size: ${small_pt}pt; }
QLabel[role="badge-ok"] { background: ${success_soft}; border-radius: 9px; padding: 1px 8px; color: $success; font-size: ${small_pt}pt; }
QLabel[role="badge-warn"] { background: ${warning_soft}; border-radius: 9px; padding: 1px 8px; color: $warning; font-size: ${small_pt}pt; }
QLabel[role="badge-bad"] { background: ${danger_soft}; border-radius: 9px; padding: 1px 8px; color: $danger; font-size: ${small_pt}pt; }

QFrame[card="true"] { background: $surface; border: 1px solid $border; border-radius: ${radius_lg}px; }
QFrame[card="flat"] { background: $surface; border: none; border-radius: ${radius_lg}px; }
QFrame[banner="warn"] { background: ${warning_soft}; border: 1px solid ${warning_edge}; border-radius: ${radius}px; }
QFrame[banner="bad"] { background: ${danger_soft}; border: 1px solid ${danger_edge}; border-radius: ${radius}px; }
QFrame[banner="info"] { background: ${accent_soft}; border: 1px solid ${accent_edge}; border-radius: ${radius}px; }
QFrame#Sidebar { background: $sidebar; border: none; border-right: 1px solid $border; }
QFrame[separator="true"] { background: $border; border: none; max-height: 1px; min-height: 1px; }
QFrame#DropArea { background: transparent; border: 1.5px dashed $border_strong; border-radius: ${radius_lg}px; }
QFrame#DropArea:hover { border-color: $accent_edge; }
QFrame#DropArea[dragging="true"] { background: ${accent_soft}; border-color: $accent; }
QFrame#Toast { background: $surface; border: 1px solid $border_strong; border-radius: ${radius}px; }
QFrame#Palette { background: $surface; border: 1px solid $border_strong; border-radius: ${radius_lg}px; }

QPushButton { background: $raised; border: 1px solid $border; border-radius: ${radius}px; padding: 0 ${pad}px; min-height: ${control}px; }
QPushButton:hover { border-color: $border_strong; background: $hover; }
QPushButton:pressed { background: $border; }
QPushButton:disabled { color: $faint; background: transparent; border-color: $border; }
QPushButton:focus { border-color: $accent; }
QPushButton[variant="primary"] { background: $accent; color: $accent_text; border-color: $accent; font-weight: 600; }
QPushButton[variant="primary"]:hover { background: $accent_hover; border-color: $accent_hover; }
QPushButton[variant="primary"]:pressed { background: $accent_pressed; }
QPushButton[variant="primary"]:disabled { background: ${accent_soft}; color: $faint; border-color: transparent; }
QPushButton[variant="tile"] { background: $raised; border-color: $border; border-radius: ${radius_lg}px; padding: 0 ${pad}px; min-height: ${tile_h}px; font-weight: 500; text-align: left; }
QPushButton[variant="tile"]:hover { background: $hover; border-color: $accent_edge; }
QPushButton[variant="tile"]:pressed { background: ${accent_soft}; border-color: $accent; }
QPushButton[variant="ghost"] { background: transparent; border-color: transparent; }
QPushButton[variant="ghost"]:hover { background: $raised; border-color: transparent; }
QPushButton[variant="danger"] { color: $danger; }
QPushButton[variant="danger"]:hover { background: ${danger_soft}; border-color: ${danger_edge}; }
QPushButton[nav="true"] { text-align: left; background: transparent; border: none; padding: 0 ${pad}px; min-height: ${nav_h}px; color: $muted; }
QPushButton[nav="true"]:hover { background: $raised; color: $text; }
QPushButton[nav="true"]:checked { background: ${accent_soft}; color: $text; font-weight: 600; }
QPushButton[nav="true"][compact="true"] { padding: 0; text-align: center; }
QPushButton[link="true"] { background: transparent; border: none; color: $accent; padding: 0 4px; min-height: 0; text-align: left; }
QPushButton[link="true"]:hover { text-decoration: underline; }
QToolButton { background: transparent; border: 1px solid transparent; border-radius: ${radius}px; padding: 5px; }
QToolButton:hover { background: $raised; }
QToolButton:checked { background: ${accent_soft}; }
QToolButton:disabled { color: $faint; }
QToolButton[segment="true"] { padding: 4px 10px; border-radius: ${radius}px; color: $muted; }
QToolButton[segment="true"]:checked { background: $raised; color: $text; border-color: $border; }

QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QComboBox, QKeySequenceEdit, QDateTimeEdit {
    background: $input; border: 1px solid $border; border-radius: ${radius}px; padding: 0 ${pad_s}px; min-height: ${field}px; }
QPlainTextEdit, QTextEdit { padding: 6px ${pad_s}px; }
QLineEdit:hover, QSpinBox:hover, QDoubleSpinBox:hover, QComboBox:hover, QPlainTextEdit:hover { border-color: $border_strong; }
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QKeySequenceEdit:focus { border-color: $accent; }
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled, QPlainTextEdit:disabled { color: $faint; background: transparent; }
QLineEdit[invalid="true"], QPlainTextEdit[invalid="true"], QSpinBox[invalid="true"] { border-color: $danger; }
QComboBox { padding-right: 26px; }
QComboBox::drop-down { width: 24px; border: none; background: transparent; }
QComboBox::down-arrow { image: url($arrow_down); width: 12px; height: 12px; }
QComboBox QAbstractItemView { background: $surface; border: 1px solid $border_strong; border-radius: ${radius}px; padding: 4px; selection-background-color: ${accent_soft}; selection-color: $text; outline: 0; }
QSpinBox, QDoubleSpinBox { padding-right: 22px; }
QSpinBox::up-button, QDoubleSpinBox::up-button { subcontrol-origin: border; subcontrol-position: top right; width: 18px; border: none; background: transparent; }
QSpinBox::down-button, QDoubleSpinBox::down-button { subcontrol-origin: border; subcontrol-position: bottom right; width: 18px; border: none; background: transparent; }
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow { image: url($arrow_up); width: 9px; height: 9px; }
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow { image: url($arrow_down); width: 9px; height: 9px; }

QCheckBox, QRadioButton { spacing: 8px; background: transparent; }
QCheckBox::indicator, QRadioButton::indicator { width: 16px; height: 16px; border: 1px solid $border_strong; background: $input; }
QCheckBox::indicator { border-radius: 4px; }
QRadioButton::indicator { border-radius: 9px; }
QCheckBox::indicator:hover, QRadioButton::indicator:hover { border-color: $accent; }
QCheckBox::indicator:checked { background: $accent; border-color: $accent; image: url($check); }
QRadioButton::indicator:checked { background: $accent; border-color: $accent; image: url($radio); }
QCheckBox::indicator:disabled, QRadioButton::indicator:disabled { background: transparent; border-color: $border; }

QSlider::groove:horizontal { height: 4px; background: $border_strong; border-radius: 2px; }
QSlider::sub-page:horizontal { background: $accent; border-radius: 2px; }
QSlider::handle:horizontal { width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; background: $accent; }
QProgressBar { background: $raised; border: none; border-radius: 3px; min-height: 6px; max-height: 6px; text-align: center; color: transparent; }
QProgressBar::chunk { background: $accent; border-radius: 3px; }
QProgressBar[state="done"]::chunk { background: $success; }
QProgressBar[state="failed"]::chunk { background: $danger; }
QProgressBar[state="paused"]::chunk { background: $warning; }

QScrollBar:vertical { width: 12px; background: transparent; margin: 2px; }
QScrollBar::handle:vertical { background: $border_strong; border-radius: 4px; min-height: 36px; margin: 0 2px; }
QScrollBar::handle:vertical:hover { background: $faint; }
QScrollBar:horizontal { height: 12px; background: transparent; margin: 2px; }
QScrollBar::handle:horizontal { background: $border_strong; border-radius: 4px; min-width: 36px; margin: 2px 0; }
QScrollBar::handle:horizontal:hover { background: $faint; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: none; }

QTableView, QTreeView, QListView, QListWidget { background: $surface; alternate-background-color: $surface; border: 1px solid $border; border-radius: ${radius}px; gridline-color: transparent; selection-background-color: ${accent_soft}; selection-color: $text; }
QListWidget[plain="true"], QListView[plain="true"] { background: transparent; border: none; }
QTableView::item, QListView::item, QTreeView::item { padding: 2px 6px; border: none; }
QTableView::item:selected, QListView::item:selected, QTreeView::item:selected { background: ${accent_soft}; color: $text; }
QTableView::item:hover, QListView::item:hover { background: ${hover_soft}; }
QHeaderView { background: transparent; }
QHeaderView::section { background: $surface; color: $muted; border: none; border-bottom: 1px solid $border; padding: 6px 8px; font-weight: 600; }
QTableCornerButton::section { background: $surface; border: none; }

QMenu { background: $surface; border: 1px solid $border_strong; border-radius: ${radius}px; padding: 6px; }
QMenu::item { padding: 6px 26px 6px 12px; border-radius: 6px; }
QMenu::item:selected { background: ${accent_soft}; }
QMenu::item:disabled { color: $faint; }
QMenu::separator { height: 1px; background: $border; margin: 6px 8px; }
QToolTip { background: $surface; color: $text; border: 1px solid $border_strong; border-radius: 6px; padding: 4px 8px; }

QTabWidget::pane { border: none; }
QTabBar::tab { background: transparent; color: $muted; padding: 8px 14px; border-bottom: 2px solid transparent; }
QTabBar::tab:selected { color: $text; border-bottom-color: $accent; }
QTabBar::tab:hover { color: $text; }
QGroupBox { border: 1px solid $border; border-radius: ${radius}px; margin-top: 14px; padding: 14px 10px 8px 10px; }
QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 4px; color: $muted; }
QSplitter::handle { background: transparent; }
QSplitter::handle:horizontal { width: 8px; }
QSplitter::handle:vertical { height: 8px; }
QStatusBar { background: $sidebar; color: $muted; border-top: 1px solid $border; }
QStatusBar::item { border: none; }
QDockWidget { border: none; }
QDialogButtonBox QPushButton { min-width: 84px; }
QMessageBox { background: $background; }
"""
)


def _stylesheet(p: Palette, m: Metrics, base_pt: float, assets: dict[str, str]) -> str:
    tokens = {
        **{name: getattr(p, name) for name in Palette.__slots__ if name != "dark"},
        "hover": mix(p.raised, p.text, 0.06),
        "hover_soft": rgba(p.text, 0.05),
        "accent_soft": p.soft(),
        "accent_edge": p.soft(alpha=0.45),
        "success_soft": p.soft(p.success, 0.16),
        "warning_soft": p.soft(p.warning, 0.14),
        "warning_edge": p.soft(p.warning, 0.4),
        "danger_soft": p.soft(p.danger, 0.14),
        "danger_edge": p.soft(p.danger, 0.4),
        "radius": m.radius,
        "radius_lg": m.radius + 4,
        "pad": m.pad,
        "pad_s": max(6, m.pad - 3),
        "control": m.control,
        "tile_h": m.control + 12,
        "field": m.control - 2,
        "nav_h": m.control + 2,
        "title_pt": round(base_pt + 7, 1),
        "heading_pt": round(base_pt + 2, 1),
        "small_pt": round(max(7.0, base_pt - 1.5), 1),
        **assets,
    }
    return _QSS.substitute(tokens)


def _qt_palette(p: Palette) -> QPalette:
    pal = QPalette()
    roles = {
        QPalette.ColorRole.Window: p.background, QPalette.ColorRole.WindowText: p.text,
        QPalette.ColorRole.Base: p.input, QPalette.ColorRole.AlternateBase: p.surface,
        QPalette.ColorRole.Text: p.text, QPalette.ColorRole.Button: p.raised,
        QPalette.ColorRole.ButtonText: p.text, QPalette.ColorRole.ToolTipBase: p.surface,
        QPalette.ColorRole.ToolTipText: p.text, QPalette.ColorRole.Highlight: p.accent,
        QPalette.ColorRole.HighlightedText: p.accent_text, QPalette.ColorRole.PlaceholderText: p.faint,
        QPalette.ColorRole.Link: p.accent, QPalette.ColorRole.BrightText: "#ffffff",
        QPalette.ColorRole.Mid: p.border, QPalette.ColorRole.Dark: p.border_strong,
    }
    for role, color in roles.items():
        pal.setColor(role, QColor(color))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
        pal.setColor(QPalette.ColorGroup.Disabled, role, QColor(p.faint))
    return pal


_ASSET_SVG = {
    "check": '<path d="M3.5 8.5l3 3 6-7" fill="none" stroke="{accent_text}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
    "radio": '<circle cx="8" cy="8" r="3" fill="{accent_text}"/>',
    "arrow_down": '<path d="M3.5 6l4.5 4.5L12.5 6" fill="none" stroke="{muted}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>',
    "arrow_up": '<path d="M3.5 10l4.5-4.5L12.5 10" fill="none" stroke="{muted}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>',
}


class ThemeManager(QObject):
    """Applies the ``ui`` theme settings to the application and keeps them in sync with the configuration."""

    changed = Signal()
    _config_changed = Signal()

    def __init__(self, config: ConfigManager, app: QApplication, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._config = config
        self._app = app
        self._original_palette = app.palette()
        self._original_stylesheet = app.styleSheet()
        self._original_font = app.font()
        self._original_style = app.style().objectName()
        self._system_dark = app.palette().color(QPalette.ColorRole.Window).lightness() < 128
        self._assets_dir = Path(tempfile.mkdtemp(prefix="lmt-theme-"))
        atexit.register(shutil.rmtree, self._assets_dir, True)
        self._serial = itertools.count(1)
        self._palette = build_palette(True, "#6c8cff")
        self._metrics = COMFORTABLE
        self._animations = True
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self.apply)
        self._config_changed.connect(self._timer.start, Qt.ConnectionType.QueuedConnection)
        self._unsubscribe: Callable[[], None] = config.subscribe(self._on_config)
        hints = QGuiApplication.styleHints()
        if hints is not None and hasattr(hints, "colorSchemeChanged"):
            hints.colorSchemeChanged.connect(self._timer.start)
        app.setStyle("Fusion")
        self.apply()

    # ------------------------------------------------------------------ state
    @property
    def palette(self) -> Palette:
        return self._palette

    @property
    def metrics(self) -> Metrics:
        return self._metrics

    @property
    def animations(self) -> bool:
        """Whether transitions (toasts, fades) should be animated."""
        return self._animations

    def is_dark(self) -> bool:
        """The effective colour scheme (resolves ``system``)."""
        mode = str(self._config.get("ui", "theme", "system"))
        if mode == "dark":
            return True
        if mode == "light":
            return False
        hints = QGuiApplication.styleHints()
        scheme = hints.colorScheme() if hints is not None else Qt.ColorScheme.Unknown
        if scheme == Qt.ColorScheme.Dark:
            return True
        if scheme == Qt.ColorScheme.Light:
            return False
        return self._system_dark

    def close(self) -> None:
        """Stop listening to the configuration."""
        self._unsubscribe()
        if self._original_style:
            self._app.setStyle(self._original_style)
        self._app.setPalette(self._original_palette)
        self._app.setStyleSheet(self._original_stylesheet)
        self._app.setFont(self._original_font)
        shutil.rmtree(self._assets_dir, ignore_errors=True)

    # ------------------------------------------------------------------ applying
    def _on_config(self, domain: str, keys: frozenset[str]) -> None:
        if domain == "ui" and (not keys or keys & THEME_KEYS):
            self._config_changed.emit()

    def apply(self) -> None:
        """Rebuild palette, style sheet and font from the configuration and apply them."""
        cfg = self._config
        palette = build_palette(self.is_dark(), str(cfg.get("ui", "accent_color", "#6c8cff")))
        metrics = COMPACT if cfg.get("ui", "layout", "comfortable") == "compact" else COMFORTABLE
        size = float(cfg.get("ui", "font.size", 10))
        family = str(cfg.get("ui", "font.family", "") or "")
        font = QFont(self._app.font())
        if family:
            font.setFamily(family)
        font.setPointSizeF(size)
        self._app.setFont(font)
        self._palette, self._metrics = palette, metrics
        self._animations = bool(cfg.get("ui", "animations", True))
        self._app.setPalette(_qt_palette(palette))
        self._app.setStyleSheet(_stylesheet(palette, metrics, size, self._write_assets(palette)))
        from app.ui import icons  # imported late: icons depend on the palette

        icons.set_palette(palette)
        self.changed.emit()

    def _write_assets(self, palette: Palette) -> dict[str, str]:
        serial = next(self._serial)
        for stale in self._assets_dir.glob("*.svg"):
            stale.unlink(missing_ok=True)
        assets: dict[str, str] = {}
        colors = {"accent_text": palette.accent_text, "muted": palette.muted}
        for name, body in _ASSET_SVG.items():
            path = self._assets_dir / f"{name}-{serial}.svg"
            path.write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16">'
                + body.format(**colors)
                + "</svg>",
                encoding="utf-8",
            )
            assets[name] = path.as_posix()
        return assets
