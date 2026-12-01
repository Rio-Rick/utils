"""Customizable dashboard with recent activity and quick actions."""

from __future__ import annotations

import logging
from datetime import datetime

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.core.dependency_manager import DependencySpec, InstallHint
from app.core.job_manager import JobManager
from app.core.services import Services
from app.ui import icons
from app.ui.components.common import badge, card, make_button, page_header, text_label
from app.ui.components.worker import BackgroundTasks
from app.ui.i18n import tr

log = logging.getLogger(__name__)


class _HistoryChanged(QObject):
    fired = Signal()


class DashboardPage(QWidget):
    """Dashboard whose visible sections and order come from ``ui.dashboard.sections``."""

    WIDE_QUICK_ACTIONS_MIN_WIDTH = 950

    open_route = Signal(str)
    favorite_changed = Signal(str, bool)

    def __init__(
        self,
        services: Services,
        jobs: JobManager,
        tasks: BackgroundTasks,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.services = services
        self.jobs = jobs
        self.tasks = tasks
        self._sections: dict[str, QWidget] = {}
        self._quick_action_grid: QGridLayout | None = None
        self._quick_action_buttons: list[QPushButton] = []
        self._quick_action_columns = 0
        self._deps_checked = False
        self._history_signal = _HistoryChanged(self)
        self._history_signal.fired.connect(self.refresh)
        self._unsubscribe_history = services.history.subscribe(self._history_signal.fired.emit) if services.history else None
        self._unsubscribe_config = services.config.subscribe(self._config_changed)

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
        greeting = tr("Your media workspace")
        description = tr("Convert, inspect and organize files with focused tools and a responsive job queue.")
        content_layout.addWidget(page_header(greeting, description))
        self._root = content_layout
        self._container = QWidget()
        self._sections_layout = QVBoxLayout(self._container)
        self._sections_layout.setContentsMargins(0, 0, 0, 0)
        self._sections_layout.setSpacing(16)
        content_layout.addWidget(self._container)
        content_layout.addStretch(1)
        scroll.setWidget(content)
        root.addWidget(scroll)
        self._rebuild()
        self._connect_jobs()
        self._check_dependencies()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._reflow_quick_actions()

    def closeEvent(self, event) -> None:
        self._dispose()
        super().closeEvent(event)

    def _dispose(self) -> None:
        """Stop the history and settings listeners."""
        if self._unsubscribe_history is not None:
            self._unsubscribe_history()
            self._unsubscribe_history = None
        if self._unsubscribe_config is not None:
            self._unsubscribe_config()
            self._unsubscribe_config = None

    def _connect_jobs(self) -> None:
        self.jobs.job_added.connect(self._queue_refresh)
        self.jobs.job_changed.connect(self._queue_refresh)
        self.jobs.job_finished.connect(self._queue_refresh)
        self.jobs.job_removed.connect(self._queue_refresh)

    def _config_changed(self, domain: str, keys: frozenset[str]) -> None:
        if domain == "ui" and "dashboard.sections" in keys:
            self._history_signal.fired.emit()
        if domain == "plugins" and keys & {"favorites", "disabled", "order"}:
            self._history_signal.fired.emit()

    def _queue_refresh(self, *_args) -> None:
        QTimer.singleShot(100, self.refresh)

    def _rebuild(self) -> None:
        self._quick_action_grid = None
        self._quick_action_buttons = []
        self._quick_action_columns = 0
        while self._sections_layout.count():
            item = self._sections_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self._sections.clear()
        sections = self.services.config.get("ui", "dashboard.sections", [])
        renderers = {
            "active_jobs": self._active_jobs,
            "quick_actions": self._quick_actions,
            "favorites": self._favorites,
            "recent_tools": self._recent_tools,
            "recent_files": self._recent_files,
            "dependencies": self._dependencies,
        }
        for name in sections:
            if name in renderers:
                widget = renderers[name]()
                self._sections[name] = widget
                self._sections_layout.addWidget(widget)

    def refresh(self, *_args) -> None:
        self._rebuild()

    def _section(self, title: str) -> tuple[QFrame, QVBoxLayout]:
        frame = card()
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        layout.addWidget(text_label(title, role="heading"))
        return frame, layout

    def _active_jobs(self) -> QWidget:
        frame, layout = self._section(tr("Active jobs"))
        active = self.jobs.active_jobs()
        if not active:
            row = QHBoxLayout()
            row.addWidget(text_label(tr("No jobs are running. Choose a quick action to get started."), role="muted"), 1)
            view_tools = make_button(tr("View tools"), variant="ghost", icon=icons.icon("tool", 16))
            view_tools.clicked.connect(lambda: self.open_route.emit("image"))
            row.addWidget(view_tools)
            layout.addLayout(row)
        else:
            for job in active[:4]:
                row = QHBoxLayout()
                job_icon = QLabel()
                job_icon.setPixmap(icons.tool_icon(job.tool.icon, 18).pixmap(18, 18))
                row.addWidget(job_icon)
                label = text_label(f"{job.title} · {job.summary()}", role="muted")
                row.addWidget(label, 1)
                progress = QProgressBar()
                progress.setRange(0, 100)
                progress.setValue(round(job.progress * 100))
                progress.setFixedWidth(150)
                row.addWidget(progress)
                layout.addLayout(row)
        return frame

    def _quick_actions(self) -> QWidget:
        frame, layout = self._section(tr("Quick actions"))
        tools = [tool for tool in self.services.plugins.all_tools() if tool.id not in self.services.plugins.disabled_ids()]
        if not tools:
            layout.addWidget(text_label(tr("No enabled tools are installed."), role="muted"))
            return frame
        grid = QGridLayout()
        self._quick_action_grid = grid
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        for index, tool in enumerate(tools[:8]):
            button = QPushButton()
            button.setProperty("variant", "tile")
            button.setIcon(icons.tool_icon(tool.icon, 18))
            button.setText(tool.name)
            button.setToolTip(tool.description)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            button.clicked.connect(lambda _checked=False, tool_id=tool.id: self.open_route.emit(f"tool:{tool_id}"))
            self._quick_action_buttons.append(button)
        self._reflow_quick_actions()
        layout.addLayout(grid)
        return frame

    def _reflow_quick_actions(self) -> None:
        grid = self._quick_action_grid
        if grid is None or not self._quick_action_buttons:
            return
        width = self._scroll.viewport().width()
        columns = 4 if width >= self.WIDE_QUICK_ACTIONS_MIN_WIDTH else 2
        if columns == self._quick_action_columns:
            return
        self._quick_action_columns = columns
        for button in self._quick_action_buttons:
            grid.removeWidget(button)
        for index, button in enumerate(self._quick_action_buttons):
            grid.addWidget(button, index // columns, index % columns)
        for column in range(4):
            grid.setColumnStretch(column, 1 if column < columns else 0)

    def _tool_row(self, tool_id: str, *, pin: bool = False) -> QWidget | None:
        tool = self.services.plugins.get(tool_id)
        if tool is None:
            return None
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        icon_label = QLabel()
        icon_label.setPixmap(icons.tool_icon(tool.icon, 17).pixmap(17, 17))
        layout.addWidget(icon_label)
        open_button = QPushButton(tool.name)
        open_button.setProperty("link", True)
        open_button.setToolTip(tool.description)
        open_button.clicked.connect(lambda _checked=False, tool_id=tool_id: self.open_route.emit(f"tool:{tool_id}"))
        layout.addWidget(open_button, 1)
        if pin:
            button = QPushButton(tr("Unpin"))
            button.setProperty("variant", "ghost")
            button.clicked.connect(lambda: self._set_favorite(tool_id, False))
            layout.addWidget(button)
        return row

    def _set_favorite(self, tool_id: str, value: bool) -> None:
        self.services.plugins.set_favorite(tool_id, value)
        self.favorite_changed.emit(tool_id, value)
        self.refresh()

    def _favorites(self) -> QWidget:
        frame, layout = self._section(tr("Pinned tools"))
        tools = self.services.plugins.favorites()
        if not tools:
            layout.addWidget(text_label(tr("Pin frequently used tools to keep them close."), role="muted"))
        else:
            for tool_id in tools[:8]:
                row = self._tool_row(tool_id, pin=True)
                if row is not None:
                    layout.addWidget(row)
        return frame

    def _recent_tools(self) -> QWidget:
        frame, layout = self._section(tr("Recently used"))
        ids = self.services.history.recent_tools(6) if self.services.history else []
        if not ids:
            layout.addWidget(text_label(tr("Tools you use will appear here."), role="muted"))
        else:
            for tool_id in ids:
                row = self._tool_row(tool_id)
                if row is not None:
                    layout.addWidget(row)
        return frame

    def _recent_files(self) -> QWidget:
        frame, layout = self._section(tr("Recent outputs"))
        files = self.services.history.recent_files(6) if self.services.history else []
        if not files:
            layout.addWidget(text_label(tr("Processed output files will appear here."), role="muted"))
        else:
            for recent in files:
                row = QWidget()
                row_layout = QHBoxLayout(row)
                row_layout.setContentsMargins(0, 0, 0, 0)
                name = QPushButton(recent.path.name)
                name.setProperty("link", True)
                name.setToolTip(str(recent.path))
                name.clicked.connect(lambda _checked=False, path=recent.path: QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))))
                row_layout.addWidget(name, 1)
                date = QLabel(datetime.fromtimestamp(recent.finished_at).strftime("%Y-%m-%d %H:%M"))
                date.setProperty("role", "caption")
                row_layout.addWidget(date)
                layout.addWidget(row)
        return frame

    def _show_dependency_help(self, spec: DependencySpec, hint: InstallHint | None) -> None:
        """Show copyable install guidance without running package commands."""
        lines = [
            spec.description,
            "",
            tr("Copy a command and run it manually. The toolkit never installs packages automatically."),
        ]
        if hint is not None:
            if hint.command:
                lines.append(f"{tr('System package manager')}: {hint.command}")
            if hint.pip_command:
                lines.append(f"{tr('Python package')}: {hint.pip_command}")
            if hint.note:
                lines.append(f"{tr('Note')}: {hint.note}")
        if hint is None or not (hint.command or hint.pip_command):
            lines.append(tr("No package-manager command is known for this Linux distribution."))
        if spec.homepage:
            lines.append(f"{tr('Project')}: {spec.homepage}")

        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Information)
        dialog.setWindowTitle(tr("Install help for {name}").format(name=spec.name))
        dialog.setText("\n".join(lines))
        dialog.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
        dialog.exec()

    def _dependencies(self) -> QWidget:
        frame, layout = self._section(tr("System dependencies"))
        status_map = {status.id: status for status in (self.services.deps.cached(spec.id) for spec in self.services.deps.specs()) if status}
        check_on_startup = bool(self.services.config.get("app", "startup.check_dependencies", True))
        for spec in self.services.deps.specs():
            status = status_map.get(spec.id)
            if status is None:
                text = tr("Checking…") if check_on_startup else tr("Not checked")
                role = "badge"
            elif status.available:
                text, role = status.version or tr("Installed"), "badge-ok"
            else:
                text, role = tr("Not found"), "badge-warn"
            line = QHBoxLayout()
            line.addWidget(QLabel(spec.name), 1)
            line.addWidget(badge(text, role))
            if status is not None and not status.available:
                help_button = make_button(tr("Install help"), variant="ghost")
                help_button.setToolTip(tr("Show copyable installation instructions."))
                help_button.setAccessibleName(tr("Install help for {name}").format(name=spec.name))
                hint = self.services.deps.install_hint(spec.id)
                help_button.clicked.connect(
                    lambda _checked=False, dependency=spec, install_hint=hint: self._show_dependency_help(
                        dependency, install_hint
                    )
                )
                line.addWidget(help_button)
            layout.addLayout(line)
        return frame

    def _check_dependencies(self) -> None:
        if self._deps_checked:
            return
        self._deps_checked = True
        if not bool(self.services.config.get("app", "startup.check_dependencies", True)):
            return
        if self.services.deps.is_checked():
            return
        self.tasks.submit(self.services.deps.check_all, lambda _result, error: self._dependency_result(error))

    def _dependency_result(self, error: Exception | None) -> None:
        if error is not None:
            log.warning("Dependency check failed: %s", error)
            return
        self.refresh()
