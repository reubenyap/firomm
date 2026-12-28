"""The pinned amount authorizes a whole session, including delayed orders."""

import os
import unittest
from dataclasses import replace
from decimal import Decimal as D
from decimal import localcontext
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QLabel

from firomm.theme import stylesheet
from firomm.trade_dashboard import SessionSummary, TradeDashboard
from firomm.trading import preview_details
from tests import delete_widgets
from tests.test_trading import BOOK, MANUAL, RANGE


class SessionSummaryTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(delete_widgets)
        self.summary = SessionSummary()
        self.summary.setStyleSheet(stylesheet())

    def test_authorization_uses_checked_cap_instead_of_first_quote(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        _, orders, risk = preview_details(RANGE, BOOK, profile, dashboard=True)
        dashboard = TradeDashboard()
        dashboard.review(RANGE, BOOK, orders, risk)
        self.assertEqual(dashboard.heading.text(), "First proposed orders")
        self.assertLess(orders[0].qty, RANGE.total)
        s = self.summary
        s.display(RANGE)
        s.set_countdown("Confirm in 60s")
        self.assertEqual(s.cap.accessibleName(), "Cap per side 6 FIRO")
        self.assertEqual(s.amount.accessibleName(), "Max buy incl. fees 3.6072 USDT")
        self.assertEqual(s.duration.text(), "2 min")
        self.assertIn(RANGE.venue, s.venue.text())
        self.assertEqual(s.countdown.text(), "Confirm in 60s")

    def test_paced_order_can_wait_while_the_session_cap_still_applies(self):
        plan = replace(MANUAL, mode="Buyback", clip=D(3), participation=D(5), minutes=120)
        profile = Path(self.enterContext(TemporaryDirectory()))
        _, orders, risk = preview_details(plan, BOOK, profile, dashboard=True)
        self.assertFalse(orders)
        dashboard = TradeDashboard()
        dashboard.review(plan, BOOK, orders, risk)
        self.assertEqual(dashboard.heading.text(), "No immediate order proposed")
        self.assertIn("place orders later", dashboard.summary.text())
        self.summary.display(plan)
        self.assertEqual(self.summary.cap.accessibleName(), "Buy cap 5 FIRO")
        self.assertEqual(self.summary.amount.text(), "2.8056 USDT")

    def test_sell_preview_replaces_buy_budget_and_old_countdown(self):
        s = self.summary
        s.display(MANUAL)
        s.set_countdown("Confirm in 6s")
        for mode in ("Limit sell", "Liquidation"):
            with self.subTest(mode=mode):
                s.display(replace(MANUAL, mode=mode, clip=D(3), participation=D(5)))
                self.assertEqual(s.cap.accessibleName(), "Sell cap 5 FIRO")
                self.assertEqual(s.amount.accessibleName(), "Full sale at floor before fees 2.8 USDT")
                self.assertEqual(s.countdown.text(), "")

    def test_full_precision_survives_small_decimal_context_and_compact_width(self):
        largest = D("999999999999.999999999999")
        plan = replace(RANGE, total=largest, upper=largest, fee_pct=D("0.123456789123"), minutes=1440)
        with localcontext() as ctx:
            ctx.prec = 80
            expected = plan.buy_cost(plan.total)
            ctx.prec = 8
            self.summary.display(plan)
        s = self.summary
        self.assertEqual(s.amount.text(), f"{expected:f} USDT")
        s.set_countdown("Confirm in 60s")
        s.resize(900, s.sizeHint().height())
        s.show()
        self.app.processEvents()
        self.assertLessEqual(s.width(), 900)
        self.assertGreater(s.amount.y(), s.cap.geometry().bottom())
        for widget in s.findChildren(QLabel):
            self.assertGreaterEqual(widget.width(), widget.sizeHint().width(), widget.text())
            self.assertTrue(s.rect().contains(widget.geometry()), widget.text())
        s.display(MANUAL)
        self.app.processEvents()
        self.assertEqual(s.amount.y(), s.cap.y())
