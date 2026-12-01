"""Searchable processing history and retry actions."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QSignalBlocker, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.core.job_manager import JobManager
from app.core.retry import ResubmitResult, resubmit
from app.core.services import Services
from app.ui import icons
from app.ui.components.common import make_button, page_header, text_label
from app.ui.i18n import tr

log = logging.getLogger(__name__)


class _HistorySignal(QObject):
    changed = Signal()


class HistoryPage(QWidget):
    """Search, filter, open, delete and retry stored history entries."""

    notify = Signal(str, str)

    def __init__(
        self,
        services: Services,
        jobs: JobManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.services = services
        self.jobs = jobs
        self.history = services.history
        self._entries = []
        self._signal = _HistorySignal(self)
        self._signal.changed.connect(self.refresh)
        self._unsubscribe = self.history.subscribe(self._signal.changed.emit) if self.history else None
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)
        actions = [
            make_button(tr("Open output"), variant="ghost"),
            make_button(tr("Open folder"), variant="ghost"),
            make_button(tr("Retry"), variant="ghost"),
            make_button(tr("Retry whole job"), variant="ghost"),
            make_button(tr("Clear history"), variant="ghost"),
        ]
        actions[0].setToolTip(tr("Select a history row to open its output."))
        actions[1].setToolTip(tr("Select a history row to open its output folder."))
        actions[0].clicked.connect(self.open_output)
        actions[1].clicked.connect(self.open_folder)
        actions[2].clicked.connect(self.retry_selected)
        actions[3].clicked.connect(self.retry_batch)
        actions[4].clicked.connect(self.clear_history)
        root.addWidget(page_header(tr("History"), tr("Find past jobs, reopen outputs or run the same work again."), actions))
        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("Search files, tools, formats, messages…"))
        self.search.addAction(icons.icon("search", 16), QLineEdit.ActionPosition.LeadingPosition)
        self.search.textChanged.connect(self._schedule_refresh)
        filters.addWidget(self.search, 1)
        self.tool_filter = QComboBox()
        self.tool_filter.addItem(tr("All tools"), "")
        self.tool_filter.currentIndexChanged.connect(self.refresh)
        filters.addWidget(self.tool_filter)
        self.status_filter = QComboBox()
        self.status_filter.addItem(tr("All statuses"), "")
        for status in ("done", "skipped", "failed", "cancelled"):
            self.status_filter.addItem(status.title(), status)
        self.status_filter.currentIndexChanged.connect(self.refresh)
        filters.addWidget(self.status_filter)
        root.addLayout(filters)
        self._count = text_label("", role="muted")
        root.addWidget(self._count)
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels([
            tr("Finished"), tr("Tool"), tr("Input"), tr("Output"), tr("Status"), tr("Duration"), tr("Input size"), tr("Output size")
        ])
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.doubleClicked.connect(lambda *_: self.open_output())
        root.addWidget(self.table, 1)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self.refresh)
        if not self.history or not self.history.available:
            root.insertWidget(
                1,
                text_label(tr("History storage is unavailable. Processing still works; history will not be recorded."), role="error", wrap=True),
            )
        self._load_tools()
        self.refresh()

    def closeEvent(self, event) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        super().closeEvent(event)

    def _load_tools(self) -> None:
        if not self.history:
            return
        selected = self.tool_filter.currentData()
        with QSignalBlocker(self.tool_filter):
            self.tool_filter.clear()
            self.tool_filter.addItem(tr("All tools"), "")
            for tool_id, name in self.history.tools():
                self.tool_filter.addItem(name, tool_id)
            index = self.tool_filter.findData(selected)
            if index >= 0:
                self.tool_filter.setCurrentIndex(index)

    def _schedule_refresh(self, *_args) -> None:
        self._timer.start()

    def refresh(self, *_args) -> None:
        if not self.history:
            self._entries = []
            self._populate()
            return
        self._load_tools()
        self._entries = self.history.search(
            self.search.text().strip(),
            tool_id=str(self.tool_filter.currentData() or ""),
            status=str(self.status_filter.currentData() or ""),
            limit=500,
        )
        total = self.history.count(
            self.search.text().strip(),
            tool_id=str(self.tool_filter.currentData() or ""),
            status=str(self.status_filter.currentData() or ""),
        )
        self._count.setText(tr("{shown} of {total} result(s)").format(shown=len(self._entries), total=total))
        self._populate()

    def _populate(self) -> None:
        self.table.setRowCount(len(self._entries))
        for row, entry in enumerate(self._entries):
            finished = datetime.fromtimestamp(entry.finished_at).strftime("%Y-%m-%d %H:%M")
            values = (
                finished, entry.tool_name, Path(entry.name).name, entry.output_format or "—", entry.status.title(),
                f"{entry.duration:.1f}s", self._size(entry.input_size), self._size(entry.output_size),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, entry.id)
                if column == 4 and entry.error:
                    item.setToolTip(entry.error)
                self.table.setItem(row, column, item)
        self.table.resizeColumnsToContents()
        self.table.setColumnWidth(2, max(180, min(360, self.table.columnWidth(2))))

    @staticmethod
    def _size(value: int | None) -> str:
        if value is None:
            return "—"
        from app.core.formatting import human_size

        return human_size(value)

    def _selected_entries(self):
        rows = sorted({index.row() for index in self.table.selectionModel().selectedRows()})
        ids = {
            self.table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            for row in rows
            if self.table.item(row, 0) is not None
        }
        return [entry for entry in self._entries if entry.id in ids]

    def open_output(self) -> None:
        entries = self._selected_entries()
        if not entries:
            self.notify.emit(tr("Select a history entry first."), "warn")
            return
        output = entries[0].primary_output
        if output is None or not output.exists():
            self.notify.emit(tr("The output file is no longer available."), "warn")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(output))):
            self.notify.emit(tr("Could not open the output file with the default application."), "warn")

    def open_folder(self) -> None:
        entries = self._selected_entries()
        if not entries:
            self.notify.emit(tr("Select a history entry first."), "warn")
            return
        folder = entries[0].output_dir
        if folder is None or not folder.exists():
            self.notify.emit(tr("The output folder is no longer available."), "warn")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            self.notify.emit(tr("Could not open the output folder with the default file manager."), "warn")

    def retry_selected(self) -> None:
        entries = self._selected_entries()
        self._retry(entries)

    def retry_batch(self) -> None:
        selected = self._selected_entries()
        if not selected or not self.history:
            self.notify.emit(tr("Select a history entry first."), "warn")
            return
        batch = self.history.batch(selected[0].batch)
        self._retry(batch)

    def _retry(self, entries) -> None:
        if not entries:
            self.notify.emit(tr("Select one or more history entries first."), "warn")
            return
        result = resubmit(entries, self.services, self.jobs)
        self._show_retry_result(result)

    def _show_retry_result(self, result: ResubmitResult) -> None:
        if result.queued:
            self.notify.emit(tr("Queued {n} item(s) for retry.").format(n=result.queued), "success")
        if result.missing or result.unavailable:
            reasons = []
            if result.missing:
                reasons.append(tr("{n} input file(s) are missing.").format(n=len(result.missing)))
            for entry, reason in result.unavailable[:8]:
                reasons.append(f"{entry.name}: {reason}")
            QMessageBox.warning(self, tr("Some entries could not be retried"), "\n".join(reasons))
        if not result.queued and not result.skipped:
            self.notify.emit(tr("Nothing to retry."), "warn")

    def clear_history(self) -> None:
        if not self.history:
            return
        answer = QMessageBox.question(
            self,
            tr("Clear history"),
            tr("Delete all processing history? This cannot be undone."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        removed = self.history.clear()
        self.notify.emit(tr("Removed {n} history item(s).").format(n=removed), "success")
