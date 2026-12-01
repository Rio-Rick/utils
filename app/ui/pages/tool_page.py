"""Generic batch-tool page: files, options, previews and job submission."""

from __future__ import annotations

import logging
from pathlib import Path
from threading import Event
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from app.core.control import JobControl
from app.core.errors import Cancelled, ToolError
from app.core.inputs import ScanResult
from app.core.job_manager import JobManager
from app.core.services import Services
from app.tools.base import BatchTool, InputMode, WorkItem
from app.ui import icons
from app.ui.components.common import badge, make_button, page_header, text_label
from app.ui.components.drop_area import DropArea
from app.ui.components.file_table import FileTable
from app.ui.components.option_form import OptionForm
from app.ui.components.preview import PreviewPanel
from app.ui.components.worker import BackgroundTasks
from app.ui.i18n import tr

log = logging.getLogger(__name__)


class ToolPage(QWidget):
    """A usable page generated from one registered ``BatchTool``."""

    route_requested = Signal(str)
    favorite_changed = Signal(str, bool)
    activity_changed = Signal()

    def __init__(
        self,
        tool: BatchTool,
        services: Services,
        jobs: JobManager,
        tasks: BackgroundTasks,
        notify,
        *,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.tool = tool
        self.services = services
        self.jobs = jobs
        self.tasks = tasks
        self.notify = notify
        self._paths: list[Path] = []
        self._excluded: set[str] = set()
        self._scan_generation = 0
        self._preview_generation = 0
        self._preview_control: JobControl | None = None
        self._preview_requested = bool(services.config.get("ui", "preview_visible", True))
        self._scan = ScanResult()
        self._items: list[WorkItem] = []
        self._sizes: dict[str, int] = {}
        self._scan_cancel: Event | None = None
        self._last_scan_message = ""
        default_preset_id = services.presets.default_id(tool.id) if services.presets is not None else ""
        default_preset = services.presets.get(default_preset_id) if services.presets is not None and default_preset_id else None
        self._active_preset_id = default_preset.id if default_preset is not None else ""
        try:
            initial = tool.resolve_options(services, preset=default_preset.options if default_preset else None)
        except ToolError as exc:
            self._active_preset_id = ""
            initial = tool.defaults()
            self._last_scan_message = f"{exc.message}: {exc.detail or exc.hint}".strip(": ")

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)

        favorite = make_button(
            tr("Pinned") if tool.id in services.plugins.favorites() else tr("Pin tool"),
            variant="ghost",
            icon=icons.icon("star", 16),
        )
        favorite.setCheckable(True)
        favorite.setChecked(tool.id in services.plugins.favorites())
        favorite.toggled.connect(lambda checked: self._toggle_favorite(checked, favorite))
        root.addWidget(page_header(tool.name, tool.description, [favorite]))

        self._availability = QFrame()
        self._availability.setProperty("banner", "warn")
        self._availability_layout = QHBoxLayout(self._availability)
        self._availability_layout.setContentsMargins(12, 8, 12, 8)
        self._availability_text = text_label("", wrap=True)
        self._availability_layout.addWidget(self._availability_text, 1)
        self._availability.hide()
        root.addWidget(self._availability)

        split = QSplitter(Qt.Orientation.Horizontal)
        self._splitter = split
        split.setChildrenCollapsible(False)
        left = QWidget()
        left_outer = QVBoxLayout(left)
        left_outer.setContentsMargins(0, 0, 6, 0)
        left_outer.setSpacing(8)
        left_scroll = QScrollArea()
        self._left_scroll = left_scroll
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QFrame.Shape.NoFrame)
        left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        left_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        left_content = QWidget()
        self._left_content = left_content
        left_content.setMinimumWidth(0)
        left_layout = QVBoxLayout(left_content)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(12)
        left_scroll.setWidget(left_content)
        left_outer.addWidget(left_scroll, 1)
        input_panel = QWidget()
        input_layout = QVBoxLayout(input_panel)
        input_layout.setContentsMargins(0, 0, 0, 0)
        input_layout.setSpacing(12)
        self.drop = DropArea()
        self.drop.paths_dropped.connect(self.add_paths)
        self.drop.browse_files.connect(self._browse_files)
        self.drop.browse_folder.connect(self._browse_folder)
        input_layout.addWidget(self.drop)

        list_head = QHBoxLayout()
        list_head.addWidget(text_label(tr("Input files"), role="heading"))
        self._file_count = badge(tr("0 files"))
        list_head.addWidget(self._file_count)
        list_head.addStretch(1)
        self._remove = make_button(tr("Remove selected"), variant="ghost", icon=icons.icon("minus", 15))
        self._remove.clicked.connect(self._remove_selected)
        self._remove.setEnabled(False)
        list_head.addWidget(self._remove)
        self._clear = make_button(tr("Clear"), variant="ghost", icon=icons.icon("trash", 15))
        self._clear.clicked.connect(self.clear_inputs)
        self._clear.setEnabled(False)
        list_head.addWidget(self._clear)
        input_layout.addLayout(list_head)

        self.files = FileTable()
        self.files.remove_requested.connect(self._remove_items)
        self.files.notify.connect(lambda message, kind: self.notify(message, kind=kind))
        self.files.itemSelectionChanged.connect(self._selection_changed)
        self.files.cellDoubleClicked.connect(lambda *_: self._preview_timer.start())
        input_layout.addWidget(self.files, 1)
        left_layout.addWidget(input_panel)
        self._input_panel = input_panel
        if tool.input_mode is InputMode.NONE:
            self._input_panel.hide()

        self._option_header = QHBoxLayout()
        self._option_header.addWidget(text_label(tr("Processing settings"), role="heading"))
        self._option_header.addStretch(1)
        self._preset_combo = QComboBox()
        self._preset_combo.setMinimumWidth(120)
        self._preset_combo.setToolTip(tr("Choose a saved preset"))
        self._preset_combo.currentIndexChanged.connect(self._select_preset)
        self._option_header.addWidget(self._preset_combo)
        self._save_preset = make_button(tr("Save preset"), variant="ghost")
        self._save_preset.clicked.connect(self.save_preset)
        self._option_header.addWidget(self._save_preset)
        self._save_defaults = make_button(tr("Save as defaults"), variant="ghost")
        self._save_defaults.clicked.connect(self.save_defaults)
        self._option_header.addWidget(self._save_defaults)
        left_layout.addLayout(self._option_header)
        self.options = OptionForm(
            tool.options,
            initial,
            advanced_visible=bool(services.config.get("ui", "show_advanced", False)),
            choices_provider=tool.available_choices,
        )
        self.options.values_changed.connect(self._options_changed)
        self._populate_presets(self._active_preset_id)
        left_layout.addWidget(self.options)
        left_layout.addStretch(1)

        action_row = QHBoxLayout()
        self._scan_info = text_label(self._last_scan_message or tool.id, role="muted")
        self._scan_info.setWordWrap(True)
        action_row.addWidget(self._scan_info, 1)
        self._start = make_button(tr("Start processing"), variant="primary", icon=icons.icon("play", 16))
        self._start.clicked.connect(self.start_processing)
        action_row.addWidget(self._start)
        left_outer.addLayout(action_row)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(6, 0, 0, 0)
        right_layout.setSpacing(10)
        self.preview = PreviewPanel()
        right_layout.addWidget(self.preview, 1)
        self._preview_column = right
        self._update_preview_visibility()
        split.addWidget(left)
        split.addWidget(right)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        split.setSizes([650, 430])
        root.addWidget(split, 1)

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(350)
        self._preview_timer.timeout.connect(self._request_preview)
        jobs.job_added.connect(self._jobs_changed)
        jobs.item_changed.connect(self._item_changed)
        jobs.item_finished.connect(self._item_changed)
        jobs.job_finished.connect(self._jobs_changed)
        jobs.job_removed.connect(self._jobs_changed)
        self._update_controls()
        self._refresh_availability()

    def _toggle_favorite(self, favorite: bool, button) -> None:
        self.services.plugins.set_favorite(self.tool.id, favorite)
        button.setText(tr("Pinned") if favorite else tr("Pin tool"))
        self.favorite_changed.emit(self.tool.id, favorite)

    def _refresh_availability(self) -> None:
        result = self.services.plugins.availability(self.tool, probe=False)
        if result.ok:
            self._availability.hide()
            self._start.setEnabled(bool(self._items))
            return
        hints: list[str] = []
        for requirement in result.missing:
            for dep_id in requirement.split("|"):
                hint = self.services.deps.install_hint(dep_id)
                if hint is not None:
                    hints.append(hint.command)
                    if hint.pip_command:
                        hints.append(hint.pip_command)
        message = result.message
        if hints:
            message += "\n" + tr("Install suggestion (copied by the user, never run automatically):") + " " + " · ".join(dict.fromkeys(hints))
        self._availability_text.setText(message)
        self._availability.show()
        self._start.setEnabled(False)

    def set_preview_visible(self, visible: bool) -> None:
        """Show or hide the preview column."""
        self._preview_requested = visible
        self._update_preview_visibility()

    def _update_preview_visibility(self) -> None:
        visible = self._preview_requested and self.width() >= 960
        if self._preview_column.isHidden() == visible:
            self._preview_column.setVisible(visible)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "_preview_column"):
            self._update_preview_visibility()

    def add_paths(self, paths: list[str] | tuple[str, ...]) -> None:
        """Add files/folders and scan them asynchronously."""
        if self.tool.input_mode is InputMode.NONE:
            return
        for raw in paths:
            try:
                path = Path(raw).expanduser()
            except (TypeError, ValueError):
                continue
            self._excluded.discard(str(path))
            if path not in self._paths:
                self._paths.append(path)
        self._schedule_scan()

    def _browse_files(self) -> None:
        start = str(self.services.config.get("app", "directories.input", "") or Path.home())
        files, _ = QFileDialog.getOpenFileNames(self, tr("Choose input files"), start)
        if files:
            self.add_paths(files)

    def _browse_folder(self) -> None:
        start = str(self.services.config.get("app", "directories.input", "") or Path.home())
        folder = QFileDialog.getExistingDirectory(self, tr("Choose input folder"), start)
        if folder:
            self.add_paths([folder])

    def _schedule_scan(self) -> None:
        self._scan_generation += 1
        generation = self._scan_generation
        if self._scan_cancel is not None:
            self._scan_cancel.set()
        cancelled = Event()
        self._scan_cancel = cancelled
        paths = list(self._paths)
        try:
            options = self.options.values()
        except ValueError as exc:
            self._scan_info.setText(str(exc))
            self._refresh_table()
            return
        limit = int(self.services.config.get("processing", "batch_limit", 0) or 0)
        self._scan_info.setText(tr("Scanning inputs…"))

        def scan() -> tuple[ScanResult, dict[str, int]]:
            result = self.tool.expand_inputs(paths, options, limit=limit, cancelled=cancelled.is_set)
            sizes: dict[str, int] = {}
            for path in result.paths:
                if cancelled.is_set():
                    break
                try:
                    sizes[str(path)] = path.stat().st_size
                except OSError:
                    continue
            return result, sizes

        self.tasks.submit(scan, lambda result, error: self._scan_finished(generation, result, error))

    def _scan_finished(self, generation: int, result: Any, error: Exception | None) -> None:
        if generation != self._scan_generation:
            return
        if error is not None:
            if not isinstance(error, Cancelled):
                log.error(
                    "Input scan failed for %s: %s",
                    self.tool.id,
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )
                self.notify(tr("Could not scan input files: {error}").format(error=error), kind="bad")
            return
        if not isinstance(result, tuple) or len(result) != 2 or not isinstance(result[0], ScanResult):
            self.notify(tr("Input scan returned an unexpected result."), kind="bad")
            return
        result, self._sizes = result
        result.files[:] = [pair for pair in result.files if str(pair[0]) not in self._excluded]
        self._scan = result
        try:
            self._items = self.tool.make_items(result, self.options.values())
        except (ToolError, ValueError) as exc:
            self._items = []
            self._scan_info.setText(str(exc))
            self._refresh_table()
            return
        notes = []
        if result.skipped:
            notes.append(tr("{n} skipped").format(n=len(result.skipped)))
        if result.ignored:
            notes.append(tr("{n} other file(s) ignored").format(n=result.ignored))
        if result.truncated:
            notes.append(tr("Batch limit reached"))
        if result.skipped:
            notes.extend(f"{path.name}: {reason}" for path, reason in result.skipped[:2])
        if self._last_scan_message:
            notes.insert(0, self._last_scan_message)
            self._last_scan_message = ""
        self._scan_info.setText(" · ".join(notes) if notes else tr("Ready to process"))
        self._refresh_table()
        self._refresh_availability()
        self.activity_changed.emit()
        self._preview_timer.start()

    def _refresh_table(self) -> None:
        if self.tool.input_mode is InputMode.NONE:
            self._items = [WorkItem(label=self.tool.name, extra={"index": 1})]
        self.files.set_items(self._items, self._item_statuses(), self._sizes)
        count = len(self._items)
        self._file_count.setText(tr("{n} file(s)").format(n=count))
        self._remove.setEnabled(bool(self.files.selected_items()))
        self._clear.setEnabled(bool(self._paths))
        self._start.setEnabled(bool(self._items) and self.services.plugins.availability(self.tool).ok)

    def _item_statuses(self) -> dict[str, tuple[str, str]]:
        statuses: dict[str, tuple[str, str]] = {}
        for job in self.jobs.jobs():
            if job.tool.id != self.tool.id:
                continue
            for record in job.items:
                key = str(record.work.source or record.work.name)
                message = record.error.message if record.error else record.message
                statuses[key] = (record.state.label, message)
        return statuses

    def _remove_selected(self) -> None:
        self._remove_items(self.files.selected_items())

    def _remove_items(self, items: list[WorkItem]) -> None:
        for item in items:
            for path in item.sources:
                text = str(path)
                self._excluded.add(text)
                self._paths = [source for source in self._paths if str(source) != text]
        self._schedule_scan()

    def clear_inputs(self) -> None:
        self._scan_generation += 1
        self._preview_generation += 1
        self._preview_timer.stop()
        if self._scan_cancel is not None:
            self._scan_cancel.set()
        if self._preview_control is not None:
            self._preview_control.cancel()
        self._paths.clear()
        self._excluded.clear()
        self._scan = ScanResult()
        self._items.clear()
        self._sizes.clear()
        self._scan_info.setText(tr("Add files or folders to begin."))
        self.preview.show_empty(tr("Select an input file to preview the result."))
        self._refresh_table()
        self.activity_changed.emit()

    def _selection_changed(self) -> None:
        self._remove.setEnabled(bool(self.files.selected_items()))
        self._preview_timer.start()

    def _options_changed(self, values: dict[str, Any]) -> None:
        manager = self.services.presets
        if self._active_preset_id and manager is not None:
            selected = manager.get(self._active_preset_id)
            if selected is None:
                self._active_preset_id = ""
            else:
                try:
                    expected = self.tool.resolve_options(self.services, preset=selected.options)
                except (ToolError, ValueError):
                    expected = {}
                if values != expected:
                    self._active_preset_id = ""
            if not self._active_preset_id:
                self._preset_combo.blockSignals(True)
                self._preset_combo.setCurrentIndex(0)
                self._preset_combo.blockSignals(False)
        self._preview_timer.start()
        if self._paths:
            self._schedule_scan()

    def _populate_presets(self, selected_id: str = "") -> None:
        self._preset_combo.blockSignals(True)
        self._preset_combo.clear()
        self._preset_combo.addItem(tr("Tool defaults"), "")
        manager = self.services.presets
        if manager is not None:
            for preset in manager.list(self.tool.id):
                self._preset_combo.addItem(preset.name, preset.id)
        selected_index = self._preset_combo.findData(selected_id)
        self._preset_combo.setCurrentIndex(max(0, selected_index))
        self._preset_combo.setToolTip(self._preset_combo.currentText())
        self._preset_combo.blockSignals(False)

    def _select_preset(self, _index: int) -> None:
        self._preset_combo.setToolTip(self._preset_combo.currentText())
        manager = self.services.presets
        preset_id = str(self._preset_combo.currentData() or "")
        preset = manager.get(preset_id) if manager is not None and preset_id else None
        try:
            values = (
                self.tool.resolve_options(self.services, preset=preset.options)
                if preset is not None
                else self.tool.resolve_options(self.services)
            )
        except (ToolError, ValueError) as exc:
            self.notify(tr("Could not apply preset: {error}").format(error=exc), kind="bad")
            return
        self._active_preset_id = preset.id if preset is not None else ""
        self.options.set_values(values)
        self._options_changed(values)

    def save_preset(self) -> None:
        """Store the current validated settings as a reusable user preset."""
        manager = self.services.presets
        if manager is None:
            self.notify(tr("Preset storage is unavailable."), kind="bad")
            return
        name, accepted = QInputDialog.getText(self, tr("Save preset"), tr("Preset name"))
        if not accepted:
            return
        try:
            preset = manager.create(self.tool, name, self.options.values())
        except (ToolError, ValueError) as exc:
            self.notify(tr("Could not save preset: {error}").format(error=exc), kind="bad")
            return
        self._active_preset_id = preset.id
        self._populate_presets(preset.id)
        self.notify(tr("Preset saved."), kind="success")

    def _request_preview(self) -> None:
        if self.tool.preview == "none":
            self.preview.show_empty(tr("Preview is not available for this tool."))
            return
        items = self.files.selected_items()
        if not items:
            items = self._items[:1]
        source = items[0].source if items else None
        if source is None or not source.is_file():
            self.preview.show_empty(tr("Select an input file to preview the result."))
            return
        try:
            options = self.tool.resolve_options(self.services, overrides=self.options.values())
        except (ToolError, ValueError) as exc:
            self.preview.show_error(str(exc))
            return
        self._preview_generation += 1
        generation = self._preview_generation
        if self._preview_control is not None:
            self._preview_control.cancel()
        control = JobControl()
        self._preview_control = control
        self.preview.show_empty(tr("Preparing preview…"))

        def build():
            return self.tool.make_preview(source, options, self.services, control)

        self.tasks.submit(build, lambda result, error: self._preview_finished(generation, result, error))

    def _preview_finished(self, generation: int, result: Any, error: Exception | None) -> None:
        if generation != self._preview_generation:
            return
        if error is not None:
            if isinstance(error, Cancelled):
                return
            log.info("Preview failed for %s: %s", self.tool.id, error)
            self.preview.show_error(str(error))
            return
        if result is None:
            self.preview.show_empty(tr("This tool has no preview for the selected file."))
        else:
            self.preview.show_preview(result)

    def start_processing(self) -> None:
        """Validate current options and submit the selected batch to the background queue."""
        if not self._items:
            self.notify(tr("Add one or more compatible files first."), kind="warn")
            return
        try:
            values = self.options.values()
            options = self.tool.resolve_options(self.services, overrides=values)
            manager = self.services.presets
            selected = manager.get(self._active_preset_id) if manager is not None and self._active_preset_id else None
            job = self.jobs.submit(
                self.tool,
                self._items,
                options,
                title=self.tool.name,
                preset=selected.name if selected is not None else "",
            )
        except (ToolError, ValueError) as exc:
            self.notify(str(exc), kind="bad")
            return
        self.notify(tr("Queued {count} item(s) for {name}.").format(count=job.total, name=self.tool.name), kind="success")
        self.activity_changed.emit()
        self._refresh_table()

    def save_defaults(self) -> None:
        """Save only settings that differ from this tool's effective current configuration."""
        try:
            values = self.options.values()
            changed: dict[str, Any] = {}
            for setting in self.tool.options:
                key = f"{self.tool.config_section}.{setting.key}" if self.tool.config_section else setting.key
                if values[setting.key] != self.services.config.get(self.tool.config_domain, key):
                    changed[key] = values[setting.key]
            if changed:
                self.services.config.set_many(self.tool.config_domain, changed)
        except (ToolError, ValueError) as exc:
            self.notify(tr("Settings were not saved: {error}").format(error=exc), kind="bad")
            return
        self.notify(tr("Tool defaults saved."), kind="success")

    def _jobs_changed(self, *_args) -> None:
        self._refresh_table()
        self.activity_changed.emit()

    def _item_changed(self, job_id: int, index: int) -> None:
        job = self.jobs.job(job_id)
        if job is not None and job.tool.id == self.tool.id:
            self._refresh_table()
            self.activity_changed.emit()

    def _update_controls(self) -> None:
        self._refresh_table()

    def closeEvent(self, event) -> None:
        self._scan_generation += 1
        self._preview_generation += 1
        if self._scan_cancel is not None:
            self._scan_cancel.set()
        if self._preview_control is not None:
            self._preview_control.cancel()
        super().closeEvent(event)
