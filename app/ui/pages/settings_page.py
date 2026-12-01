"""Configuration management page."""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from app.core.config_schema import ConfigError, ConfigIssue
from app.core.services import Services
from app.ui.components.common import banner, make_button, page_header, text_label
from app.ui.components.option_form import OptionForm
from app.ui.components.worker import BackgroundTasks
from app.ui.i18n import tr

log = logging.getLogger(__name__)

_CORE_TITLES = {
    "app": "Application",
    "ui": "User interface",
    "processing": "Processing",
    "advanced": "Advanced",
    "shortcuts": "Keyboard shortcuts",
    "plugins": "Tools & plugins",
}


class SettingsPage(QWidget):
    """Edit effective configuration through forms, with import/export/validation."""

    notify = Signal(str, str)

    def __init__(
        self,
        services: Services,
        tasks: BackgroundTasks,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.services = services
        self.tasks = tasks
        self._active_domain = ""
        self._form: OptionForm | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)
        actions = [
            make_button(tr("Import"), variant="ghost"),
            make_button(tr("Export"), variant="ghost"),
            make_button(tr("Validate"), variant="ghost"),
            make_button(tr("Restore defaults"), variant="ghost"),
        ]
        actions[0].clicked.connect(self.import_config)
        actions[1].clicked.connect(self.export_config)
        actions[2].clicked.connect(self.validate_config)
        actions[3].clicked.connect(self.restore_defaults)
        root.addWidget(page_header(tr("Settings"), tr("Configure the toolkit without editing YAML files."), actions))
        root.addWidget(
            banner(
                tr("Settings are saved as user overrides. Imported files are merged safely; machine-specific "
                   "paths, environment variables and custom arguments are skipped."),
                "info",
            )
        )

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        self.domains = QListWidget()
        self.domains.setMinimumWidth(190)
        self.domains.setMaximumWidth(260)
        split.addWidget(self.domains)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(10)
        self._heading = text_label("", role="heading")
        content_layout.addWidget(self._heading)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._form_host = QWidget()
        self._form_layout = QVBoxLayout(self._form_host)
        self._form_layout.setContentsMargins(0, 0, 0, 0)
        self._scroll.setWidget(self._form_host)
        content_layout.addWidget(self._scroll, 1)
        controls = QHBoxLayout()
        self._reset_domain = make_button(tr("Reset section"), variant="ghost")
        self._reset_domain.clicked.connect(self.reset_domain)
        controls.addWidget(self._reset_domain)
        controls.addStretch(1)
        self._save = make_button(tr("Save changes"), variant="primary")
        self._save.clicked.connect(self.save_domain)
        controls.addWidget(self._save)
        content_layout.addLayout(controls)
        self._problems = QPlainTextEdit()
        self._problems.setReadOnly(True)
        self._problems.setPlaceholderText(tr("Validation issues appear here."))
        self._problems.setMaximumHeight(120)
        content_layout.addWidget(self._problems)
        split.addWidget(content)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([220, 900])
        root.addWidget(split, 1)

        self.domains.currentItemChanged.connect(self._select_domain)
        self._populate_domains()
        if self.domains.count():
            self.domains.setCurrentRow(0)

    def _domain_title(self, domain: str) -> str:
        return _CORE_TITLES.get(domain) or self.services.plugins.domain_titles().get(domain, domain.replace("_", " ").title())

    def _populate_domains(self) -> None:
        current = self._active_domain
        self.domains.blockSignals(True)
        self.domains.clear()
        domains = self.services.config.domains()
        for domain in domains:
            item = QListWidgetItem(self._domain_title(domain))
            item.setData(Qt.ItemDataRole.UserRole, domain)
            self.domains.addItem(item)
        row = next((i for i in range(self.domains.count())
                    if self.domains.item(i).data(Qt.ItemDataRole.UserRole) == current), 0)
        self.domains.setCurrentRow(row)
        self.domains.blockSignals(False)
        self._load_domain(self.domains.item(row).data(Qt.ItemDataRole.UserRole) if self.domains.count() else "")

    def _select_domain(self, item: QListWidgetItem | None, _previous: QListWidgetItem | None) -> None:
        if item is not None:
            self._load_domain(item.data(Qt.ItemDataRole.UserRole))

    def _load_domain(self, domain: str) -> None:
        self._active_domain = domain
        while self._form_layout.count():
            item = self._form_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self._form = None
        if not domain:
            self._heading.setText(tr("No settings domains are registered."))
            return
        self._heading.setText(self._domain_title(domain))
        settings = self.services.config.settings(domain)
        values = self.services.config.section(domain)
        self._form = OptionForm(
            settings,
            values,
            advanced_visible=bool(self.services.config.get("ui", "show_advanced", False)),
        )
        self._form_layout.addWidget(self._form)
        self._form_layout.addStretch(1)
        errors = self.services.config.issues(domain)
        if errors:
            self._show_issues(errors)

    def save_domain(self) -> None:
        if not self._form or not self._active_domain:
            return
        try:
            values = self._form.values()
            current = self.services.config.section(self._active_domain)
            changed = {key: value for key, value in values.items() if value != current.get(key)}
            if changed:
                self.services.config.set_many(self._active_domain, changed)
        except (ValueError, ConfigError) as exc:
            self.notify.emit(tr("Settings were not saved: {error}").format(error=exc), "bad")
            return
        self.notify.emit(tr("Settings saved."), "success")
        self._load_domain(self._active_domain)

    def reset_domain(self) -> None:
        if not self._active_domain:
            return
        answer = QMessageBox.question(
            self,
            tr("Reset section"),
            tr("Remove all user overrides in {domain}?").format(domain=self._domain_title(self._active_domain)),
            QMessageBox.StandardButton.Reset | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Reset:
            return
        try:
            self.services.config.reset(self._active_domain)
        except ConfigError as exc:
            self.notify.emit(tr("Could not reset settings: {error}").format(error=exc), "bad")
            return
        self._load_domain(self._active_domain)
        self.notify.emit(tr("Section restored to its defaults."), "success")

    def validate_config(self) -> None:
        self._problems.setPlainText(tr("Validating configuration…"))

        def validate() -> list[ConfigIssue]:
            return self.services.config.validate(check_paths=True)

        self.tasks.submit(validate, self._validation_finished)

    def _validation_finished(self, issues, error: Exception | None) -> None:
        if error is not None:
            log.error("Configuration validation failed: %s", error)
            self._problems.setPlainText(str(error))
            self.notify.emit(tr("Configuration validation failed."), "bad")
            return
        self._show_issues(issues)
        errors = sum(issue.severity == "error" for issue in issues)
        warnings = sum(issue.severity == "warning" for issue in issues)
        if errors or warnings:
            self.notify.emit(tr("Validation found {errors} error(s) and {warnings} warning(s).").format(
                errors=errors, warnings=warnings
            ), "warn" if not errors else "bad")
        else:
            self.notify.emit(tr("Configuration is valid."), "success")

    def _show_issues(self, issues: list[ConfigIssue]) -> None:
        if not issues:
            self._problems.setPlainText(tr("No configuration issues found."))
            return
        self._problems.setPlainText("\n".join(str(issue) for issue in issues))

    def import_config(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, tr("Import configuration"), str(Path.home()), tr("YAML files (*.yaml *.yml);;All files (*)"))
        if not path:
            return
        try:
            report = self.services.config.import_bundle(Path(path), mode="merge", allow_sensitive=False)
        except ConfigError as exc:
            QMessageBox.critical(self, tr("Import failed"), str(exc))
            return
        self._populate_domains()
        details = []
        if report.skipped_sensitive:
            details.append(tr("{n} sensitive setting(s) skipped.").format(n=len(report.skipped_sensitive)))
        details.extend(str(issue) for issue in report.issues)
        QMessageBox.information(
            self,
            tr("Configuration imported"),
            tr("{n} setting(s) imported.").format(n=len(report.applied))
            + ("\n\n" + "\n".join(details) if details else ""),
        )

    def export_config(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, tr("Export configuration"), str(Path.home() / "toolkit-config.yaml"), tr("YAML files (*.yaml)")
        )
        if not path:
            return
        target = Path(path)
        if target.suffix.lower() not in {".yaml", ".yml"}:
            target = target.with_suffix(".yaml")
        try:
            self.services.config.export_bundle(target, include_defaults=False, include_sensitive=False)
        except ConfigError as exc:
            QMessageBox.critical(self, tr("Export failed"), str(exc))
            return
        self.notify.emit(tr("Configuration exported to {path}.").format(path=target), "success")

    def restore_defaults(self) -> None:
        answer = QMessageBox.question(
            self,
            tr("Restore factory defaults"),
            tr("All user configuration overrides will be removed. A backup is created first. Continue?"),
            QMessageBox.StandardButton.Reset | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Reset:
            return
        try:
            backup = self.services.config.reset_all()
        except ConfigError as exc:
            self.notify.emit(tr("Could not restore defaults: {error}").format(error=exc), "bad")
            return
        self._populate_domains()
        self.notify.emit(
            tr("Factory defaults restored.") + (f" {tr('Backup')}: {backup}" if backup else ""),
            "success",
        )
