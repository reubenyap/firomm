"""The only UI that receives API fields. No worker, journal or network access."""

from pathlib import Path
from unicodedata import normalize

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .model import VENUES
from .vault import MIN_PHRASE, Entry, Vault, VaultError


def _field(name):
    field = QLineEdit()
    field.setAccessibleName(name)
    field.setEchoMode(QLineEdit.Password)
    field.setContextMenuPolicy(Qt.NoContextMenu)
    field.setInputMethodHints(Qt.ImhHiddenText | Qt.ImhSensitiveData | Qt.ImhNoPredictiveText)
    field.setDragEnabled(False)
    field.setAcceptDrops(False)
    return field


class KeyDialog(QDialog):
    def __init__(self, parent, profile: Path, venue: str, mode: str):
        super().__init__(parent)
        self.vault = Vault(profile)
        self.setWindowTitle(f"{mode}   /   Local API keys")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 22, 22, 22)
        layout.setSpacing(14)
        heading = QLabel("Encrypted API keys")
        heading.setObjectName("title")
        layout.addWidget(heading)
        info = QLabel(
            "Saving stays local. Only Read account can use a saved MEXC or NonKYC key after "
            "you unlock it again. Use a separate read-only key for each exchange. "
            "Paper orders never leave this device."
        )
        info.setWordWrap(True)
        layout.addWidget(info)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages)
        form = QWidget()
        self.pages.addWidget(form)
        fields = QFormLayout(form)
        fields.setContentsMargins(0, 0, 0, 0)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setObjectName("muted")
        fields.addRow(self.hint)
        self.phrase = _field("Vault passphrase")
        self.confirm = _field("Repeat passphrase")
        fields.addRow("Vault passphrase", self.phrase)
        fields.addRow("Repeat passphrase", self.confirm)
        self.unlock = QPushButton()
        self.unlock.setObjectName("primary")
        self.unlock.clicked.connect(self.open_vault)
        fields.addRow(self.unlock)
        self.confirm.returnPressed.connect(self.open_vault)
        self.phrase.returnPressed.connect(self.enter_phrase)

        edit = QWidget()
        self.pages.addWidget(edit)
        fields = QFormLayout(edit)
        fields.setContentsMargins(0, 0, 0, 0)
        self.venue = QComboBox()
        self.venue.addItems(VENUES)
        self.venue.setCurrentText(venue)
        self.venue.currentIndexChanged.connect(self.load)
        fields.addRow("Exchange", self.venue)
        self.key = _field("API key")
        self.secret = _field("Optional API secret")
        fields.addRow("API key", self.key)
        fields.addRow("API secret (optional)", self.secret)
        self.show_values = QPushButton("Hold to reveal")
        self.show_values.pressed.connect(lambda: self.mask(False))
        self.show_values.released.connect(self.mask)
        fields.addRow(self.show_values)
        self.authorize = QCheckBox("Allow replacement or deletion of this saved entry")
        fields.addRow(self.authorize)
        controls = QHBoxLayout()
        self.remove = QPushButton("Delete entry")
        self.remove.setObjectName("danger")
        self.remove.clicked.connect(lambda: self.commit(True))
        controls.addWidget(self.remove)
        self.save = QPushButton("Save encrypted")
        self.save.setObjectName("primary")
        self.save.clicked.connect(lambda: self.commit(False))
        controls.addWidget(self.save)
        fields.addRow(controls)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setObjectName("subhead")
        layout.addWidget(self.status)
        bottom = QHBoxLayout()
        bottom.addWidget(QLabel("Locks after 60 seconds of inactivity."))
        bottom.addStretch()
        self.lock_now = QPushButton("Lock")
        self.lock_now.clicked.connect(self.lock)
        bottom.addWidget(self.lock_now)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        bottom.addWidget(close)
        layout.addLayout(bottom)
        for btn in self.findChildren(QPushButton):
            btn.setAutoDefault(False)
        self.timeout = QTimer(self, interval=60000, singleShot=True)
        self.timeout.timeout.connect(self.lock)
        for field in (self.phrase, self.confirm, self.key, self.secret):
            field.textEdited.connect(lambda: self.timeout.start())
        self.lock()

    def mask(self, hidden=True):
        for field in (self.key, self.secret):
            field.setEnabled(hidden)
            field.setEchoMode(QLineEdit.Password if hidden else QLineEdit.Normal)

    def clear_fields(self):
        self.timeout.stop()
        self.mask()
        for field in (self.phrase, self.confirm, self.key, self.secret):
            field.setText("")
        self.authorize.setChecked(False)
        self.vault.lock()

    def lock(self):
        self.clear_fields()
        self.pages.widget(1).setEnabled(False)
        self.pages.setCurrentIndex(0)
        self.lock_now.hide()
        self.unlock.setEnabled(False)
        self.creating = False
        try:
            self.creating = not self.vault.exists()
        except (VaultError, OSError, ValueError):
            self.status.setText(
                "Cannot open this profile's vault. Check the local file or restore a backup."
            )
            return
        self.hint.setText(
            f"Choose a unique passphrase of at least {MIN_PHRASE} characters. There is no recovery if you forget it."
            if self.creating
            else "Unlock this profile's saved entries with the vault passphrase."
        )
        self.confirm.parentWidget().layout().setRowVisible(self.confirm, self.creating)
        self.unlock.setText("Create vault" if self.creating else "Unlock")
        self.unlock.setEnabled(True)
        self.status.setText("No saved entries" if self.creating else "Locked")
        self.phrase.setFocus()

    def enter_phrase(self):
        if self.creating:
            self.confirm.setFocus()
        else:
            self.open_vault()

    def open_vault(self):
        if not self.unlock.isEnabled() or self.vault.unlocked:
            return
        try:
            if self.creating and normalize("NFC", self.phrase.text()) != normalize(
                "NFC", self.confirm.text()
            ):
                raise VaultError("Passphrases do not match.")
            self.vault.unlock(self.phrase.text(), create=self.creating)
        except VaultError as exc:
            self.status.setText(str(exc))
            return
        except (OSError, ValueError):
            self.status.setText("Cannot unlock this local file.")
            return
        finally:
            self.phrase.setText("")
            self.confirm.setText("")
        self.pages.widget(1).setEnabled(True)
        self.pages.setCurrentIndex(1)
        self.lock_now.show()
        self.load()

    def load(self):
        if not self.vault.unlocked:
            return
        self.mask()
        entry = self.vault.get(self.venue.currentText())
        self.key.setText(entry.key if entry else "")
        self.secret.setText(entry.secret if entry else "")
        self.authorize.setChecked(False)
        self.authorize.setVisible(bool(entry))
        self.remove.setVisible(bool(entry))
        self.status.setText("Saved entry" if entry else "No key saved for this exchange.")
        self.timeout.start()

    def commit(self, delete):
        if not self.vault.unlocked:
            return
        venue = self.venue.currentText()
        try:
            if self.vault.get(venue) and not self.authorize.isChecked():
                raise VaultError("Confirm replacement or deletion first.")
            if delete:
                self.vault.remove(venue)
                message = f"{venue} entry removed locally."
            else:
                warning = self.vault.save(venue, Entry(self.key.text(), self.secret.text()))
                message = f"{venue} saved encrypted. Vault locked."
                if warning:
                    message += " " + warning
        except VaultError as exc:
            if not self.vault.unlocked:
                self.lock()
            self.status.setText(str(exc))
            return
        except (OSError, ValueError):
            self.lock()
            self.status.setText("Local vault update failed. Check the file and available disk space.")
            return
        self.lock()
        self.status.setText(message)

    def event(self, event):
        if event.type() == QEvent.WindowDeactivate and hasattr(self, "timeout"):
            self.mask()
        return super().event(event)

    def hideEvent(self, event):
        self.lock()
        super().hideEvent(event)
