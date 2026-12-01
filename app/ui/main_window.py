"""Primary application window, navigation and application-level shortcuts."""

from __future__ import annotations

import logging

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from app import paths
from app.core.job_manager import JobManager
from app.core.services import Services
from app.tools.base import BatchTool, Category
from app.ui import icons
from app.ui.components.common import make_button, separator, text_label
from app.ui.components.jobs_panel import JobsPanel
from app.ui.components.toasts import ToastHost
from app.ui.components.worker import BackgroundTasks
from app.ui.dialogs.command_palette import Command, CommandPalette
from app.ui.i18n import tr
from app.ui.pages.catalog_page import CatalogPage
from app.ui.pages.dashboard import DashboardPage
from app.ui.pages.history_page import HistoryPage
from app.ui.pages.presets_page import PresetsPage
from app.ui.pages.settings_page import SettingsPage
from app.ui.pages.tool_page import ToolPage
from app.ui.theme import ThemeManager

log = logging.getLogger(__name__)


class _ConfigSignals(QObject):
    changed = Signal(str, object)


_ROUTES = {
    "dashboard": (tr("Dashboard"), "dashboard"),
    "image": (tr("Image Tools"), "image"),
    "video": (tr("Video Tools"), "film"),
    "audio": (tr("Audio Tools"), "audio"),
    "file": (tr("File Tools"), "folder"),
    "other": (tr("Other Utilities"), "other"),
    "history": (tr("History"), "history"),
    "presets": (tr("Presets"), "presets"),
    "settings": (tr("Settings"), "settings"),
}
_CATEGORY = {
    "image": Category.IMAGE,
    "video": Category.VIDEO,
    "audio": Category.AUDIO,
    "file": Category.FILE,
    "other": Category.OTHER,
}


class MainWindow(QMainWindow):
    """Modern shell around the core services, tool pages and job queue."""

    def __init__(self, services: Services, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.services = services
        self.setWindowTitle(str(services.config.get("app", "name", "Linux Media & Utility Toolkit")))
        self.setMinimumSize(820, 600)
        self._closed = False
        self._pages: dict[str, QWidget] = {}
        self._shortcuts: list[QShortcut] = []
        self._current_route = ""
        self._config_signals = _ConfigSignals(self)
        self._config_signals.changed.connect(self._config_changed)
        self._unsubscribe_config = services.config.subscribe(
            lambda domain, keys: self._config_signals.changed.emit(domain, keys)
        )
        self._tasks = BackgroundTasks(self, threads=2)
        self.jobs = JobManager(services, self)
        self.theme = ThemeManager(services.config, QApplication.instance(), self)
        self.theme.changed.connect(self._rebuild_sidebar)
        app_icon = paths.resources_dir() / "linux-media-toolkit.svg"
        self.setWindowIcon(QIcon(str(app_icon)) if app_icon.is_file() else icons.icon("other", 32))
        self._build_shell()
        self.jobs_panel = JobsPanel(self.jobs, self)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.jobs_panel)
        self.jobs_panel.hide()
        self.jobs_panel.visibilityChanged.connect(self._jobs_visibility_changed)
        self._build_menu()
        self._install_shortcuts()
        self.jobs.activity_changed.connect(self._activity_changed)
        self.jobs.queue_idle.connect(lambda: self.toast.show_toast(tr("All queued work is finished."), kind="success"))
        self._restore_geometry()
        start = str(services.config.get("app", "startup.page", "dashboard"))
        if start == "last":
            start = str(services.config.get("app", "startup.last_page", "dashboard"))
        if not self._valid_route(start):
            start = "dashboard"
        self.navigate(start)
        self.statusBar().showMessage(tr("Ready"))

    def _build_shell(self) -> None:
        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.sidebar = QFrame()
        self.sidebar.setObjectName("Sidebar")
        self._sidebar_layout = QVBoxLayout(self.sidebar)
        self._sidebar_layout.setContentsMargins(10, 14, 10, 12)
        self._sidebar_layout.setSpacing(5)
        root.addWidget(self.sidebar)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        topbar = QFrame()
        topbar_layout = QHBoxLayout(topbar)
        topbar_layout.setContentsMargins(20, 10, 16, 10)
        self._route_label = text_label("", role="heading")
        topbar_layout.addWidget(self._route_label, 1)
        self._palette_button = make_button(tr("Quick open"), variant="ghost", icon=icons.icon("search", 16))
        self._palette_button.setToolTip(tr("Quick open · Ctrl+K"))
        self._palette_button.clicked.connect(self.show_palette)
        topbar_layout.addWidget(self._palette_button)
        self._jobs_button = make_button(tr("Jobs"), variant="ghost", icon=icons.icon("tool", 16))
        self._jobs_button.clicked.connect(self.toggle_jobs)
        topbar_layout.addWidget(self._jobs_button)
        content_layout.addWidget(topbar)
        content_layout.addWidget(separator())
        self.stack = QStackedWidget()
        content_layout.addWidget(self.stack, 1)
        root.addWidget(content, 1)
        self.setCentralWidget(central)
        self.toast = ToastHost(self)
        self._rebuild_sidebar()

    def _build_menu(self) -> None:
        view = self.menuBar().addMenu(tr("View"))
        self._toggle_jobs_action = view.addAction(tr("Jobs panel"))
        self._toggle_jobs_action.setCheckable(True)
        self._toggle_jobs_action.triggered.connect(self.toggle_jobs)
        view.addSeparator()
        collapse = view.addAction(tr("Toggle sidebar"))
        collapse.triggered.connect(self.toggle_sidebar)
        view.addAction(tr("Quick open")).triggered.connect(self.show_palette)

        tools = self.menuBar().addMenu(tr("Tools"))
        tools.addAction(tr("Check dependencies")).triggered.connect(self._check_dependencies)
        tools.addAction(tr("Settings")).triggered.connect(lambda: self.navigate("settings"))
        help_menu = self.menuBar().addMenu(tr("Help"))
        help_menu.addAction(tr("About")).triggered.connect(self._about)

    def _visible_routes(self) -> list[str]:
        routes = self.services.config.get("ui", "sidebar.items", list(_ROUTES))
        if not isinstance(routes, (list, tuple)):
            routes = list(_ROUTES)
        available = {"dashboard", "history", "settings"}
        if self.services.presets is not None:
            available.add("presets")
        available.update(
            route for route, category in _CATEGORY.items()
            if self.services.plugins.by_category(category)
        )
        return [route for route in routes if route in available] + (["settings"] if "settings" not in routes else [])

    def _rebuild_sidebar(self, *_args) -> None:
        if not hasattr(self, "_sidebar_layout"):
            return
        self._clear_layout(self._sidebar_layout)
        collapsed = bool(self.services.config.get("ui", "sidebar.collapsed", False))
        width = 60 if collapsed else int(self.services.config.get("ui", "sidebar.width", 232))
        self.sidebar.setFixedWidth(width)
        top = QHBoxLayout()
        mark = QLabel()
        mark.setPixmap(icons.icon("other", 24).pixmap(24, 24))
        top.addWidget(mark)
        if not collapsed:
            brand = text_label("LMT", role="heading")
            top.addWidget(brand, 1)
        toggle = QPushButton("›" if not collapsed else "‹")
        toggle.setProperty("variant", "ghost")
        toggle.setToolTip(tr("Collapse or expand sidebar"))
        toggle.clicked.connect(self.toggle_sidebar)
        top.addWidget(toggle)
        self._sidebar_layout.addLayout(top)
        self._sidebar_layout.addWidget(separator())

        routes = self._visible_routes()
        self._nav_buttons: dict[str, QPushButton] = {}
        for route in routes:
            title, icon_name = _ROUTES[route]
            button = QPushButton("" if collapsed else title)
            button.setProperty("nav", True)
            button.setProperty("compact", collapsed)
            button.setCheckable(True)
            button.setIcon(icons.icon(icon_name, 18))
            button.setToolTip(title)
            button.clicked.connect(lambda _checked=False, target=route: self.navigate(target))
            self._sidebar_layout.addWidget(button)
            self._nav_buttons[route] = button

        favorites = self.services.plugins.favorites() if bool(self.services.config.get("ui", "sidebar.show_pinned", True)) else []
        if favorites:
            self._sidebar_layout.addWidget(separator())
            if not collapsed:
                self._sidebar_layout.addWidget(text_label(tr("Pinned tools"), role="section"))
            for tool_id in favorites:
                tool = self.services.plugins.get(tool_id)
                if tool is None:
                    continue
                button = QPushButton("" if collapsed else tool.name)
                button.setProperty("nav", True)
                button.setProperty("compact", collapsed)
                button.setCheckable(True)
                button.setIcon(icons.tool_icon(tool.icon, 17))
                button.setToolTip(tool.name)
                button.clicked.connect(lambda _checked=False, target=tool_id: self.navigate(f"tool:{target}"))
                self._sidebar_layout.addWidget(button)
                self._nav_buttons[f"tool:{tool_id}"] = button

        self._sidebar_layout.addStretch(1)
        self._sidebar_layout.addWidget(separator())
        jobs = QPushButton("" if collapsed else tr("Jobs"))
        jobs.setProperty("nav", True)
        jobs.setProperty("compact", collapsed)
        jobs.setIcon(icons.icon("tool", 18))
        jobs.setToolTip(tr("Show processing queue"))
        jobs.clicked.connect(self.toggle_jobs)
        self._sidebar_layout.addWidget(jobs)
        self._update_nav_selection()

    @staticmethod
    def _clear_layout(layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            child_layout = item.layout()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
            if child_layout is not None:
                MainWindow._clear_layout(child_layout)
                child_layout.deleteLater()

    def navigate(self, route: str) -> None:
        """Switch to a route or lazily create its page."""
        page = self._pages.get(route)
        if page is None:
            page = self._create_page(route)
            self._pages[route] = page
            self.stack.addWidget(page)
        self._current_route = route
        self.stack.setCurrentWidget(page)
        title_route = route.split(":", 1)[0]
        if route.startswith("tool:"):
            tool = self.services.plugins.get(route.partition(":")[2])
            title = tool.name if tool else tr("Tool")
        else:
            title = _ROUTES.get(title_route, (tr("Toolkit"), "tool"))[0]
        self._route_label.setText(title)
        self._update_nav_selection()
        if route.startswith("tool:"):
            tool_page = page
            if isinstance(tool_page, ToolPage):
                tool_page._refresh_availability()

    def _create_page(self, route: str) -> QWidget:
        if route == "dashboard":
            page = DashboardPage(self.services, self.jobs, self._tasks)
            page.open_route.connect(self.navigate)
            page.favorite_changed.connect(lambda *_: self._rebuild_sidebar())
            return page
        if route == "settings":
            page = SettingsPage(self.services, self._tasks)
            page.notify.connect(self._notify)
            return page
        if route == "history":
            page = HistoryPage(self.services, self.jobs)
            page.notify.connect(self._notify)
            return page
        if route == "presets":
            page = PresetsPage(self.services)
            page.notify.connect(self._notify)
            return page
        if route in _CATEGORY:
            page = CatalogPage(_CATEGORY[route], self.services)
            page.open_tool.connect(lambda tool_id: self.navigate(f"tool:{tool_id}"))
            page.favorite_changed.connect(self._set_favorite)
            return page
        if route.startswith("tool:"):
            tool_id = route.partition(":")[2]
            tool = self.services.plugins.get(tool_id)
            if not isinstance(tool, BatchTool) or tool_id in self.services.plugins.disabled_ids():
                return self._message_page(tr("Tool unavailable"), tr("This tool is missing, disabled or does not accept batch files."))
            page = ToolPage(tool, self.services, self.jobs, self._tasks, self._notify)
            page.favorite_changed.connect(self._set_favorite)
            page.activity_changed.connect(self._refresh_status)
            return page
        return self._message_page(tr("Page not found"), tr("This page is not available in the current build."))

    @staticmethod
    def _message_page(title: str, message: str) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.addWidget(text_label(title, role="title"))
        layout.addWidget(text_label(message, role="muted", wrap=True))
        layout.addStretch(1)
        return page

    def _set_favorite(self, tool_id: str, favorite: bool) -> None:
        self.services.plugins.set_favorite(tool_id, favorite)
        self._rebuild_sidebar()
        dashboard = self._pages.get("dashboard")
        if isinstance(dashboard, DashboardPage):
            dashboard.refresh()

    def _update_nav_selection(self) -> None:
        if not hasattr(self, "_nav_buttons"):
            return
        target = self._current_route
        if target.startswith("tool:"):
            tool = self.services.plugins.get(target.partition(":")[2])
            if tool is not None:
                route = tool.category.value
                if target in self._nav_buttons:
                    route = target
                target = route
        for key, button in self._nav_buttons.items():
            button.setChecked(key == target)

    def _install_shortcuts(self) -> None:
        actions = {
            "navigate.dashboard": lambda: self.navigate("dashboard"),
            "navigate.image": lambda: self.navigate("image"),
            "navigate.video": lambda: self.navigate("video"),
            "navigate.audio": lambda: self.navigate("audio"),
            "navigate.file": lambda: self.navigate("file"),
            "navigate.other": lambda: self.navigate("other"),
            "navigate.history": lambda: self.navigate("history"),
            "navigate.presets": lambda: self.navigate("presets"),
            "navigate.settings": lambda: self.navigate("settings"),
            "app.command_palette": self.show_palette,
            "app.toggle_sidebar": self.toggle_sidebar,
            "app.toggle_advanced": self.toggle_advanced,
            "app.jobs": self.toggle_jobs,
            "app.quit": self.close,
            "tool.add_files": self._add_files_shortcut,
            "tool.add_folder": self._add_folder_shortcut,
            "tool.start": self._start_shortcut,
            "tool.cancel": self._cancel_shortcut,
            "tool.pause": self._pause_shortcut,
            "tool.select_all": self._select_all_shortcut,
            "tool.remove_selected": self._remove_shortcut,
            "tool.clear": self._clear_shortcut,
        }
        for action, callback in actions.items():
            sequence = str(self.services.config.get("shortcuts", action, "") or "")
            if not sequence:
                continue
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)

    def _commands(self) -> list[Command]:
        commands = [
            Command(title, route, route, icon_name)
            for route, (title, icon_name) in _ROUTES.items()
            if route in self._visible_routes()
        ]
        commands.extend(
            Command(tool.name, tool.description, f"tool:{tool.id}", tool.icon)
            for tool in self.services.plugins.all_tools()
            if isinstance(tool, BatchTool)
        )
        return commands

    def show_palette(self) -> None:
        dialog = CommandPalette(self._commands(), self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.selected_route:
            self.navigate(dialog.selected_route)

    def toggle_sidebar(self) -> None:
        current = bool(self.services.config.get("ui", "sidebar.collapsed", False))
        self.services.config.set("ui", "sidebar.collapsed", not current)

    def toggle_advanced(self) -> None:
        current = bool(self.services.config.get("ui", "show_advanced", False))
        self.services.config.set("ui", "show_advanced", not current)
        self.toast.show_toast(tr("Advanced settings {state}.").format(state=tr("shown") if not current else tr("hidden")))
        for page in self._pages.values():
            if isinstance(page, ToolPage):
                page.options._set_advanced(not current)
            elif isinstance(page, SettingsPage) and page._form is not None:
                page._form._set_advanced(not current)

    def toggle_jobs(self) -> None:
        self.jobs_panel.setVisible(not self.jobs_panel.isVisible())
        self._toggle_jobs_action.setChecked(self.jobs_panel.isVisible())

    def _add_files_shortcut(self) -> None:
        page = self._current_tool_page()
        if page is not None:
            page._browse_files()

    def _add_folder_shortcut(self) -> None:
        page = self._current_tool_page()
        if page is not None:
            page._browse_folder()

    def _start_shortcut(self) -> None:
        page = self._current_tool_page()
        if page is not None:
            page.start_processing()

    def _cancel_shortcut(self) -> None:
        page = self._current_tool_page()
        if page is None:
            return
        active = [job for job in self.jobs.active_jobs() if job.tool.id == page.tool.id]
        if active:
            self.jobs.cancel(active[-1].id)

    def _pause_shortcut(self) -> None:
        page = self._current_tool_page()
        if page is None:
            return
        active = [job for job in self.jobs.active_jobs() if job.tool.id == page.tool.id]
        if not active:
            return
        job = active[-1]
        self.jobs.resume(job.id) if job.paused else self.jobs.pause(job.id)

    def _select_all_shortcut(self) -> None:
        page = self._current_tool_page()
        if page is not None:
            page.files.selectAll()

    def _remove_shortcut(self) -> None:
        page = self._current_tool_page()
        if page is not None:
            page._remove_selected()

    def _clear_shortcut(self) -> None:
        page = self._current_tool_page()
        if page is not None:
            page.clear_inputs()

    def _current_tool_page(self) -> ToolPage | None:
        current = self.stack.currentWidget()
        return current if isinstance(current, ToolPage) else None

    def _check_dependencies(self) -> None:
        self.statusBar().showMessage(tr("Checking optional dependencies…"))
        self._tasks.submit(self.services.deps.check_all, self._dependencies_checked)

    def _dependencies_checked(self, _result, error: Exception | None) -> None:
        if error is not None:
            log.error("Dependency checks failed: %s", error)
            self._notify(tr("Some dependencies could not be checked."), "warn")
            return
        self.statusBar().showMessage(tr("Dependency check complete"), 4000)
        dashboard = self._pages.get("dashboard")
        if isinstance(dashboard, DashboardPage):
            dashboard.refresh()
        for page in self._pages.values():
            if isinstance(page, ToolPage):
                page._refresh_availability()
        for route in _CATEGORY:
            page = self._pages.pop(route, None)
            if page is not None:
                self.stack.removeWidget(page)
                page.hide()
                page.deleteLater()
                if self._current_route == route:
                    self.navigate(route)
        self._rebuild_sidebar()

    def _jobs_visibility_changed(self, visible: bool) -> None:
        if hasattr(self, "_toggle_jobs_action"):
            self._toggle_jobs_action.setChecked(visible)

    def _about(self) -> None:
        from app import __version__

        QMessageBox.about(
            self,
            tr("About"),
            f"<h3>{self.windowTitle()}</h3><p>{tr('Version')} {__version__}</p>"
            f"<p>{tr('A Linux-first media converter and utility toolkit.')}</p>",
        )

    def _config_changed(self, domain: str, keys: object) -> None:
        changed = set(keys) if isinstance(keys, (set, frozenset)) else set()
        if domain == "ui" and changed & {
            "sidebar.collapsed", "sidebar.width", "sidebar.items", "sidebar.show_pinned",
            "show_advanced", "preview_visible",
        }:
            self._rebuild_sidebar()
            show_advanced = bool(self.services.config.get("ui", "show_advanced", False))
            preview_visible = bool(self.services.config.get("ui", "preview_visible", True))
            for page in self._pages.values():
                if isinstance(page, ToolPage):
                    page.options._set_advanced(show_advanced)
                    page.set_preview_visible(preview_visible)
                elif isinstance(page, SettingsPage) and page._form is not None:
                    page._form._set_advanced(show_advanced)
        if domain == "plugins" and changed & {"favorites", "disabled", "order"}:
            self._rebuild_sidebar()

    def _notify(self, message: str, kind: str = "info") -> None:
        if bool(self.services.config.get("ui", "toasts.enabled", True)):
            duration = int(self.services.config.get("ui", "toasts.duration_ms", 4000))
            self.toast.show_toast(message, kind=kind, duration=duration)
        else:
            self.statusBar().showMessage(message, 6000)

    def _activity_changed(self, active: int) -> None:
        self._refresh_status()
        self._jobs_button.setText(tr("Jobs") + (f" · {active}" if active else ""))

    def _refresh_status(self) -> None:
        active = len(self.jobs.active_jobs())
        self.statusBar().showMessage(tr("{n} active job(s)").format(n=active) if active else tr("Ready"))

    def _restore_geometry(self) -> None:
        config = self.services.config
        width = int(config.get("ui", "window.width", 1280))
        height = int(config.get("ui", "window.height", 800))
        self.resize(width, height)
        x, y = int(config.get("ui", "window.x", -1)), int(config.get("ui", "window.y", -1))
        if x >= 0 and y >= 0:
            self.move(x, y)
        if bool(config.get("ui", "window.maximized", False)):
            self.showMaximized()

    def _valid_route(self, route: str) -> bool:
        if route in {"dashboard", "history", "settings"}:
            return True
        if route == "presets":
            return self.services.presets is not None
        if route in _CATEGORY:
            return bool(self.services.plugins.by_category(_CATEGORY[route]))
        if route.startswith("tool:"):
            tool = self.services.plugins.get(route.partition(":")[2])
            return isinstance(tool, BatchTool) and tool.id not in self.services.plugins.disabled_ids()
        return False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "jobs_panel"):
            self._update_jobs_dock_area()
        if hasattr(self, "toast"):
            self.toast.position()

    def _update_jobs_dock_area(self) -> None:
        area = Qt.DockWidgetArea.BottomDockWidgetArea if self.width() < 1100 else Qt.DockWidgetArea.RightDockWidgetArea
        if self.dockWidgetArea(self.jobs_panel) == area:
            return
        visible = not self.jobs_panel.isHidden()
        self.removeDockWidget(self.jobs_panel)
        self.addDockWidget(area, self.jobs_panel)
        self.jobs_panel.setVisible(visible)

    def closeEvent(self, event) -> None:
        if self._closed:
            event.accept()
            return
        active = self.jobs.active_jobs()
        if active:
            answer = QMessageBox.question(
                self,
                tr("Jobs are still running"),
                tr("Cancel {count} active job(s) and quit?").format(count=len(active)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        config = self.services.config
        if bool(config.get("ui", "window.remember_geometry", True)):
            if not self.isMaximized():
                config.set_many("ui", {
                    "window.width": self.width(),
                    "window.height": self.height(),
                    "window.x": self.x(),
                    "window.y": self.y(),
                    "window.maximized": False,
                })
            else:
                config.set("ui", "window.maximized", True)
        if str(config.get("app", "startup.page", "dashboard")) == "last" and self._valid_route(self._current_route):
            config.set("app", "startup.last_page", self._current_route)
        stopped = self.jobs.shutdown(wait_ms=30_000)
        if not stopped:
            log.warning("The queue did not stop completely before the window closed")
        for page in self._pages.values():
            page.close()
        self._tasks.pool.waitForDone(5000)
        self.theme.close()
        self._unsubscribe_config()
        self.services.close()
        self._closed = True
        event.accept()
