"""Translation hook for user-visible text.

Every string shown in the interface goes through :func:`tr`, so a translation file can
be added without touching the pages. Without a translator the source text is returned.
"""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication

CONTEXT = "lmt"


def tr(text: str) -> str:
    """Translate ``text`` (the English source) with the installed translators, if any."""
    return QCoreApplication.translate(CONTEXT, text)
