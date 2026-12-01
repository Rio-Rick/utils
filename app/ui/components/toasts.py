"""Transient, non-blocking notifications."""

from __future__ import annotations

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QToolButton, QVBoxLayout, QWidget

from app.ui import icons
from app.ui.i18n import tr


class Toast(QFrame):
    """One timed notification."""

    def __init__(self, message: str, kind: str, duration: int, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("Toast")
        self.setProperty("banner", kind)
        self.setMinimumWidth(280)
        self.setMaximumWidth(420)
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 9, 8, 9)
        row.setSpacing(9)
        self._label = QLabel(message)
        self._label.setWordWrap(True)
        row.addWidget(self._label, 1)
        close = QToolButton()
        close.setIcon(icons.icon("close", 15))
        close.setToolTip(tr("Dismiss"))
        close.clicked.connect(self.dismiss)
        row.addWidget(close, alignment=Qt.AlignmentFlag.AlignTop)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.dismiss)
        if duration > 0:
            self._timer.start(duration)

    def dismiss(self) -> None:
        self._timer.stop()
        self.hide()
        self.deleteLater()


class ToastHost(QWidget):
    """Overlay anchored to the main window's top-right corner."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedWidth(440)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(8, 8, 8, 8)
        self._layout.setSpacing(8)
        self._layout.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight)
        self.raise_()

    def show_toast(self, message: str, *, kind: str = "info", duration: int = 4500) -> None:
        """Display ``message`` without blocking interaction with the application."""
        toast = Toast(message, kind, duration, self)
        self._layout.addWidget(toast, alignment=Qt.AlignmentFlag.AlignRight)
        self.adjustSize()
        self.position()
        self.show()
        self.raise_()

    def position(self) -> None:
        """Place the stack within the current parent-window bounds."""
        parent = self.parentWidget()
        if parent is None:
            return
        self.adjustSize()
        self.move(max(0, parent.width() - self.width() - 12), 10)

    def clear(self) -> None:
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.hide()
