"""Create, edit, import and export reusable tool presets."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from app.core.errors import ToolError
from app.core.preset_manager import Preset, PresetError
from app.core.services import Services
from app.tools.base import Tool
from app.ui.components.common import banner, make_button, page_header, text_label
from app.ui.components.option_form import OptionForm
from app.ui.i18n import tr


class PresetsPage(QWidget):
    """Manage shipped and user-created presets for every enabled tool."""

    notify = Signal(str, str)

    def __init__(self, services: Services, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.services = services
        self._selected: Preset | None = None
        self._tool: Tool | None = None
        self._form: OptionForm | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)
        new_button = make_button(tr("New preset"), variant="primary")
        new_button.clicked.connect(self.create_preset)
        import_button = make_button(tr("Import"), variant="ghost")
        import_button.clicked.connect(self.import_presets)
        root.addWidget(page_header(tr("Presets"), tr("Save and reuse settings for any tool."), [new_button, import_button]))
        self._warning = banner("", "warn")
        self._warning.hide()
        root.addWidget(self._warning)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        self._list = QListWidget()
        self._list.setMinimumWidth(220)
        self._list.currentItemChanged.connect(self._select_preset)
        split.addWidget(self._list)

        editor = QWidget()
        editor_layout = QVBoxLayout(editor)
        editor_layout.setContentsMargins(0, 0, 0, 0)
        editor_layout.setSpacing(10)
        self._tools = QComboBox()
        for tool in services.plugins.all_tools():
            if isinstance(tool, Tool):
                self._tools.addItem(tool.name, tool.id)
        self._tools.currentIndexChanged.connect(self._tool_changed)
        editor_layout.addWidget(self._tools)
        self._name = QLineEdit()
        self._name.setPlaceholderText(tr("Preset name"))
        editor_layout.addWidget(self._name)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._editor_host = QWidget()
        self._editor_layout = QVBoxLayout(self._editor_host)
        self._editor_layout.setContentsMargins(0, 0, 0, 0)
        self._scroll.setWidget(self._editor_host)
        editor_layout.addWidget(self._scroll, 1)

        actions = QHBoxLayout()
        self._duplicate = make_button(tr("Duplicate"), variant="ghost")
        self._duplicate.clicked.connect(self.duplicate_preset)
        actions.addWidget(self._duplicate)
        self._default = make_button(tr("Set as default"), variant="ghost")
        self._default.clicked.connect(self.set_default)
        actions.addWidget(self._default)
        self._delete = make_button(tr("Delete"), variant="ghost")
        self._delete.clicked.connect(self.delete_preset)
        actions.addWidget(self._delete)
        self._export = make_button(tr("Export"), variant="ghost")
        self._export.clicked.connect(self.export_preset)
        actions.addWidget(self._export)
        actions.addStretch(1)
        self._save = make_button(tr("Save changes"), variant="primary")
        self._save.clicked.connect(self.save_preset)
        actions.addWidget(self._save)
        editor_layout.addLayout(actions)
        split.addWidget(editor)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([280, 900])
        root.addWidget(split, 1)

        manager = services.presets
        if manager is None:
            self._warning.setText(tr("Preset storage is unavailable."))
            self._warning.show()
            self._set_actions(False)
        elif manager.load_error:
            self._warning.setText(tr("User presets could not be loaded and were left unchanged: {error}").format(error=manager.load_error))
            self._warning.show()
        if self._tools.count():
            self._tool_changed()
        else:
            self._editor_layout.addWidget(text_label(tr("No tools are available."), role="muted"))

    def _tool_changed(self, *_args) -> None:
        tool_id = str(self._tools.currentData() or "")
        self._tool = self.services.plugins.get(tool_id)
        self._selected = None
        self._list.blockSignals(True)
        self._list.clear()
        manager = self.services.presets
        presets = manager.list(tool_id) if manager is not None and tool_id else []
        for preset in presets:
            labels = [preset.name]
            if preset.builtin:
                labels.append(tr("Built-in"))
            if preset.is_default:
                labels.append(tr("Default"))
            item = QListWidgetItem(" · ".join(labels))
            item.setData(Qt.ItemDataRole.UserRole, preset.id)
            self._list.addItem(item)
        self._list.blockSignals(False)
        if self._list.count():
            self._list.setCurrentRow(0)
        else:
            self._show_editor(None)

    def _select_preset(self, item: QListWidgetItem | None, _previous: QListWidgetItem | None) -> None:
        preset_id = str(item.data(Qt.ItemDataRole.UserRole)) if item is not None else ""
        manager = self.services.presets
        self._selected = manager.get(preset_id) if manager and preset_id else None
        self._show_editor(self._selected)

    def _show_editor(self, preset: Preset | None) -> None:
        self._selected = preset
        while self._editor_layout.count():
            item = self._editor_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self._form = None
        if self._tool is None:
            self._name.clear()
            self._set_actions(False)
            return
        if preset is None:
            self._name.clear()
            self._set_actions(False)
            self._editor_layout.addWidget(text_label(tr("Select a preset or create a new one."), role="muted"))
            return
        try:
            values = self._tool.resolve_options(self.services, preset=preset.options)
        except (ToolError, ValueError) as exc:
            self._name.setText(preset.name)
            self._set_actions(False)
            self._editor_layout.addWidget(text_label(tr("This preset is incompatible with the current tool: {error}").format(error=exc), role="error", wrap=True))
            return
        self._name.setText(preset.name)
        self._name.setEnabled(not preset.builtin)
        self._form = OptionForm(
            self._tool.options,
            values,
            advanced_visible=bool(self.services.config.get("ui", "show_advanced", False)),
            choices_provider=self._tool.available_choices,
        )
        self._form.setEnabled(not preset.builtin)
        self._editor_layout.addWidget(self._form)
        self._editor_layout.addStretch(1)
        self._tools.setEnabled(False)
        self._set_actions(True)
        self._save.setEnabled(not preset.builtin)
        self._delete.setEnabled(not preset.builtin)
        self._default.setText(tr("Default") if preset.is_default else tr("Set as default"))

    def _set_actions(self, enabled: bool) -> None:
        for button in (self._duplicate, self._default, self._delete, self._export, self._save):
            button.setEnabled(enabled)
        self._tools.setEnabled(True)

    def create_preset(self) -> None:
        if self._tool is None or self.services.presets is None:
            return
        name, accepted = QInputDialog.getText(self, tr("New preset"), tr("Preset name"))
        if not accepted:
            return
        try:
            preset = self.services.presets.create(
                self._tool,
                name,
                self._tool.resolve_options(self.services),
            )
        except (PresetError, ToolError, ValueError) as exc:
            self.notify.emit(tr("Could not create preset: {error}").format(error=exc), "bad")
            return
        self._tool_changed()
        self._select_id(preset.id)
        self.notify.emit(tr("Preset created."), "success")

    def save_preset(self) -> None:
        if self._tool is None or self._selected is None or self._form is None or self.services.presets is None:
            return
        try:
            options = self._form.values()
            preset = self.services.presets.update(
                self._selected.id,
                self._tool,
                self._name.text(),
                options,
            )
        except (PresetError, ToolError, ValueError) as exc:
            self.notify.emit(tr("Preset was not saved: {error}").format(error=exc), "bad")
            return
        self._tool_changed()
        self._select_id(preset.id)
        self.notify.emit(tr("Preset saved."), "success")

    def duplicate_preset(self) -> None:
        if self._selected is None or self.services.presets is None:
            return
        name, accepted = QInputDialog.getText(
            self,
            tr("Duplicate preset"),
            tr("New preset name"),
            text=f"{self._selected.name} copy",
        )
        if not accepted:
            return
        try:
            preset = self.services.presets.duplicate(self._selected.id, name)
        except PresetError as exc:
            self.notify.emit(tr("Could not duplicate preset: {error}").format(error=exc), "bad")
            return
        self._tool_changed()
        self._select_id(preset.id)

    def set_default(self) -> None:
        if self._selected is None or self.services.presets is None:
            return
        try:
            self.services.presets.set_default(self._selected.tool_id, self._selected.id)
        except PresetError as exc:
            self.notify.emit(tr("Could not set the default preset: {error}").format(error=exc), "bad")
            return
        preset_id = self._selected.id
        self._tool_changed()
        self._select_id(preset_id)
        self.notify.emit(tr("Default preset updated."), "success")

    def delete_preset(self) -> None:
        if self._selected is None or self.services.presets is None:
            return
        answer = QMessageBox.question(
            self,
            tr("Delete preset"),
            tr("Delete {name}?").format(name=self._selected.name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.services.presets.delete(self._selected.id)
        except PresetError as exc:
            self.notify.emit(tr("Could not delete preset: {error}").format(error=exc), "bad")
            return
        self._tool_changed()
        self.notify.emit(tr("Preset deleted."), "success")

    def import_presets(self) -> None:
        if self.services.presets is None:
            return
        filename, _ = QFileDialog.getOpenFileName(self, tr("Import presets"), str(Path.home()), tr("JSON files (*.json)"))
        if not filename:
            return
        tools = {tool.id: tool for tool in self.services.plugins.all_tools()}
        try:
            imported = self.services.presets.import_file(Path(filename), tools)
        except PresetError as exc:
            QMessageBox.critical(self, tr("Import failed"), str(exc))
            return
        self._tool_changed()
        self.notify.emit(tr("Imported {count} preset(s).").format(count=len(imported)), "success")

    def export_preset(self) -> None:
        if self._selected is None or self.services.presets is None:
            return
        filename, _ = QFileDialog.getSaveFileName(
            self,
            tr("Export preset"),
            str(Path.home() / f"{self._selected.name}.json"),
            tr("JSON files (*.json)"),
        )
        if not filename:
            return
        target = Path(filename)
        if target.suffix.lower() != ".json":
            target = target.with_suffix(".json")
        try:
            self.services.presets.export_file(self._selected.id, target)
        except PresetError as exc:
            QMessageBox.critical(self, tr("Export failed"), str(exc))
            return
        self.notify.emit(tr("Preset exported to {path}.").format(path=target), "success")

    def _select_id(self, preset_id: str) -> None:
        for row in range(self._list.count()):
            item = self._list.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == preset_id:
                self._list.setCurrentRow(row)
                return
