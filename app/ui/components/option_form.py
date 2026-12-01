"""Schema-driven settings form for tools and application settings."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QDoubleSpinBox,
    QGroupBox,
    QHBoxLayout,
    QKeySequenceEdit,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.core.config_schema import Kind, Setting
from app.ui.i18n import tr


class OptionForm(QWidget):
    """Render a sequence of :class:`Setting` objects as validated Qt controls."""

    values_changed = Signal(dict)

    def __init__(
        self,
        settings: Sequence[Setting],
        values: Mapping[str, Any] | None = None,
        *,
        advanced_visible: bool = False,
        choices_provider=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = tuple(settings)
        self._values = dict(values or {})
        self._choices_provider = choices_provider
        self._widgets: dict[str, QWidget] = {}
        self._rows: dict[str, QWidget] = {}
        self._field_errors: dict[str, QLabel] = {}
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(0, 0, 0, 0)
        self._root.setSpacing(10)

        basic = [setting for setting in self._settings if not setting.advanced]
        advanced = [setting for setting in self._settings if setting.advanced]
        self._add_groups(basic, self._root)
        self._advanced_toggle: QToolButton | None = None
        self._advanced_box: QWidget | None = None
        if advanced:
            toggle = QToolButton()
            toggle.setText(tr("Advanced settings"))
            toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            toggle.setArrowType(Qt.ArrowType.DownArrow if advanced_visible else Qt.ArrowType.RightArrow)
            toggle.setCheckable(True)
            toggle.setChecked(advanced_visible)
            toggle.setProperty("segment", True)
            toggle.toggled.connect(self._set_advanced)
            self._root.addWidget(toggle, alignment=Qt.AlignmentFlag.AlignLeft)
            self._advanced_toggle = toggle
            advanced_box = QWidget()
            advanced_layout = QVBoxLayout(advanced_box)
            advanced_layout.setContentsMargins(0, 0, 0, 0)
            advanced_layout.setSpacing(10)
            self._add_groups(advanced, advanced_layout)
            advanced_box.setVisible(advanced_visible)
            self._root.addWidget(advanced_box)
            self._advanced_box = advanced_box
        self._root.addStretch(1)
        self._update_visibility()

    @property
    def settings(self) -> tuple[Setting, ...]:
        return self._settings

    def _add_groups(self, settings: Sequence[Setting], layout: QVBoxLayout) -> None:
        grouped: dict[str, list[Setting]] = defaultdict(list)
        for setting in settings:
            grouped[setting.group or tr("General")].append(setting)
        for title, items in grouped.items():
            box = QGroupBox(title)
            form = QFormLayout(box)
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
            form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
            form.setHorizontalSpacing(14)
            form.setVerticalSpacing(9)
            for setting in items:
                row, control = self._make_control(setting)
                self._rows[setting.key] = row
                self._widgets[setting.key] = control
                help_text = setting.help
                if setting.constraints():
                    help_text = f"{help_text}\n\n{setting.constraints()}" if help_text else setting.constraints()
                row.setToolTip(help_text)
                if setting.kind is Kind.BOOL:
                    form.addRow(row)
                else:
                    form.addRow(setting.label, row)
                error = QLabel()
                error.setProperty("role", "error")
                error.setWordWrap(True)
                error.hide()
                form.addRow("", error)
                self._field_errors[setting.key] = error
                self._connect_control(setting, control)
            layout.addWidget(box)

    def _make_control(self, setting: Setting) -> tuple[QWidget, QWidget]:
        value = self._values.get(setting.key, setting.default_value())
        kind = setting.kind
        if kind is Kind.BOOL:
            control = QCheckBox(setting.label)
            control.setChecked(bool(value))
            return control, control
        if kind is Kind.CHOICE:
            control = QComboBox()
            choices = setting.choices
            if self._choices_provider is not None:
                choices = self._choices_provider(setting.key) or choices
            for choice in choices:
                control.addItem(setting.label_for(choice), choice)
            index = control.findData(str(value))
            if index < 0:
                index = control.findText(str(value), Qt.MatchFlag.MatchFixedString)
            if index >= 0:
                control.setCurrentIndex(index)
            return control, control
        if kind is Kind.INT:
            control = QSpinBox()
            control.setRange(
                int(setting.minimum) if setting.minimum is not None else -2_147_483_648,
                int(setting.maximum) if setting.maximum is not None else 2_147_483_647,
            )
            control.setValue(int(value))
            if setting.unit:
                control.setSuffix(f" {setting.unit}")
            return control, control
        if kind is Kind.FLOAT:
            control = QDoubleSpinBox()
            control.setDecimals(3)
            control.setRange(
                float(setting.minimum) if setting.minimum is not None else -1e12,
                float(setting.maximum) if setting.maximum is not None else 1e12,
            )
            control.setValue(float(value))
            if setting.unit:
                control.setSuffix(f" {setting.unit}")
            return control, control
        if kind is Kind.SHORTCUT:
            control = QKeySequenceEdit(QKeySequence(str(value)))
            return control, control
        if kind in (Kind.TEXT, Kind.LIST, Kind.MAP):
            control = QPlainTextEdit()
            control.setMinimumHeight(72 if kind is Kind.MAP else 56)
            if kind is Kind.MAP:
                control.setPlainText(json.dumps(value or {}, ensure_ascii=False, indent=2))
            elif kind is Kind.LIST:
                control.setPlainText("\n".join(str(item) for item in (value or [])))
            else:
                control.setPlainText(str(value or ""))
            if kind is Kind.TEXT:
                control.setMaximumHeight(125)
            return control, control
        line = QLineEdit(str(value or ""))
        if kind is Kind.COLOR:
            container = QWidget()
            row = QHBoxLayout(container)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            swatch = QPushButton()
            swatch.setFixedWidth(42)
            swatch.setToolTip(tr("Choose colour"))
            swatch.clicked.connect(lambda: self._choose_color(line))
            row.addWidget(line, 1)
            row.addWidget(swatch)
            line.textChanged.connect(lambda text: swatch.setStyleSheet(
                f"background: {text};" if text else ""
            ))
            swatch.setStyleSheet(f"background: {line.text()};" if line.text() else "")
            return container, line
        if kind in (Kind.PATH, Kind.DIR, Kind.FILE):
            container = QWidget()
            row = QHBoxLayout(container)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            browse = QPushButton(tr("Browse…"))
            browse.clicked.connect(lambda: self._browse(line, kind))
            row.addWidget(line, 1)
            row.addWidget(browse)
            return container, line
        return line, line

    def _connect_control(self, setting: Setting, control: QWidget) -> None:
        if isinstance(control, QCheckBox):
            control.toggled.connect(self._changed)
        elif isinstance(control, QComboBox):
            control.currentIndexChanged.connect(self._changed)
        elif isinstance(control, (QSpinBox, QDoubleSpinBox)):
            control.valueChanged.connect(self._changed)
        elif isinstance(control, QKeySequenceEdit):
            control.keySequenceChanged.connect(self._changed)
        elif isinstance(control, QPlainTextEdit):
            control.textChanged.connect(self._changed)
        elif isinstance(control, QLineEdit):
            control.textChanged.connect(self._changed)

    def _choose_color(self, line: QLineEdit) -> None:
        from PySide6.QtGui import QColor

        color = QColorDialog.getColor(QColor(line.text()), self, tr("Choose colour"))
        if color.isValid():
            line.setText(color.name())

    def _browse(self, line: QLineEdit, kind: Kind) -> None:
        current = line.text()
        if kind is Kind.DIR:
            selected = QFileDialog.getExistingDirectory(self, tr("Choose folder"), current)
        else:
            selected, _ = QFileDialog.getOpenFileName(self, tr("Choose file"), current)
        if selected:
            line.setText(selected)

    def _read(self, setting: Setting) -> Any:
        widget = self._widgets[setting.key]
        if isinstance(widget, QCheckBox):
            return widget.isChecked()
        if isinstance(widget, QComboBox):
            return widget.currentData()
        if isinstance(widget, QSpinBox):
            return widget.value()
        if isinstance(widget, QDoubleSpinBox):
            return widget.value()
        if isinstance(widget, QKeySequenceEdit):
            return widget.keySequence().toString()
        if isinstance(widget, QPlainTextEdit):
            text = widget.toPlainText()
            if setting.kind is Kind.MAP:
                return json.loads(text or "{}")
            if setting.kind is Kind.LIST:
                return [line.strip() for line in text.splitlines() if line.strip()]
            return text
        if isinstance(widget, QLineEdit):
            return widget.text()
        return setting.default_value()

    def values(self, *, validate: bool = True) -> dict[str, Any]:
        """Return the controls' current values; optionally coerce and validate each one."""
        values: dict[str, Any] = {}
        errors: list[str] = []
        for setting in self._settings:
            try:
                raw = self._read(setting)
                values[setting.key] = setting.coerce(raw) if validate else raw
                self._show_error(setting.key, "")
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                message = str(exc)
                self._show_error(setting.key, message)
                errors.append(f"{setting.label}: {message}")
        if errors:
            raise ValueError("\n".join(errors))
        return values

    def set_values(self, values: Mapping[str, Any]) -> None:
        """Update widgets without emitting a change notification."""
        for setting in self._settings:
            if setting.key not in values:
                continue
            widget = self._widgets[setting.key]
            value = values[setting.key]
            widget.blockSignals(True)
            if isinstance(widget, QCheckBox):
                widget.setChecked(bool(value))
            elif isinstance(widget, QComboBox):
                index = widget.findData(str(value))
                if index >= 0:
                    widget.setCurrentIndex(index)
            elif isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                widget.setValue(value)
            elif isinstance(widget, QKeySequenceEdit):
                widget.setKeySequence(QKeySequence(str(value)))
            elif isinstance(widget, QPlainTextEdit):
                if setting.kind is Kind.MAP:
                    widget.setPlainText(json.dumps(value or {}, ensure_ascii=False, indent=2))
                elif setting.kind is Kind.LIST:
                    widget.setPlainText("\n".join(str(item) for item in (value or [])))
                else:
                    widget.setPlainText(str(value or ""))
            elif isinstance(widget, QLineEdit):
                widget.setText(str(value or ""))
            widget.blockSignals(False)
        self._values.update(values)
        self._update_visibility()

    def _changed(self, *_args) -> None:
        self._update_visibility()
        try:
            values = self.values()
        except ValueError:
            return
        self._values = values
        self.values_changed.emit(values)

    def _update_visibility(self) -> None:
        try:
            values = self.values(validate=False)
        except Exception:
            values = dict(self._values)
        for setting in self._settings:
            row = self._rows[setting.key]
            visible = setting.is_visible(values)
            row.setVisible(visible)
            error = self._field_errors[setting.key]
            if not visible:
                error.hide()

    def _set_advanced(self, shown: bool) -> None:
        if self._advanced_box is not None:
            self._advanced_box.setVisible(shown)
        if self._advanced_toggle is not None:
            self._advanced_toggle.setArrowType(Qt.ArrowType.DownArrow if shown else Qt.ArrowType.RightArrow)

    def _show_error(self, key: str, message: str) -> None:
        label = self._field_errors.get(key)
        if label is not None:
            label.setText(message)
            label.setVisible(bool(message))
