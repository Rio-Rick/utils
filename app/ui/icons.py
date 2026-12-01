"""Small palette-aware SVG icons drawn by Qt (no icon font or third-party assets)."""

from __future__ import annotations

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from app.ui.theme import Palette

_PATHS: dict[str, str] = {
    "dashboard": '<rect x="2.5" y="2.5" width="5" height="5" rx="1"/><rect x="9.5" y="2.5" width="4" height="5" rx="1"/><rect x="2.5" y="9.5" width="5" height="4" rx="1"/><rect x="9.5" y="9.5" width="4" height="4" rx="1"/>',
    "image": '<rect x="2" y="2.5" width="12" height="11" rx="2"/><circle cx="5.6" cy="6" r="1.1"/><path d="m3 11 3.2-3 2.2 2 2-1.6L13 11"/>',
    "film": '<rect x="2" y="2.5" width="12" height="11" rx="2"/><path d="M5 2.5v11M11 2.5v11M2 6h3m-3 4h3m6-4h3m-3 4h3"/>',
    "audio": '<path d="M3 9v-2m3 5V5m3 8V3m3 8V5m3 4V7"/>',
    "file": '<path d="M4 2.5h5l3 3v6.8a1.7 1.7 0 0 1-1.7 1.7H4.7A1.7 1.7 0 0 1 3 12.3V4.2A1.7 1.7 0 0 1 4.7 2.5z"/><path d="M9 2.8v3h3"/>',
    "folder": '<path d="M2.5 4.5a1.5 1.5 0 0 1 1.5-1.5h3l1.5 1.6h3.5a1.5 1.5 0 0 1 1.5 1.5v5.2a1.7 1.7 0 0 1-1.7 1.7H4.2a1.7 1.7 0 0 1-1.7-1.7z"/>',
    "other": '<path d="M8 1.8v2.1m0 8.2v2.1m6.2-6.2h-2.1m-8.2 0H1.8m10.6-4.4-1.5 1.5m-5.8 5.8-1.5 1.5m8.8 0-1.5-1.5m-5.8-5.8L3.6 3.6"/><circle cx="8" cy="8" r="3"/>',
    "history": '<path d="M3.3 5.1A5.5 5.5 0 1 1 2.6 9"/><path d="M2.5 2.8v3h3m2.5-1v3.5l2.4 1.4"/>',
    "presets": '<path d="m8 1.8 1.9 3.9 4.3.6-3.1 3 .7 4.3L8 11.6l-3.8 2 .7-4.3-3.1-3 4.3-.6z"/>',
    "settings": '<path d="M6.6 2h2.8l.5 1.8 1.4.8 1.8-.5 1.4 2.4-1.3 1.3v1.6l1.3 1.3-1.4 2.4-1.8-.5-1.4.8-.5 1.8H6.6l-.5-1.8-1.4-.8-1.8.5-1.4-2.4 1.3-1.3V7.8L1.5 6.5l1.4-2.4 1.8.5 1.4-.8z"/><circle cx="8" cy="8.5" r="2"/>',
    "star": '<path d="m8 1.8 1.9 3.9 4.3.6-3.1 3 .7 4.3L8 11.6l-3.8 2 .7-4.3-3.1-3 4.3-.6z"/>',
    "plus": '<path d="M8 3v10M3 8h10"/>',
    "minus": '<path d="M3 8h10"/>',
    "close": '<path d="m4 4 8 8m0-8-8 8"/>',
    "search": '<circle cx="7" cy="7" r="4.3"/><path d="m10.2 10.2 3.3 3.3"/>',
    "refresh": '<path d="M13 5.5A5.5 5.5 0 0 0 3 5l-1 1.5M2 3v3.5h3.5M3 10.5A5.5 5.5 0 0 0 13 11l1-1.5M14 13v-3.5h-3.5"/>',
    "play": '<path d="m5 3 8 5-8 5z"/>',
    "pause": '<path d="M5 3.5v9m6-9v9"/>',
    "stop": '<rect x="3.5" y="3.5" width="9" height="9" rx="1"/>',
    "chevron": '<path d="m5 6 3 3 3-3"/>',
    "external": '<path d="M8 2.5h5.5V8M13 2.5 6.5 9"/><path d="M12 9.5v3A1.5 1.5 0 0 1 10.5 14h-6A1.5 1.5 0 0 1 3 12.5v-6A1.5 1.5 0 0 1 4.5 5h3"/>',
    "trash": '<path d="M2.5 4.5h11m-7.5 0V2.8h4v1.7m2 0-.7 8.1a1.5 1.5 0 0 1-1.5 1.4H6.2a1.5 1.5 0 0 1-1.5-1.4L4 4.5m2.5 2v5m3-5v5"/>',
    "upload": '<path d="M8 10V2.5m-3 3 3-3 3 3"/><path d="M3 9.5v3a1.5 1.5 0 0 0 1.5 1.5h7a1.5 1.5 0 0 0 1.5-1.5v-3"/>',
    "download": '<path d="M8 2.5V10m3-3-3 3-3-3"/><path d="M3 9.5v3a1.5 1.5 0 0 0 1.5 1.5h7a1.5 1.5 0 0 0 1.5-1.5v-3"/>',
    "info": '<circle cx="8" cy="8" r="6"/><path d="M8 7v4m0-6h.01"/>',
    "warning": '<path d="M7 2.5 1.7 12a1.3 1.3 0 0 0 1.1 2h10.4a1.3 1.3 0 0 0 1.1-2L9 2.5a1.2 1.2 0 0 0-2 0z"/><path d="M8 6v3m0 2.2v.1"/>',
    "check": '<path d="m3 8 3.2 3.2L13 4.8"/>',
    "command": '<rect x="2.5" y="2.5" width="4" height="4" rx="1.5"/><rect x="9.5" y="2.5" width="4" height="4" rx="1.5"/><rect x="2.5" y="9.5" width="4" height="4" rx="1.5"/><rect x="9.5" y="9.5" width="4" height="4" rx="1.5"/><path d="M6.5 4.5h3m-7 2v3m9-3v3m-5 0v3"/>',
    "compare": '<rect x="2" y="3" width="12" height="10" rx="1.5"/><path d="M8 3v10m-3-7h1m4 4h1"/>',
    "sliders": '<path d="M3 4h10M3 8h10M3 12h10"/><circle cx="6" cy="4" r="1.5"/><circle cx="10" cy="8" r="1.5"/><circle cx="7" cy="12" r="1.5"/>',
    "tool": '<path d="M9.8 3a4.1 4.1 0 0 0-5.4 5.4L2.5 10.3a1.5 1.5 0 0 0 2.1 2.1l1.9-1.9A4.1 4.1 0 0 0 12 5.1L9.2 7.9 6.1 4.8z"/>',
}

_palette: Palette | None = None
_cache: dict[tuple[str, int, str], QIcon] = {}


def set_palette(palette: Palette) -> None:
    """Set the icon colour scheme and invalidate previously rendered icons."""
    global _palette
    _palette = palette
    _cache.clear()


def icon(name: str, size: int = 20, color: str | None = None) -> QIcon:
    """Render a small SVG icon to a device-independent Qt icon."""
    fallback = _palette.text if _palette else "#e7eaf0"
    tint = color or (_palette.muted if name in {"dashboard", "history", "settings", "presets"} else fallback)
    key = (name, size, tint)
    found = _cache.get(key)
    if found is not None:
        return found
    paths = _PATHS.get(name, _PATHS["tool"])
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 16 16" fill="none" stroke="{tint}" stroke-width="1.45" '
        'stroke-linecap="round" stroke-linejoin="round">'
        f"{paths}</svg>"
    )
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    result = QIcon(pixmap)
    _cache[key] = result
    return result


def tool_icon(name: str, size: int = 20) -> QIcon:
    """Icon by the name declared on a tool."""
    return icon(name, size)


def state_color(state: str) -> QColor:
    """Colour a job or item state using current theme tokens."""
    if _palette is None:
        return QColor("#9099a8")
    return QColor({
        "done": _palette.success,
        "skipped": _palette.warning,
        "failed": _palette.danger,
        "cancelled": _palette.muted,
        "running": _palette.accent,
        "queued": _palette.muted,
        "paused": _palette.warning,
    }.get(state, _palette.muted))
