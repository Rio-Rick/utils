"""Application entry point."""

from __future__ import annotations

import logging
import sys
from collections.abc import Sequence

from PySide6.QtWidgets import QApplication

from app.core.services import Services
from app.ui.main_window import MainWindow


def main(argv: Sequence[str] | None = None) -> int:
    """Create the Qt application, services and main window."""
    arguments = list(sys.argv if argv is None else argv)
    app = QApplication(arguments)
    app.setApplicationName("Linux Media & Utility Toolkit")
    app.setOrganizationName("Linux Media Toolkit")
    app.setQuitOnLastWindowClosed(True)
    logging.getLogger(__name__).debug("Starting Linux Media & Utility Toolkit")
    services = Services.create()
    window = MainWindow(services)
    window.show()
    try:
        return app.exec()
    finally:
        services.close()


if __name__ == "__main__":
    raise SystemExit(main())
