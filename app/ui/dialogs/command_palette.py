"""Keyboard-driven route and tool search."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout

from app.ui import icons
from app.ui.i18n import tr


@dataclass(frozen=True, slots=True)
class Command:
    """One action shown in the quick-open palette."""

    label: str
    description: str
    route: str
    icon: str = "tool"


class CommandPalette(QDialog):
    """Searchable modal opened with Ctrl+K."""

    def __init__(self, commands: list[Command], parent=None) -> None:
        super().__init__(parent, Qt.WindowType.Dialog)
        self.setObjectName("Palette")
        self.setWindowTitle(tr("Quick open"))
        self.setModal(True)
        self.setMinimumWidth(560)
        self.resize(620, 480)
        self._commands = commands
        self.selected_route = ""
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("Search tools and pages…"))
        root.addWidget(self.search)
        self.list = QListWidget()
        self.list.setProperty("plain", True)
        self.list.setSpacing(2)
        root.addWidget(self.list, 1)
        footer = QHBoxLayout()
        hint = QLabel(tr("Enter to open · Esc to close"))
        hint.setProperty("role", "caption")
        footer.addWidget(hint)
        footer.addStretch(1)
        root.addLayout(footer)
        self.search.textChanged.connect(self._filter)
        self.search.returnPressed.connect(self._open_current)
        self.list.itemActivated.connect(self._activate)
        self._filter("")
        self.search.setFocus()

    def _filter(self, text: str) -> None:
        words = text.casefold().split()
        self.list.clear()
        for command in self._commands:
            haystack = f"{command.label} {command.description} {command.route}".casefold()
            if all(word in haystack for word in words):
                item = QListWidgetItem(icons.icon(command.icon, 17), command.label)
                item.setToolTip(command.description)
                item.setData(Qt.ItemDataRole.UserRole, command.route)
                self.list.addItem(item)
        if self.list.count():
            self.list.setCurrentRow(0)

    def _open_current(self) -> None:
        item = self.list.currentItem()
        if item is not None:
            self._activate(item)

    def _activate(self, item: QListWidgetItem) -> None:
        self.selected_route = str(item.data(Qt.ItemDataRole.UserRole) or "")
        self.accept()
