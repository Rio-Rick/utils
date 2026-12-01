"""Category index of registered tools."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from app.core.services import Services
from app.tools.base import Category, Tool
from app.ui import icons
from app.ui.components.common import badge, card, make_button, page_header, text_label
from app.ui.i18n import tr


class ToolCard(QFrame):
    """One tool entry that can be opened or pinned."""

    open_tool = Signal(str)
    pin_tool = Signal(str, bool)

    def __init__(self, tool: Tool, services: Services, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("card", "true")
        root = QVBoxLayout(self)
        root.setContentsMargins(15, 14, 15, 14)
        root.setSpacing(9)
        top = QHBoxLayout()
        icon = QLabel()
        icon.setPixmap(icons.tool_icon(tool.icon, 22).pixmap(22, 22))
        top.addWidget(icon)
        top.addWidget(text_label(tool.name, role="heading"), 1)
        favorite = make_button("", variant="ghost", icon=icons.icon("star", 15))
        favorite.setToolTip(tr("Pin tool"))
        favorite.setCheckable(True)
        favorite.setChecked(tool.id in services.plugins.favorites())
        favorite.toggled.connect(lambda checked: self.pin_tool.emit(tool.id, checked))
        top.addWidget(favorite)
        root.addLayout(top)
        desc = text_label(tool.description, role="muted", wrap=True)
        desc.setMinimumHeight(38)
        root.addWidget(desc)
        availability = services.plugins.availability(tool)
        state = badge(tr("Ready") if availability.ok else availability.message,
                      "badge-ok" if availability.ok else "badge-warn")
        root.addWidget(state)
        open_button = make_button(tr("Open tool"), variant="ghost")
        open_button.clicked.connect(lambda: self.open_tool.emit(tool.id))
        root.addWidget(open_button, alignment=Qt.AlignmentFlag.AlignLeft)


class CatalogPage(QWidget):
    """Tool directory for one category."""

    open_tool = Signal(str)
    favorite_changed = Signal(str, bool)

    def __init__(
        self,
        category: Category,
        services: Services,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.category = category
        self.services = services
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(18)
        tools = services.plugins.by_category(category)
        root.addWidget(page_header(category.title, tr("Choose a tool to open its settings and processing queue.")))
        if not tools:
            empty = card()
            layout = QVBoxLayout(empty)
            layout.addWidget(text_label(tr("No tools in this category yet."), role="heading"))
            layout.addWidget(text_label(tr("Tools appear here when an installed plugin provides them."), role="muted"))
            root.addWidget(empty)
            root.addStretch(1)
            return
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        for index, tool in enumerate(tools):
            tile = ToolCard(tool, services, self)
            tile.open_tool.connect(self.open_tool)
            tile.pin_tool.connect(self.favorite_changed)
            grid.addWidget(tile, index // 2, index % 2)
        root.addLayout(grid)
        root.addStretch(1)
