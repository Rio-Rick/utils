"""Accessible drag-and-drop input area."""

from __future__ import annotations

from PySide6.QtCore import QMimeData, Qt, Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from app.ui import icons
from app.ui.i18n import tr
from app.ui.components.common import text_label


class DropArea(QFrame):
    """Accept local files and folders by drag-and-drop."""

    paths_dropped = Signal(list)
    browse_files = Signal()
    browse_folder = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("DropArea")
        self.setAcceptDrops(True)
        self.setMinimumHeight(132)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 17, 18, 17)
        layout.setSpacing(8)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon = QLabel()
        icon.setPixmap(icons.icon("upload", 27).pixmap(27, 27))
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(icon)
        layout.addWidget(text_label(tr("Drop files or folders here"), role="heading"), alignment=Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(
            text_label(tr("or choose files to add them to the batch"), role="muted"),
            alignment=Qt.AlignmentFlag.AlignCenter,
        )
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        files = QPushButton(tr("Add files"))
        files.setProperty("variant", "ghost")
        files.setIcon(icons.icon("plus", 16))
        files.clicked.connect(self.browse_files)
        folder = QPushButton(tr("Add folder"))
        folder.setProperty("variant", "ghost")
        folder.setIcon(icons.icon("folder", 16))
        folder.clicked.connect(self.browse_folder)
        buttons.addStretch(1)
        buttons.addWidget(files)
        buttons.addWidget(folder)
        buttons.addStretch(1)
        layout.addLayout(buttons)

    @staticmethod
    def _local_paths(mime: QMimeData) -> list[str]:
        if not mime.hasUrls():
            return []
        return [url.toLocalFile() for url in mime.urls() if url.isLocalFile() and url.toLocalFile()]

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._local_paths(event.mimeData()):
            self.setProperty("dragging", True)
            self.style().unpolish(self)
            self.style().polish(self)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragEnterEvent) -> None:
        if self._local_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self.setProperty("dragging", False)
        self.style().unpolish(self)
        self.style().polish(self)
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        paths = self._local_paths(event.mimeData())
        self.setProperty("dragging", False)
        self.style().unpolish(self)
        self.style().polish(self)
        if paths:
            self.paths_dropped.emit(paths)
            event.acceptProposedAction()
        else:
            event.ignore()
