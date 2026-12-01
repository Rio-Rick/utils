"""Qt smoke tests for the shipped UI shell and the real Phase 1 processing path."""

from __future__ import annotations

import threading
from pathlib import Path

from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QBoxLayout, QLabel, QMessageBox, QPushButton

from app.core.config_manager import ConfigManager
from app.core.config_schema import Kind, Setting
from app.core.dependency_manager import DependencyStatus, InstallHint
from app.core.history_manager import HistoryEntry
from app.core.services import Services
from app.tools.base import Category
from app.ui.components import file_table as file_table_module
from app.ui.components.common import page_header
from app.ui.components.drop_area import DropArea
from app.ui.components.file_table import FileTable
from app.ui.components.option_form import OptionForm
from app.ui.components.worker import BackgroundTasks
from app.ui.main_window import MainWindow
from app.ui.pages import history_page as history_page_module
from app.ui.pages.catalog_page import CatalogPage
from app.ui.pages.dashboard import DashboardPage
from app.ui.pages.history_page import HistoryPage
from app.ui.pages.presets_page import PresetsPage
from app.ui.pages.settings_page import SettingsPage
from app.ui.pages.tool_page import ToolPage
from app.ui.theme import ThemeManager, build_palette


def test_theme_manager_applies_live_configuration(qapp: QApplication, tmp_path: Path) -> None:
    config = ConfigManager(tmp_path / "user")
    previous_palette, previous_style, previous_font = qapp.palette(), qapp.styleSheet(), qapp.font()
    theme = ThemeManager(config, qapp)
    try:
        config.set("ui", "theme", "dark", save=False)
        config.set("ui", "accent_color", "#22aa88", save=False)
        theme.apply()
        assert theme.palette.dark is True
        assert theme.palette.accent == "#22aa88"
        assert "#0f1115" in qapp.styleSheet()
        config.set("ui", "theme", "light", save=False)
        theme.apply()
        assert theme.palette.dark is False
        assert build_palette(True, "not-a-colour").accent == "#6c8cff"
    finally:
        theme.close()
        qapp.setPalette(previous_palette)
        qapp.setStyleSheet(previous_style)
        qapp.setFont(previous_font)


def test_option_form_coerces_values_and_reacts_to_visibility(qapp: QApplication) -> None:
    settings = (
        Setting("mode", Kind.CHOICE, "basic", "Mode", choices=("basic", "custom")),
        Setting("width", Kind.INT, 320, "Width", minimum=1, maximum=4096,
                visible_if={"mode": ("custom",)}),
        Setting("extra", Kind.MAP, {}, "Extra", advanced=True),
    )
    form = OptionForm(settings, {"mode": "basic", "width": 640, "extra": {"x": 1}})
    form.show()
    assert form.values() == {"mode": "basic", "width": 640, "extra": {"x": 1}}
    assert form._rows["width"].isHidden()
    form.set_values({"mode": "custom", "width": 1280})
    assert form.values()["width"] == 1280
    assert not form._rows["width"].isHidden()


def test_page_header_moves_actions_below_title_when_narrow(qapp: QApplication) -> None:
    actions = [QPushButton(text) for text in ("Import", "Export", "Validate", "Restore defaults")]
    header = page_header("Settings", "Configure the application.", actions)
    header.resize(540, 180)
    header.show()
    qapp.processEvents()
    layout = header.layout()
    assert isinstance(layout, QBoxLayout)
    assert layout.direction() is QBoxLayout.Direction.TopToBottom
    assert all(not action.geometry().isEmpty() for action in actions)
    assert all(action.geometry().right() <= header.width() for action in actions)
    header.close()


def test_drop_area_controls_fit_at_its_minimum_height(qapp: QApplication) -> None:
    area = DropArea()
    try:
        area.resize(520, area.minimumSizeHint().height())
        area.show()
        qapp.processEvents()
        assert area.layout().sizeHint().height() <= area.height()
        assert all(
            button.geometry().bottom() < area.height()
            for button in area.findChildren(QPushButton)
        )
    finally:
        area.close()


def test_file_table_reports_when_the_default_app_cannot_open_an_item(
    qapp: QApplication, tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "input.png"
    source.write_bytes(b"input")
    table = FileTable()
    messages: list[tuple[str, str]] = []
    table.notify.connect(lambda message, kind: messages.append((message, kind)))
    monkeypatch.setattr(file_table_module.QDesktopServices, "openUrl", lambda _url: False)

    table._open_path(source)

    assert messages == [("Could not open the selected item with the default application.", "warn")]


def test_short_background_tasks_finish_on_the_gui_thread(qapp: QApplication, wait_until) -> None:
    tasks = BackgroundTasks(threads=1)
    gui_thread = threading.get_ident()
    results: list[tuple[object, Exception | None, int]] = []
    tasks.submit(
        lambda: 42,
        lambda value, error: results.append((value, error, threading.get_ident())),
    )
    assert wait_until(lambda: bool(results))
    assert results == [(42, None, gui_thread)]
    assert not tasks._pending


def test_main_window_navigation_and_configurable_sidebar(qapp: QApplication, services: Services) -> None:
    services.config.set("app", "startup.check_dependencies", False, save=False)
    services.config.set("ui", "window.remember_geometry", False, save=False)
    window = MainWindow(services)
    try:
        window.show()
        qapp.processEvents()
        assert not window.windowIcon().isNull()
        assert isinstance(window.stack.currentWidget(), DashboardPage)
        window.navigate("image")
        assert isinstance(window.stack.currentWidget(), CatalogPage)
        window.navigate("tool:image.converter")
        assert isinstance(window.stack.currentWidget(), ToolPage)
        image_page = window.stack.currentWidget()
        assert image_page._active_preset_id == "builtin.image.webp-high"
        assert image_page.options.values()["quality"] == 92
        image_page._preset_combo.setCurrentIndex(image_page._preset_combo.findData("builtin.image.webp-small"))
        assert image_page.options.values()["quality"] == 70
        window.navigate("video")
        assert isinstance(window.stack.currentWidget(), CatalogPage)
        window.navigate("tool:video.converter")
        assert isinstance(window.stack.currentWidget(), ToolPage)
        window.navigate("tool:video.contact_sheet")
        contact_sheet_page = window.stack.currentWidget()
        assert isinstance(contact_sheet_page, ToolPage)
        assert contact_sheet_page._active_preset_id == "builtin.contact-sheet.readable-3x3"
        assert contact_sheet_page.options.values()["thumb.width"] == 960
        assert contact_sheet_page.options.values()["format"] == "png"
        window.navigate("audio")
        assert isinstance(window.stack.currentWidget(), CatalogPage)
        window.navigate("tool:audio.converter")
        assert isinstance(window.stack.currentWidget(), ToolPage)
        window.navigate("presets")
        assert isinstance(window.stack.currentWidget(), PresetsPage)
        window.navigate("history")
        assert isinstance(window.stack.currentWidget(), HistoryPage)
        window.navigate("settings")
        assert isinstance(window.stack.currentWidget(), SettingsPage)
        services.config.set("ui", "sidebar.collapsed", True, save=False)
        qapp.processEvents()
        assert window.sidebar.width() == 60
        services.config.set("ui", "sidebar.collapsed", False, save=False)
        qapp.processEvents()
        assert window.sidebar.width() == 232
    finally:
        window.close()


def test_narrow_window_reflows_tool_preview_and_jobs_panel(qapp: QApplication, services: Services) -> None:
    services.config.set("app", "startup.check_dependencies", False, save=False)
    services.config.set("ui", "window.remember_geometry", False, save=False)
    window = MainWindow(services)
    window.resize(820, 600)
    try:
        window.show()
        window.navigate("tool:video.converter")
        qapp.processEvents()
        page = window.stack.currentWidget()
        assert isinstance(page, ToolPage)
        assert page._preview_column.isHidden()
        assert window.dockWidgetArea(window.jobs_panel) == Qt.DockWidgetArea.BottomDockWidgetArea
        assert page._left_scroll.verticalScrollBar().maximum() > 0
        assert page._left_scroll.horizontalScrollBar().maximum() == 0
        assert page.drop.height() >= page.drop.minimumSizeHint().height()
        assert all(
            button.geometry().bottom() < page.drop.height()
            for button in page.drop.findChildren(QPushButton)
        )
        assert page._start.isVisible()
        header_bounds = page._option_header.geometry()
        assert all(
            header_bounds.contains(widget.geometry())
            for widget in (page._preset_combo, page._save_preset, page._save_defaults)
        )

        window.jobs_panel.show()
        qapp.processEvents()
        assert window.jobs_panel.isVisible()
        window.jobs_panel.hide()
        window.resize(1280, 800)
        qapp.processEvents()
        assert not page._preview_column.isHidden()
        assert window.dockWidgetArea(window.jobs_panel) == Qt.DockWidgetArea.RightDockWidgetArea
    finally:
        window.close()


def test_dashboard_sections_remain_reachable_in_a_short_window(qapp: QApplication, services: Services) -> None:
    services.config.set("app", "startup.check_dependencies", False, save=False)
    services.config.set("ui", "window.remember_geometry", False, save=False)
    window = MainWindow(services)
    window.resize(820, 600)
    try:
        window.show()
        qapp.processEvents()
        dashboard = window.stack.currentWidget()
        assert isinstance(dashboard, DashboardPage)
        assert dashboard._quick_action_columns == 2
        assert dashboard._scroll.verticalScrollBar().maximum() > 0
        assert dashboard._scroll.horizontalScrollBar().maximum() == 0
        assert dashboard._content.width() <= dashboard._scroll.viewport().width()
        assert "dependencies" in dashboard._sections
        dependency_section = dashboard._sections["dependencies"]
        assert "Not checked" in [
            label.text() for label in dependency_section.findChildren(QLabel)
        ]
        assert all(button.property("variant") == "tile" for button in dashboard._quick_action_buttons)
        dashboard.refresh()
        assert dependency_section.isHidden()

        window.resize(1280, 800)
        qapp.processEvents()
        assert dashboard._quick_action_columns == 4
        assert dashboard._scroll.horizontalScrollBar().maximum() == 0
    finally:
        window.close()


def test_dashboard_dependency_help_and_manual_refresh(
    qapp: QApplication,
    services: Services,
    monkeypatch,
) -> None:
    services.config.set("app", "startup.check_dependencies", False, save=False)
    services.config.set("ui", "window.remember_geometry", False, save=False)
    missing = {"ffmpeg": True}

    def cached(dep_id: str) -> DependencyStatus:
        spec = next(spec for spec in services.deps.specs() if spec.id == dep_id)
        available = not missing.get(dep_id, False)
        return DependencyStatus(
            dep_id,
            spec.name,
            available,
            source="system" if available else "missing",
            path="/usr/bin/ffmpeg" if available else "",
            version="7.0.2" if available else "",
        )

    monkeypatch.setattr(services.deps, "cached", cached)
    monkeypatch.setattr(
        services.deps,
        "install_hint",
        lambda dep_id: InstallHint(dep_id, "apt", "sudo apt install ffmpeg") if dep_id == "ffmpeg" else None,
    )
    dialogs: list[tuple[str, Qt.TextInteractionFlag]] = []

    def capture_dialog(dialog: QMessageBox) -> QMessageBox.StandardButton:
        dialogs.append((dialog.text(), dialog.textInteractionFlags()))
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "exec", capture_dialog)
    window = MainWindow(services)
    window.resize(820, 600)
    try:
        window.show()
        qapp.processEvents()
        dashboard = window.stack.currentWidget()
        assert isinstance(dashboard, DashboardPage)
        assert dashboard._scroll.horizontalScrollBar().maximum() == 0
        assert dashboard._content.width() <= dashboard._scroll.viewport().width()
        dependency_section = dashboard._sections["dependencies"]
        help_button = next(
            button for button in dependency_section.findChildren(QPushButton)
            if button.text() == "Install help"
        )
        help_button.click()
        assert "sudo apt install ffmpeg" in dialogs[0][0]
        assert dialogs[0][1] & Qt.TextInteractionFlag.TextSelectableByMouse
        assert "The toolkit never installs packages automatically." in dialogs[0][0]

        missing["ffmpeg"] = False
        window._dependencies_checked({}, None)
        labels = [
            label.text()
            for label in dashboard._sections["dependencies"].findChildren(QLabel)
        ]
        assert "Not found" not in labels
        assert "7.0.2" in labels
    finally:
        window.close()


def test_catalog_scrolls_and_reflows_without_clipping(qapp: QApplication, services: Services) -> None:
    page = CatalogPage(Category.IMAGE, services)
    try:
        page.resize(580, 420)
        page.show()
        qapp.processEvents()
        assert page._columns == 1
        assert page._scroll.verticalScrollBar().maximum() > 0
        assert page._scroll.horizontalScrollBar().maximum() == 0
        assert page._content.width() <= page._scroll.viewport().width()
        assert all(
            tile.geometry().right() <= page._scroll.viewport().width()
            for tile in page._tiles
        )

        page.resize(1080, 700)
        qapp.processEvents()
        assert page._columns == 2
        assert page._scroll.horizontalScrollBar().maximum() == 0
        assert page._content.width() <= page._scroll.viewport().width()
        assert all(
            tile.geometry().right() <= page._scroll.viewport().width()
            for tile in page._tiles
        )
    finally:
        page.close()


def test_history_open_folder_action_opens_the_selected_output_directory(
    qapp: QApplication,
    services: Services,
    tmp_path: Path,
    monkeypatch,
) -> None:
    services.config.set("app", "startup.check_dependencies", False, save=False)
    services.config.set("ui", "window.remember_geometry", False, save=False)
    output_dir = tmp_path / "extracted"
    output_dir.mkdir()
    entry = HistoryEntry(
        id=1,
        batch="batch",
        tool_id="file.archive_extract",
        tool_name="Archive Extractor",
        name="bundle.zip",
        inputs=(),
        outputs=(str(output_dir),),
        input_format="ZIP",
        output_format="",
        input_size=None,
        output_size=None,
        duration=0.1,
        started_at=1.0,
        finished_at=2.0,
        status="done",
        message="",
        error="",
        preset="",
        options=None,
        work={},
    )
    opened: list[str] = []
    open_succeeds = [False]

    class FakeDesktopServices:
        @staticmethod
        def openUrl(url) -> bool:
            opened.append(url.toLocalFile())
            return open_succeeds[0]

    monkeypatch.setattr(history_page_module, "QDesktopServices", FakeDesktopServices)
    window = MainWindow(services)
    try:
        window.show()
        window.navigate("history")
        qapp.processEvents()
        page = window.stack.currentWidget()
        assert isinstance(page, HistoryPage)
        notices: list[tuple[str, str]] = []
        page.notify.connect(lambda message, kind: notices.append((message, kind)))
        page._entries = [entry]
        page._populate()
        open_folder = next(button for button in page.findChildren(QPushButton) if button.text() == "Open folder")

        open_folder.click()
        assert notices[-1] == ("Select a history entry first.", "warn")
        page.table.selectRow(0)
        open_folder.click()
        assert notices[-1] == ("Could not open the output folder with the default file manager.", "warn")
        assert opened == [str(output_dir)]
        open_succeeds[0] = True
        open_folder.click()
        assert opened == [str(output_dir), str(output_dir)]
    finally:
        window.close()


def test_no_input_generator_runs_from_its_tool_page(qapp: QApplication, services: Services, wait_until) -> None:
    services.config.set("app", "startup.check_dependencies", False, save=False)
    services.config.set("ui", "window.remember_geometry", False, save=False)
    window = MainWindow(services)
    try:
        window.navigate("tool:other.uuid_generator")
        page = window.stack.currentWidget()
        assert isinstance(page, ToolPage)
        assert page._input_panel.isHidden()
        assert len(page._items) == 1
        assert page._start.isEnabled()

        page.start_processing()
        assert wait_until(lambda: any(job.tool.id == "other.uuid_generator" and job.finished for job in window.jobs.jobs()))
        job = next(job for job in window.jobs.jobs() if job.tool.id == "other.uuid_generator")
        assert job.items[0].outputs[0].is_file()
        assert len(job.items[0].outputs[0].read_text().splitlines()) == 1
    finally:
        window.close()


def test_ui_adds_and_processes_an_image_in_the_background(
    qapp: QApplication,
    services: Services,
    tmp_path: Path,
    wait_until,
) -> None:
    services.config.set("app", "startup.check_dependencies", False, save=False)
    services.config.set("ui", "window.remember_geometry", False, save=False)
    source = tmp_path / "source.png"
    Image.new("RGB", (72, 48), (35, 120, 210)).save(source)
    window = MainWindow(services)
    try:
        window.navigate("tool:image.converter")
        page = window.stack.currentWidget()
        assert isinstance(page, ToolPage)
        page.add_paths([str(source)])
        assert wait_until(lambda: len(page._items) == 1, timeout=5)
        page.start_processing()
        assert wait_until(
            lambda: bool(window.jobs.jobs()) and window.jobs.jobs()[-1].finished,
            timeout=15,
        )
        job = window.jobs.jobs()[-1]
        assert job.items[0].state.value == "done"
        output = job.items[0].outputs[0]
        assert output.is_file()
        assert Image.open(output).format == "WEBP"
    finally:
        window.close()
