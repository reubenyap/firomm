"""Offline regression suite."""

import os
import sys
from pathlib import Path

# Windows offscreen Qt loads fonts from a directory. Without system fonts it
# measures every character as a square, including spaces in the compact layouts.
if sys.platform == "win32" and os.environ.get("QT_QPA_PLATFORM", "offscreen") == "offscreen":
    os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ["WINDIR"]) / "Fonts"))


def delete_widgets():
    """Closed widgets stay alive until deleted, and leftovers slow every later Qt test."""
    # Imported here so the tests without a UI never load Qt.
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    for widget in QApplication.topLevelWidgets():
        widget.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
