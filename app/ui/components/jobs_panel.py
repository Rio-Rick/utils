"""Dockable queue and job status panel."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDockWidget,
    QFrame,
    QHBoxLayout,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from app.core.job_manager import JobManager
from app.core.jobs import Job, JobState
from app.ui import icons
from app.ui.components.common import badge, make_button, text_label
from app.ui.i18n import tr


class JobCard(QFrame):
    """Live summary of a single queued job."""

    def __init__(self, job: Job, manager: JobManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("card", "true")
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(7)
        top = QHBoxLayout()
        name = text_label(job.title or job.tool.name, role="heading")
        name.setToolTip(job.tool.id)
        top.addWidget(name, 1)
        state = badge(job.state.label)
        top.addWidget(state)
        root.addLayout(top)
        root.addWidget(text_label(job.summary(), role="muted"))
        progress = QProgressBar()
        progress.setRange(0, 100)
        progress.setValue(round(job.progress * 100))
        progress.setProperty("state", job.state.value)
        progress.setTextVisible(False)
        root.addWidget(progress)
        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        if job.state in (JobState.RUNNING, JobState.QUEUED):
            action = make_button(tr("Resume") if job.paused else tr("Pause"), variant="ghost",
                                 icon=icons.icon("play" if job.paused else "pause", 15))
            action.clicked.connect(lambda: manager.resume(job.id) if job.paused else manager.pause(job.id))
            buttons.addWidget(action)
            cancel = make_button(tr("Cancel"), variant="ghost", icon=icons.icon("stop", 15))
            cancel.clicked.connect(lambda: manager.cancel(job.id))
            buttons.addWidget(cancel)
        if job.failed and job.finished:
            retry = make_button(tr("Retry failed"), variant="ghost", icon=icons.icon("refresh", 15))
            retry.clicked.connect(lambda: manager.retry(job.id))
            buttons.addWidget(retry)
        if job.finished:
            remove = make_button(tr("Remove"), variant="ghost", icon=icons.icon("trash", 15))
            remove.clicked.connect(lambda: manager.remove(job.id))
            buttons.addWidget(remove)
        log_button = make_button(tr("Log"), variant="ghost")
        log_button.clicked.connect(lambda: self._show_log(job))
        buttons.addWidget(log_button)
        buttons.addStretch(1)
        root.addLayout(buttons)
        if job.state is JobState.PAUSED:
            self.setToolTip(tr("Processing is paused"))

    def _show_log(self, job: Job) -> None:
        dialog = QFrame(self.window(), Qt.WindowType.Dialog)
        dialog.setWindowTitle(tr("Job log · {name}").format(name=job.title or job.tool.name))
        dialog.resize(640, 380)
        layout = QVBoxLayout(dialog)
        layout.addWidget(text_label(job.summary(), role="muted"))
        log = QPlainTextEdit()
        log.setReadOnly(True)
        log.setPlainText("\n".join(job.log))
        layout.addWidget(log, 1)
        close = QPushButton(tr("Close"))
        close.clicked.connect(dialog.close)
        layout.addWidget(close, alignment=Qt.AlignmentFlag.AlignRight)
        dialog.show()


class JobsPanel(QDockWidget):
    """Persistent dock showing queue progress and controls."""

    def __init__(self, manager: JobManager, parent: QWidget | None = None) -> None:
        super().__init__(tr("Jobs"), parent)
        self.manager = manager
        self.setObjectName("JobsPanel")
        self.setAllowedAreas(Qt.DockWidgetArea.RightDockWidgetArea | Qt.DockWidgetArea.BottomDockWidgetArea)
        self.setMinimumWidth(280)
        self.setMinimumHeight(180)
        self.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetMovable
            | QDockWidget.DockWidgetFeature.DockWidgetFloatable
            | QDockWidget.DockWidgetFeature.DockWidgetClosable
        )
        self._content = QWidget()
        root = QVBoxLayout(self._content)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)
        header = QHBoxLayout()
        self._count = text_label(tr("No active jobs"), role="muted")
        header.addWidget(self._count, 1)
        self._start = QPushButton(tr("Start queue"))
        self._start.setProperty("variant", "primary")
        self._start.clicked.connect(manager.start_queue)
        header.addWidget(self._start)
        pause = QPushButton(tr("Pause all"))
        pause.setProperty("variant", "ghost")
        pause.clicked.connect(manager.pause_all)
        header.addWidget(pause)
        cancel = QPushButton(tr("Cancel all"))
        cancel.setProperty("variant", "ghost")
        cancel.clicked.connect(manager.cancel_all)
        header.addWidget(cancel)
        root.addLayout(header)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._list = QWidget()
        self._list_layout = QVBoxLayout(self._list)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(8)
        self._list_layout.addStretch(1)
        self._scroll.setWidget(self._list)
        root.addWidget(self._scroll, 1)
        footer = QHBoxLayout()
        footer.addStretch(1)
        clear = QPushButton(tr("Clear finished"))
        clear.setProperty("variant", "ghost")
        clear.clicked.connect(manager.clear_finished)
        footer.addWidget(clear)
        root.addLayout(footer)
        self.setWidget(self._content)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(80)
        self._timer.timeout.connect(self.refresh)
        manager.job_added.connect(self._schedule)
        manager.job_changed.connect(self._schedule)
        manager.job_finished.connect(self._schedule)
        manager.job_removed.connect(self._schedule)
        manager.activity_changed.connect(self._schedule)
        self.refresh()

    def _schedule(self, *_args) -> None:
        self._timer.start()

    def refresh(self) -> None:
        while self._list_layout.count() > 1:
            item = self._list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        jobs = self.manager.jobs()
        active = len(self.manager.active_jobs())
        self._count.setText(
            tr("{n} active job(s)").format(n=active) if active else tr("No active jobs")
        )
        self._start.setVisible(self.manager.held)
        for job in reversed(jobs[-60:]):
            self._list_layout.insertWidget(0, JobCard(job, self.manager, self._list))
        if not jobs:
            self._list_layout.insertWidget(0, text_label(tr("Jobs you start will appear here."), role="muted"))
