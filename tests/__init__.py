"""Offline regression suite."""


def delete_widgets():
    """Closed widgets stay alive until deleted, and leftovers slow every later Qt test."""
    # Imported here so the tests without a UI never load Qt.
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    for widget in QApplication.topLevelWidgets():
        widget.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
