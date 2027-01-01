"""A compact view of the desk's existing checks and session progress."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QSizePolicy, QVBoxLayout

from .trade_setup import button, label


class TradingStatus(QFrame):
    def __init__(self, activate):
        super().__init__()
        self.setObjectName("card")
        self.setAccessibleName("Trading status and next action")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        box = QVBoxLayout(self)
        box.setContentsMargins(12, 8, 12, 8)
        box.setSpacing(3)
        row = QHBoxLayout()
        self.heading = label(style="subhead", wrap=True)
        self.action = button("", activate)
        row.addWidget(self.heading, 1)
        row.addWidget(self.action)
        box.addLayout(row)
        self.detail = label(style="muted", wrap=True)
        self.detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.addWidget(self.detail)

    def display(self, state, detail, action=""):
        self.heading.setText(state)
        # Keep the panel compact. The existing response panel retains the
        # complete calculation or error, also available here as a tooltip.
        brief = " ".join(detail.splitlines()).strip()
        if len(brief) > 260:
            # Stop at a sentence end where there is one, so that no number or hint is cut
            # in half. The text in full follows in the response panel.
            end = brief.rfind(". ", 120, 259)
            brief = brief[: end + 1] + " …" if end > 0 else brief[:257] + "…"
        self.detail.setText(brief)
        self.detail.setToolTip(detail)
        self.detail.setVisible(bool(brief))
        self.action.setText(action)
        self.action.setVisible(bool(action))
        self.setAccessibleDescription(f"{state}. {detail}")
