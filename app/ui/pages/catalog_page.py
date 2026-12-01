"""Category index of registered tools."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.core.services import Services
from app.tools.base import Category, Tool
from app.ui import icons
from app.ui.components.common import badge, card, make_button, page_header, text_label
from app.ui.i18n import tr

TWO_COLUMN_MIN_WIDTH = 1000


class ToolCard(QFrame):
    """One tool entry that can be opened or pinned."""

    open_tool = Signal(str)
    pin_tool = Signal(str, bool)

    def __init__(self, tool: Tool, services: Services, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("card", "true")
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        root = QVBoxLayout(self)
        root.setContentsMargins(15, 14, 15, 14)
        root.setSpacing(9)
        top = QHBoxLayout()
        icon = QLabel()
        icon.setPixmap(icons.tool_icon(tool.icon, 22).pixmap(22, 22))
        top.addWidget(icon)
        name = text_label(tool.name, role="heading", wrap=True)
        name.setMinimumWidth(0)
        top.addWidget(name, 1)
        favorite = make_button("", variant="ghost", icon=icons.icon("star", 15))
        favorite.setToolTip(tr("Pin tool"))
        favorite.setCheckable(True)
        favorite.setChecked(tool.id in services.plugins.favorites())
        favorite.toggled.connect(lambda checked: self.pin_tool.emit(tool.id, checked))
        top.addWidget(favorite)
        root.addLayout(top)
        desc = text_label(tool.description, role="muted", wrap=True)
        desc.setMinimumWidth(0)
        desc.setMinimumHeight(38)
        root.addWidget(desc)
        availability = services.plugins.availability(tool)
        state = badge(tr("Ready") if availability.ok else availability.message,
                      "badge-ok" if availability.ok else "badge-warn")
        state.setWordWrap(True)
        state.setMinimumWidth(0)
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
        root.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        self._scroll = scroll
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        content = QWidget()
        self._content = content
        content.setMinimumWidth(0)
        content.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(24, 20, 24, 20)
        content_layout.setSpacing(18)
        tools = services.plugins.by_category(category)
        content_layout.addWidget(page_header(category.title, tr("Choose a tool to open its settings and processing queue.")))
        self._tiles: list[ToolCard] = []
        self._columns = 1
        if not tools:
            empty = card()
            layout = QVBoxLayout(empty)
            layout.addWidget(text_label(tr("No tools in this category yet."), role="heading"))
            layout.addWidget(text_label(tr("Tools appear here when an installed plugin provides them."), role="muted"))
            content_layout.addWidget(empty)
            content_layout.addStretch(1)
            scroll.setWidget(content)
            root.addWidget(scroll)
            return
        grid = QGridLayout()
        self._grid = grid
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)
        for index, tool in enumerate(tools):
            tile = ToolCard(tool, services, content)
            tile.open_tool.connect(self.open_tool)
            tile.pin_tool.connect(self.favorite_changed)
            self._tiles.append(tile)
        content_layout.addLayout(grid)
        content_layout.addStretch(1)
        scroll.setWidget(content)
        root.addWidget(scroll)
        self._update_columns()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_columns()

    def _update_columns(self) -> None:
        if not hasattr(self, "_grid"):
            return
        columns = 2 if self.width() >= TWO_COLUMN_MIN_WIDTH else 1
        if columns == self._columns and self._grid.count() == len(self._tiles):
            return
        self._columns = columns
        for tile in self._tiles:
            self._grid.removeWidget(tile)
        for index, tile in enumerate(self._tiles):
            self._grid.addWidget(tile, index // columns, index % columns)
        self._grid.setColumnStretch(0, 1)
        self._grid.setColumnStretch(1, 1 if columns == 2 else 0)
