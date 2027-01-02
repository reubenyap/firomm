"""Edit local API keys. Check unresolved orders before changing a trading key."""

import time
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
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

from .execution import (
    TradingError,
    bound,
    can_verify,
    foreign,
    outstanding,
    pending,
    rebind_all,
)
from .reads import ReadError
from .trading import check_key
from .vault import MIN_PHRASE, TRADING_SLOTS, Entry, Vault, VaultError, trading_slot

BICONOMY_ACCESS = "Use an approved Biconomy V3 account with only asset.read, spot.read and spot.write."
# Ends the status line when the checked key is not the one an unresolved order is bound to.
_OTHER_KEY = (
    " An order is unresolved under another key. Use Check status in Real trading: "
    "this key is accepted once it finds that order. It must belong to the same exchange account."
)
# The key check looked for the orders the saved key is bound to, and the new key missed one.
_UNFOUND = (
    "This key has not found the unresolved order on {venue}, or {venue} described it in a way "
    "FiroMM cannot read. Use a key of the same {venue} account. If the order is already closed, "
    "resolve it in Real trading with the saved key first."
)
_TAKEN_OVER = " The unresolved order is now handled with this key."
# The vault write failed after the hand-over, and the orders could not be handed back either.
_STRANDED = (
    "Nothing was saved, and the unresolved order is now tied to the key you entered. "
    "Check and save this same key again."
)
# Biconomy has no lookup by our order ID, so Real trading never accepts another key there.
_OTHER_BICONOMY_KEY = (
    " An order is unresolved under another key. Biconomy orders can only be checked or "
    "cancelled with the key that placed them. With this key, Verify manually in Real trading "
    "can only close an order that Biconomy never acknowledged."
)


_SCOPES = {
    "MEXC trading": "Use only SPOT_ACCOUNT_READ, SPOT_DEAL_READ and SPOT_DEAL_WRITE.",
    "MEXC": "Use only SPOT_ACCOUNT_READ and SPOT_DEAL_READ.",
    "NonKYC trading": "Enable only account reads and spot trading on NonKYC.",
    "NonKYC": "Use a read-only NonKYC key with trading disabled.",
    "Biconomy trading": BICONOMY_ACCESS,
}


def _verify(slot, entry, cancelled, results, find=()):
    venue = slot.removesuffix(" trading")
    error = ""
    found = {}
    try:
        # Orders to look up are passed only when the new key has to find some.
        extra = {"find": find} if find else {}
        found = check_key(venue, entry, cancelled, trading=slot in TRADING_SLOTS, **extra) or {}
        if any(found.get(ticket.client_id) is None for ticket in find):
            error = _UNFOUND.format(venue=venue)
    except ReadError as exc:
        if exc.retry_after or exc.status == 429:
            error = f"{venue} rate limit reached. Wait before retrying."
        else:
            error = f"Could not verify with {venue}. Check the key, secret, permissions, IP restrictions and connection."
    except Exception:  # noqa: BLE001 - never display request details or credentials
        error = "Key check failed. Check the connection and try again."
    if not cancelled.is_set():
        results.put((slot, entry, error, found))


def _field(name):
    field = QLineEdit()
    field.setAccessibleName(name)
    field.setEchoMode(QLineEdit.Password)
    field.setContextMenuPolicy(Qt.NoContextMenu)
    field.setInputMethodHints(Qt.ImhHiddenText | Qt.ImhSensitiveData | Qt.ImhNoPredictiveText)
    field.setDragEnabled(False)
    field.setAcceptDrops(False)
    return field


class _IdleTimer(QTimer):
    """Check the deadline before accepting input or results queued ahead of Qt's timeout."""

    def __init__(self, parent):
        super().__init__(parent, interval=60_000, singleShot=True)
        self._started = None
        self.timeout.connect(self.clear)

    def clear(self):
        self.stop()
        self._started = None

    def expired(self):
        if self._started is None:
            return False
        start, wall = self._started
        elapsed = time.monotonic() - start
        # One clock may pause during sleep. Use the same tolerance as the trading screen.
        if 0 <= elapsed < self.interval() / 1000 and abs(time.time() - wall - elapsed) <= 3:
            return False
        self.timeout.emit()
        return True

    def refresh(self):
        if self.expired():
            return False
        self._started = time.monotonic(), time.time()
        self.start(60_000)
        return True


class KeyDialog(QDialog):
    def __init__(self, parent, profile: Path, venue: str, mode: str):
        super().__init__(parent)
        self.profile = profile
        self.vault = Vault(profile)
        self._check = None
        self.last_saved = None
        self.poll = QTimer(self, interval=50)
        self.poll.timeout.connect(self.receive)
        self.setWindowTitle(f"{mode}   /   Local API keys")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 22, 22, 22)
        layout.setSpacing(14)
        self.heading = QLabel()
        self.heading.setObjectName("title")
        layout.addWidget(self.heading)
        self.info = QLabel()
        self.info.setWordWrap(True)
        layout.addWidget(self.info)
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
        self.phrase.setToolTip(
            "This local passphrase encrypts your API keys. Keep a copy somewhere safe."
        )
        self.confirm.setToolTip("Type the same vault passphrase again.")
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
        self.venue.setToolTip("Use separate keys for real trading and read-only account snapshots.")
        for slot in _SCOPES:
            self.venue.addItem(slot if slot in TRADING_SLOTS else f"{slot} read only", slot)
        self.venue.setCurrentIndex(
            self.venue.findData(venue if venue in _SCOPES else trading_slot("Biconomy"))
        )
        self.venue.currentIndexChanged.connect(self.load)
        fields.addRow("Exchange and purpose", self.venue)
        self.scope = QLabel()
        self.scope.setWordWrap(True)
        fields.addRow(self.scope)
        self.key = _field("API key")
        self.secret = _field("API secret")
        self.key.setPlaceholderText("Paste the API key from the exchange")
        self.secret.setPlaceholderText("Paste its matching secret")
        self.key.setToolTip("The API key identifies this account to the selected exchange.")
        self.secret.setToolTip("FiroMM signs requests locally with this secret.")
        self.secret_label = QLabel()
        fields.addRow("API key", self.key)
        fields.addRow(self.secret_label, self.secret)
        self.show_values = QPushButton("Hold to reveal")
        self.show_values.pressed.connect(lambda: self.mask(False))
        self.show_values.released.connect(self.mask)
        self.show_values.setToolTip("Keep this button pressed to view the key and secret.")
        fields.addRow(self.show_values)
        self.permission = QCheckBox("I verified these permissions on the exchange.")
        self.permission.setToolTip(
            "The check confirms signed read access only. Verify permissions on the exchange."
        )
        fields.addRow(self.permission)
        self.authorize = QCheckBox("Allow replacement or deletion of this saved entry")
        self.authorize.setToolTip("Required to change a saved key or remove it from this profile.")
        fields.addRow(self.authorize)
        controls = QHBoxLayout()
        self.remove = QPushButton("Delete entry")
        self.remove.setToolTip("Remove the local copy. Revoke the key separately on the exchange.")
        self.remove.setObjectName("danger")
        self.remove.clicked.connect(lambda: self.commit(True))
        controls.addWidget(self.remove)
        self.save = QPushButton("Check and save")
        self.save.setToolTip(
            "Run a signed read, then encrypt the key and secret if the check succeeds."
        )
        for field in (self.key, self.secret):
            field.textChanged.connect(self._edited)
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
        self.timeout = _IdleTimer(self)
        self.timeout.timeout.connect(self.lock)
        for field in (self.phrase, self.confirm, self.key, self.secret):
            field.textEdited.connect(self.timeout.refresh)
        self.setMinimumWidth(max(520, self.minimumSizeHint().width()))
        self.lock()

    def mask(self, hidden=True):
        if not hidden and (not self.vault.unlocked or self.timeout.expired()):
            return
        for field in (self.key, self.secret):
            field.setEnabled(hidden)
            field.setEchoMode(QLineEdit.Password if hidden else QLineEdit.Normal)

    def cancel_check(self):
        if self._check:
            cancelled, _ = self._check
            cancelled.set()
            self._check = None
            self.poll.stop()
            self.pages.setEnabled(True)

    def lock(self):
        self.cancel_check()
        self.timeout.clear()
        self.permission.setChecked(False)
        self.heading.setText("1 of 2   /   Unlock API keys")
        self.info.setText(
            "Your vault keeps API keys encrypted on this device. Use a local passphrase, separate from your exchange password."
        )
        self.mask()
        for field in (self.phrase, self.confirm, self.key, self.secret):
            field.setText("")
        self.authorize.setChecked(False)
        self.vault.lock()
        if self.venue.findData("Biconomy") >= 0:
            self.venue.removeItem(self.venue.findData("Biconomy"))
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
        if self.creating:
            self.heading.setText("1 of 2   /   Create your key vault")
        self.hint.setText(
            f"Choose a unique passphrase of at least {MIN_PHRASE} characters. There is no recovery if you forget it."
            if self.creating
            else "Unlock this profile's saved entries with the vault passphrase."
        )
        self.confirm.parentWidget().layout().setRowVisible(self.confirm, self.creating)
        self.unlock.setText("Continue to API key" if self.creating else "Unlock API keys")
        self.unlock.setEnabled(True)
        self.status.setText("No saved entries" if self.creating else "Locked")
        self.phrase.setFocus()

    def enter_phrase(self):
        if self.creating:
            self.confirm.setFocus()
        else:
            self.open_vault()

    def open_vault(self):
        if not self.unlock.isEnabled() or self.vault.unlocked or self.timeout.expired():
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
        self.heading.setText("2 of 2   /   Check your API key")
        self.info.setText(
            "Use separate keys for trading and account reads. Disable withdrawals and transfers. Checking sends the API key and a signed read request to the selected exchange. The secret stays here. No orders are placed."
        )
        if self.vault.get("Biconomy") and self.venue.findData("Biconomy") < 0:
            self.venue.addItem("Biconomy (legacy, view or delete)", "Biconomy")
        self.pages.setCurrentIndex(1)
        self.lock_now.show()
        self.load()

    def load(self):
        if not self.vault.unlocked or not self.timeout.refresh():
            return
        self.cancel_check()
        self.mask()
        slot = self.venue.currentData()
        legacy = slot == "Biconomy"
        scope = _SCOPES.get(
            slot,
            "This older entry can only be viewed or deleted. Choose Biconomy trading to add a key.",
        )
        manual = slot.startswith(("NonKYC", "Biconomy trading"))
        if manual:
            scope += " The check confirms read access only. Verify permissions yourself."
        self.scope.setText(scope)
        self.permission.setVisible(manual)
        title = "API secret" if legacy else "API secret (required)"
        self.secret_label.setText(title)
        self.secret.setAccessibleName(title)
        entry = self.vault.get(slot)
        self.key.setReadOnly(legacy)
        self.secret.setReadOnly(legacy)
        self.key.setText(entry.key if entry else "")
        self.secret.setText(entry.secret if entry else "")
        self._edited()
        self.authorize.setChecked(False)
        self.authorize.setVisible(bool(entry))
        self.remove.setVisible(bool(entry))
        self.save.setVisible(not legacy)
        self.status.setText("Saved entry" if entry else "No key saved for this exchange.")

    def _edited(self):
        self.permission.setChecked(False)
        if self.vault.unlocked:
            saved = self.vault.get(self.venue.currentData())
            same = saved and saved.key == self.key.text() and saved.secret == self.secret.text()
            self.save.setText("Check saved key" if same else "Check and save")

    def commit(self, delete, *, checked=None, found=None):
        if not self.vault.unlocked or self._check or self.timeout.expired():
            return
        slot = self.venue.currentData()
        try:
            saved = self.vault.get(slot)
            entry = None if delete else Entry(self.key.text(), self.secret.text())
            if saved and saved != entry and not self.authorize.isChecked():
                raise VaultError("Confirm replacement or deletion first.")
            order = pending(self.profile) if slot in TRADING_SLOTS else None
            held = bool(order) and trading_slot(order.venue) == slot
            if held and delete:
                raise VaultError("Resolve the order in Real trading before changing this key.")
            # A key other than the one the order is bound to may be saved. Real trading
            # accepts it for that order only after a signed lookup with it has found the order.
            # Unresolved orders always share one exchange, so any such order is this slot's.
            others = foreign(self.profile, entry.key) if held else ()
            if (
                others
                and slot.startswith("Biconomy")
                and not all(
                    can_verify(self.profile, ticket)
                    for ticket in outstanding(self.profile)
                    if ticket.client_id in others
                )
            ):
                # Biconomy has no such lookup. Another key could only close by hand an order
                # that Biconomy never acknowledged, so the key of a known order must stay.
                # This call refuses the key with the journal's own text.
                outstanding(self.profile, entry.key)
            # An order the exchange acknowledged stays with its key, and the typed phrases of
            # Real trading need that key. A key that is to replace it must therefore find
            # every such order first. The key check looks them up, and the save hands them over.
            moving = (
                bound(self.profile, saved.key)
                if others and saved and saved.key != entry.key and not slot.startswith("Biconomy")
                else ()
            )
            other = bool(set(others) - {ticket.client_id for ticket in moving})
            # The journal may have blocked while checking outstanding orders.
            if self.timeout.expired():
                return
            if delete:
                self.vault.remove(slot)
                self.last_saved = None
                message = f"{slot} entry removed locally."
            else:
                if slot not in _SCOPES or not entry.secret:
                    raise VaultError("Enter the paired API secret.")
                self.vault.validate_entry(slot, entry)
                if not self.permission.isHidden() and not self.permission.isChecked():
                    raise VaultError("Confirm the key permissions on the exchange first.")
                if checked is None:
                    self.start_check(slot, entry, moving)
                    return
                if checked != (slot, entry):
                    raise VaultError("API fields changed. Check the key again.")
                ids = found or {}
                if any(not ids.get(ticket.client_id) for ticket in moving):
                    raise VaultError("Unresolved orders changed. Check the key again.")
                # Hand the orders over before the saved key is replaced. If the save then
                # fails, the vault still holds the saved key, so the orders go back to it:
                # a key that is in no vault must not be the only one that can close them.
                handed = [(t, ids[t.client_id]) for t in moving]
                if handed:
                    rebind_all(self.profile, entry.key, handed)
                if saved != entry:
                    try:
                        self.vault.save(slot, entry)
                    except (VaultError, OSError, ValueError):
                        if handed:
                            try:
                                rebind_all(self.profile, saved.key, handed)
                            except TradingError:
                                # Neither file could be written. The orders stay with the
                                # entered key, so say that exactly this key has to be saved.
                                raise VaultError(_STRANDED) from None
                        elif held and saved and saved.key != entry.key:
                            # An earlier attempt may have left the orders with this key.
                            # The instruction must not get lost when the write fails again.
                            # It belongs to the trading entry of the order's exchange alone.
                            # In the read-only entry, saving this key would repair nothing.
                            try:
                                stranded = bound(self.profile, entry.key)
                            except TradingError:
                                stranded = ()
                            if stranded:
                                raise VaultError(_STRANDED) from None
                        raise
                self.last_saved = slot
                scope = "Key and permissions" if slot.startswith("MEXC") else "Read access"
                action = "Saved encrypted." if saved != entry else "Saved key unchanged."
                message = f"{scope} verified. {action} Vault locked."
                if moving:
                    message += _TAKEN_OVER
                if other:
                    message += _OTHER_BICONOMY_KEY if slot.startswith("Biconomy") else _OTHER_KEY
        except (VaultError, TradingError) as exc:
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

    def start_check(self, slot, entry, find=()):
        self.mask()
        self.pages.setEnabled(False)
        self.status.setText(f"Checking {self.venue.currentText()}… Lock to cancel.")
        self._check = (Event(), Queue())
        try:
            Thread(target=_verify, args=(slot, entry, *self._check, find), name="check-api-key").start()
        except RuntimeError:
            self.cancel_check()
            self.status.setText("Could not start the key check. Nothing was saved.")
            return
        self.poll.start()

    def receive(self):
        if not self._check or self.timeout.expired():
            return
        try:
            slot, entry, error, found = self._check[1].get_nowait()
        except Empty:
            return
        self.cancel_check()
        if error:
            self.status.setText(error + " Nothing was saved.")
            return
        # Recheck replacement consent and any pending order after the network round trip.
        self.commit(False, checked=(slot, entry), found=found)

    def event(self, event):
        if event.type() == QEvent.WindowDeactivate and hasattr(self, "timeout"):
            self.mask()
        return super().event(event)

    def hideEvent(self, event):
        self.lock()
        super().hideEvent(event)
