"""Reusable layout, card and status helpers for pages."""

from __future__ import annotations

from collections.abc import Iterable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)


def set_role(widget: QWidget, role: str) -> QWidget:
    """Set a QSS role property and ensure the style is refreshed."""
    widget.setProperty("role", role)
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    return widget


def text_label(text: str = "", *, role: str = "", wrap: bool = False) -> QLabel:
    """Create a label with the toolkit's common defaults."""
    label = QLabel(text)
    label.setWordWrap(wrap)
    if role:
        set_role(label, role)
    return label


def make_button(text: str, *, variant: str = "", icon=None, parent: QWidget | None = None) -> QPushButton:
    """Create a button styled as primary, ghost or danger when requested."""
    button = QPushButton(text, parent)
    if icon is not None:
        button.setIcon(icon)
    if variant:
        button.setProperty("variant", variant)
    return button


def separator(parent: QWidget | None = None) -> QFrame:
    """A one-pixel horizontal separator."""
    line = QFrame(parent)
    line.setProperty("separator", True)
    line.setFrameShape(QFrame.Shape.HLine)
    line.setFixedHeight(1)
    return line


def card(*, flat: bool = False, parent: QWidget | None = None) -> QFrame:
    """A themed surface container."""
    frame = QFrame(parent)
    frame.setProperty("card", "flat" if flat else "true")
    frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    return frame


def card_layout(frame: QFrame, *, margins: int = 16, spacing: int = 10) -> QVBoxLayout:
    """Set up a card's standard inner layout and return it."""
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(margins, margins, margins, margins)
    layout.setSpacing(spacing)
    return layout


def section_title(title: str, description: str = "") -> QWidget:
    """A page section title, optionally followed by a short explanation."""
    box = QWidget()
    layout = QVBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(3)
    layout.addWidget(text_label(title, role="heading"))
    if description:
        layout.addWidget(text_label(description, role="muted", wrap=True))
    return box


def page_header(title: str, description: str = "", actions: Iterable[QWidget] = ()) -> QWidget:
    """Page title block with optional actions aligned to the right."""
    root = QWidget()
    layout = QHBoxLayout(root)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(18)
    text = QWidget()
    text_layout = QVBoxLayout(text)
    text_layout.setContentsMargins(0, 0, 0, 0)
    text_layout.setSpacing(4)
    text_layout.addWidget(text_label(title, role="title"))
    if description:
        text_layout.addWidget(text_label(description, role="muted", wrap=True))
    layout.addWidget(text, 1)
    action_box = QHBoxLayout()
    action_box.setContentsMargins(0, 0, 0, 0)
    action_box.setSpacing(8)
    for action in actions:
        action_box.addWidget(action)
    layout.addLayout(action_box)
    return root


def badge(text: str, role: str = "badge") -> QLabel:
    """Compact status badge."""
    return set_role(text_label(text), role)  # type: ignore[return-value]


def banner(text: str, kind: str = "info", *, wrap: bool = True) -> QFrame:
    """Informational banner with a text label."""
    frame = QFrame()
    frame.setProperty("banner", kind)
    layout = QHBoxLayout(frame)
    layout.setContentsMargins(12, 9, 12, 9)
    layout.addWidget(text_label(text, wrap=wrap), 1)
    return frame


def spacer(height: int = 8) -> QWidget:
    """A fixed vertical gap."""
    widget = QWidget()
    widget.setFixedHeight(height)
    return widget


def right_aligned(widget: QWidget) -> QHBoxLayout:
    """Horizontal layout with the widget aligned to the right."""
    layout = QHBoxLayout()
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addStretch(1)
    layout.addWidget(widget, alignment=Qt.AlignmentFlag.AlignRight)
    return layout
