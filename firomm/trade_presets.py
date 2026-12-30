"""Local named strategies. Exchange limits, authorization and account data stay separate."""

import json
import os
from pathlib import Path
from threading import RLock

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QMessageBox,
    QTextEdit,
    QVBoxLayout,
)

from .execution import TradingError
from .model import TRADING_VENUES
from .trade_drafts import read_settings, write_settings
from .trade_form import FIELDS, field_names, strategy_values
from .trade_setup import button, label
from .venues import local_path

PRESETS = "real-presets.json"
PREFERENCES = "real-preferences.json"
_PREFERENCE_LOCK = RLock()
_REFUSED_PRICES = {}


def preferences(profile):
    try:
        raw = read_settings(Path(profile) / PREFERENCES)
    except (ValueError, OSError, RecursionError):
        return {}
    prefs = {}
    if raw.get("venue") in TRADING_VENUES:
        prefs["venue"] = raw["venue"]
    prefs["advanced"] = raw.get("advanced") is True
    if type(raw.get("chart")) is int and 0 <= raw["chart"] < 3:
        prefs["chart"] = raw["chart"]
    if raw.get("light_theme") is True:
        prefs["light_theme"] = True
    if raw.get("notify_end") is True:
        prefs["notify_end"] = True
    venues = raw.get("auto_prices")
    if (
        isinstance(venues, list)
        and 0 < len(venues) <= len(TRADING_VENUES)
        and all(venue in TRADING_VENUES for venue in venues)
        and len(set(venues)) == len(venues)
    ):
        allowed = [venue for venue in venues if not price_refused(profile, venue)]
        if allowed:
            prefs["auto_prices"] = allowed
    rect = raw.get("window")
    if (
        isinstance(rect, list)
        and len(rect) == 4
        and all(type(x) is int and abs(x) < 100000 for x in rect)
    ):
        prefs["window"] = rect
    return prefs


def price_refused(profile, venue):
    with _PREFERENCE_LOCK:
        return venue in _REFUSED_PRICES.get(Path(profile) if profile is not None else None, ())


def allow_price_feed(profile, venue):
    """Only a new explicit confirmation can clear an access refusal."""
    with _PREFERENCE_LOCK:
        profile = Path(profile)
        if refused := _REFUSED_PRICES.get(profile):
            refused.discard(venue)
            if not refused:
                del _REFUSED_PRICES[profile]


def save_preferences(profile, settings):
    """Serialize display saves with late public refusals from a closed panel."""
    with _PREFERENCE_LOCK:
        settings = dict(settings)
        settings["auto_prices"] = [
            venue for venue in settings.get("auto_prices", ()) if not price_refused(profile, venue)
        ]
        return write_settings(Path(profile) / PREFERENCES, settings)


def save_price_preference(profile, venues):
    """Save immediately so an explicit disconnect survives an interrupted session."""
    with _PREFERENCE_LOCK:
        return save_preferences(profile, {**preferences(profile), "auto_prices": sorted(venues)})


def refuse_price_feed(profile, venue):
    """Remember a refusal before its worker or owning panel can disappear."""
    if profile is None:
        return
    with _PREFERENCE_LOCK:
        _REFUSED_PRICES.setdefault(Path(profile), set()).add(venue)
        save_price_preference(profile, preferences(profile).get("auto_prices", ()))


def validated(item, venue):
    if (
        not isinstance(item, dict)
        or set(item) != {"venue", "mode", "fields"}
        or item["venue"] != venue
        or venue not in TRADING_VENUES
    ):
        raise ValueError
    mode = item["mode"]
    fields = item["fields"]
    if (
        not isinstance(mode, str)
        or not isinstance(fields, dict)
        or set(fields) != set(field_names(mode))
    ):
        raise ValueError
    if any(
        not isinstance(value, str) or value.strip() != value or len(value) > 28
        for value in fields.values()
    ):
        raise ValueError
    strategy_values(mode, fields)
    return item


def import_preset(path, venue):
    raw = read_settings(path)
    if set(raw) != {"version", "strategy"}:
        raise ValueError
    return validated(raw["strategy"], venue)


def export_preset(path, item, *, omit_target=False):
    path = local_path(Path(path))
    if path.suffix.lower() != ".json":
        raise ValueError
    item = validated(item, item["venue"])
    if omit_target and item["mode"] == "Two-sided range":
        # Keep the saved strategy intact. A skew has no meaning without its target.
        item = {**item, "fields": {**item["fields"], "target_firo": "", "skew_bp": ""}}
    data = json.dumps({"version": 1, "strategy": item}, indent=2)
    # Exclusive create: an export can never replace a profile file or an older export.
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "w", encoding="utf8"
    ) as stream:
        stream.write(data + "\n")


def _valid_name(name):
    return (
        isinstance(name, str) and 1 <= len(name) <= 48 and name.strip() == name and name.isprintable()
    )


def read_presets(profile):
    try:
        raw = read_settings(Path(profile) / PRESETS)
    except FileNotFoundError:
        return {}
    rows = raw.get("presets")
    if not isinstance(rows, dict) or not all(_valid_name(key) for key in rows):
        raise ValueError
    for row in rows.values():
        if not isinstance(row, dict) or "venue" not in row:
            raise ValueError
        validated(row, row["venue"])
    return rows


class PresetDialog(QDialog):
    """A choice edits the form only. No profile-derived name is ever used as a file path."""

    def __init__(self, parent, profile, venue, mode, values, *, budget_pending):
        super().__init__(parent)
        self.setWindowTitle(f"{venue} · Strategy presets")
        self.resize(590, 470)
        self.venue = venue
        self.path = Path(profile) / PRESETS
        self.current = {
            "venue": venue,
            "mode": mode,
            "fields": {k: values[k] for k in field_names(mode)},
        }
        self.budget_pending = budget_pending
        self.choice = None
        box = QVBoxLayout(self)
        box.setSpacing(10)
        box.addWidget(label(f"{venue}   /   Strategy presets", "title"))
        box.addWidget(
            label(
                "Save this strategy’s numeric settings, including suggestions. A suggested inventory target may equal your exact FIRO balance. Other sizes may also reveal holdings. Limits stay with the exchange. Stored locally in plain text. Keep secrets out of preset names.",
                "muted",
                wrap=True,
            )
        )
        try:
            self.items = read_presets(profile)
        except (OSError, ValueError, RecursionError):
            self.items = None
        self.list = QComboBox()
        self.list.setAccessibleName("Saved strategy")
        self.list.currentIndexChanged.connect(self.compare)
        box.addWidget(self.list)
        self.detail = QTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setAccessibleName("Differences from the current setup")
        box.addWidget(self.detail, 1)
        manage = QHBoxLayout()
        self.save_button = button("Save current…", self.save_current)
        self.import_button = button("Import…", self.read_file)
        self.save_button.setEnabled(self.items is not None)
        self.import_button.setEnabled(self.items is not None)
        manage.addWidget(self.save_button)
        manage.addWidget(self.import_button)
        self.actions = [
            button("Rename…", lambda: self.name_item(self.selected(), rename=True)),
            button("Duplicate…", lambda: self.name_item(self.selected())),
            button("Export…", self.write_file),
            button("Delete…", self.remove),
        ]
        for action in self.actions:
            manage.addWidget(action)
        box.addLayout(manage)
        self.notice = label(style="warning", wrap=True)
        self.notice.hide()
        box.addWidget(self.notice)
        bottom = QHBoxLayout()
        self.load_button = button("Load into setup", self.use, "primary")
        bottom.addWidget(button("Clear exchange drafts…", self.clear_drafts))
        bottom.addStretch()
        bottom.addWidget(button("Close", self.reject))
        bottom.addWidget(self.load_button)
        box.addLayout(bottom)
        self.refresh()

    def selected(self):
        return self.items[self.list.currentText()]

    def refresh(self, name=""):
        self.list.blockSignals(True)
        self.list.clear()
        self.list.addItems(
            sorted(
                (key for key, item in (self.items or {}).items() if item["venue"] == self.venue),
                key=str.casefold,
            )
        )
        if name:
            self.list.setCurrentText(name)
        self.list.blockSignals(False)
        self.compare()

    def compare(self):
        enabled = self.list.currentIndex() >= 0
        for widget in [self.list, self.load_button, *self.actions]:
            widget.setEnabled(enabled)
        if not enabled:
            self.detail.setPlainText(
                "No presets for this exchange. Complete the strategy fields and choose Save current."
                if self.items is not None
                else "Cannot read real-presets.json. Check the local file before adding presets. No presets have been changed."
            )
            return
        item = self.selected()
        current = self.current["fields"] if self.current is not None else None
        title = "Current → Preset" if current is not None else "Preset"
        lines = [f"{item['mode']}   ·   {title}", ""]
        for key in field_names(item["mode"]):
            new = item["fields"][key] or "—"
            old = (current.get(key) or "—") if current is not None else new
            change = f"{old} → {new}" if old != new else new
            lines.append(f"{FIELDS[key]}    {change}")
        self.detail.setPlainText("\n".join(lines))

    def invalidate_current(self):
        """A setup lock must retire this dialog's copy, including during naming."""
        self.current = None
        self.save_button.setEnabled(False)
        self.compare()
        self.feedback("Unsaved setup cleared. Review setup and reopen Presets before saving it.")

    def feedback(self, text):
        self.notice.setText(text)
        self.notice.show()

    def commit(self, updated, name=""):
        if not write_settings(self.path, {"presets": updated}):
            self.feedback("Could not save presets. Check storage and profile permissions.")
            return
        self.items = updated
        self.notice.hide()
        self.refresh(name)

    def name_item(self, item=None, *, rename=False):
        name, ok = QInputDialog.getText(self, "Strategy name", "Unique name (up to 48 characters)")
        if not ok:
            return
        # New exchange rules may invalidate an applied size even during naming.
        if item is None:
            if not self.budget_ready():
                return
            item = self.current
        name = name.strip()
        if not _valid_name(name) or any(n.casefold() == name.casefold() for n in self.items):
            self.feedback("Choose a new name with 1 to 48 printable characters.")
            return
        updated = self.items.copy()
        if rename:
            del updated[self.list.currentText()]
        updated[name] = item
        self.commit(updated, name)

    def budget_ready(self):
        if self.current is None:
            self.feedback("Unsaved setup cleared. Review setup and reopen Presets before saving it.")
            return False
        if self.budget_pending():
            self.feedback("Apply the budget size in setup before saving.")
            return False
        return True

    def save_current(self):
        if not self.budget_ready():
            return
        try:
            validated(self.current, self.venue)
        except TradingError as exc:
            self.feedback(str(exc))
            return
        except ValueError:
            self.feedback("Complete the strategy fields first.")
            return
        self.name_item()

    def remove(self):
        if (
            QMessageBox.question(
                self,
                "Delete preset",
                "Delete the selected local preset?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            == QMessageBox.Yes
        ):
            updated = self.items.copy()
            del updated[self.list.currentText()]
            self.commit(updated)

    def read_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import strategy", "", "Strategy (*.json)")
        if not path:
            return
        try:
            item = import_preset(path, self.venue)
        except (OSError, ValueError, RecursionError):
            self.feedback(f"Choose a valid {self.venue} strategy JSON file on this device.")
            return
        self.name_item(item)

    def write_file(self):
        item = self.selected()
        omit_target = False
        if item["fields"].get("target_firo"):
            prompt = QMessageBox(self)
            prompt.setWindowTitle("Review strategy before sharing")
            prompt.setIcon(QMessageBox.Warning)
            prompt.setText(
                "The inventory target may equal your exact FIRO balance. "
                "Other numeric settings can also reveal holdings. Review the file before sharing."
            )
            omit = prompt.addButton("Omit target and skew", QMessageBox.AcceptRole)
            prompt.addButton("Keep complete strategy", QMessageBox.ActionRole)
            cancel = prompt.addButton(QMessageBox.Cancel)
            prompt.setDefaultButton(cancel)
            prompt.exec()
            clicked = prompt.clickedButton()
            omit_target = clicked is omit
            prompt.deleteLater()
            if clicked in (None, cancel):
                return
        path, _ = QFileDialog.getSaveFileName(
            self, "Export to a new file", "strategy.json", "Strategy (*.json)"
        )
        if path:
            try:
                export_preset(path, item, omit_target=omit_target)
                self.feedback("Exported the selected strategy.")
            except (OSError, ValueError):
                self.feedback(
                    "Choose a new local .json filename. Existing files are never overwritten."
                )

    def use(self):
        if self.list.currentIndex() >= 0:
            self.choice = self.selected()
            self.accept()

    def clear_drafts(self):
        if (
            QMessageBox.question(
                self,
                "Clear remembered settings",
                f"Clear all {self.venue} strategy drafts and unsaved entries? Saved daily limits, named presets, keys and orders will stay in place.",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            == QMessageBox.Yes
        ):
            self.choice = "clear"
            self.accept()
