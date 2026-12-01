"""Input/output file list with selection and filesystem actions."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QMenu,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from app.core.formatting import human_size
from app.tools.base import WorkItem
from app.ui.i18n import tr


class FileTable(QTableWidget):
    """A table of planned work items; row selection is multi-select."""

    remove_requested = Signal(list)
    notify = Signal(str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(0, 4, parent)
        self.setHorizontalHeaderLabels([tr("Name"), tr("Type"), tr("Size"), tr("Status")])
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.verticalHeader().hide()
        self.horizontalHeader().setStretchLastSection(True)
        self.horizontalHeader().setMinimumSectionSize(64)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._context_menu)
        self.setMinimumHeight(160)

    def set_items(
        self,
        items: Sequence[WorkItem],
        statuses: dict[str, tuple[str, str]] | None = None,
        sizes: dict[str, int] | None = None,
    ) -> None:
        """Replace the displayed rows, retaining each work item on its first cell."""
        statuses = statuses or {}
        sizes = sizes or {}
        self.setRowCount(len(items))
        for row, work in enumerate(items):
            source = work.source
            name = work.name
            file_type = source.suffix.lstrip(".").upper() if source else tr("Batch")
            known_sizes = [sizes[str(path)] for path in work.sources if str(path) in sizes]
            size_text = human_size(sum(known_sizes)) if known_sizes else tr("Unavailable")
            state, message = statuses.get(str(source or work.name), (tr("Ready"), ""))
            values = (name, file_type, size_text, state)
            for column, value in enumerate(values):
                cell = QTableWidgetItem(value)
                if column == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, work)
                if column == 3 and message:
                    cell.setToolTip(message)
                self.setItem(row, column, cell)
        self.resizeColumnsToContents()
        self.setColumnWidth(0, max(240, min(440, self.columnWidth(0))))

    def selected_items(self) -> list[WorkItem]:
        """Work items of the selected rows, in table order."""
        rows = sorted({index.row() for index in self.selectionModel().selectedRows()})
        items = []
        for row in rows:
            cell = self.item(row, 0)
            work = cell.data(Qt.ItemDataRole.UserRole) if cell else None
            if isinstance(work, WorkItem):
                items.append(work)
        return items

    def all_items(self) -> list[WorkItem]:
        """All work items currently displayed."""
        items = []
        for row in range(self.rowCount()):
            cell = self.item(row, 0)
            work = cell.data(Qt.ItemDataRole.UserRole) if cell else None
            if isinstance(work, WorkItem):
                items.append(work)
        return items

    def remove_selected(self) -> None:
        items = self.selected_items()
        if items:
            self.remove_requested.emit(items)

    def _context_menu(self, point) -> None:
        item = self.itemAt(point)
        if item is None:
            return
        work = self.item(item.row(), 0).data(Qt.ItemDataRole.UserRole)
        menu = QMenu(self)
        remove_action = QAction(tr("Remove from list"), menu)
        remove_action.triggered.connect(self.remove_selected)
        menu.addAction(remove_action)
        source = work.source if isinstance(work, WorkItem) else None
        if source is not None:
            menu.addSeparator()
            open_action = QAction(tr("Open file"), menu)
            open_action.triggered.connect(lambda _checked=False, path=source: self._open_path(path))
            menu.addAction(open_action)
            folder_action = QAction(tr("Open containing folder"), menu)
            folder_action.triggered.connect(lambda _checked=False, path=source.parent: self._open_path(path))
            menu.addAction(folder_action)
        menu.exec(self.viewport().mapToGlobal(point))

    def _open_path(self, path: Path) -> None:
        if not path.exists():
            self.notify.emit(tr("The selected item is no longer available."), "warn")
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.notify.emit(tr("Could not open the selected item with the default application."), "warn")

    def open_selected(self) -> None:
        for work in self.selected_items():
            if work.source is not None:
                self._open_path(work.source)

    def reveal_selected(self) -> None:
        for work in self.selected_items():
            if work.source is not None:
                self._open_path(work.source.parent)
