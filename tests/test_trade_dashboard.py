"""Signed balances on the setup, review and running dashboards."""

import os
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QLabel

from firomm.theme import stylesheet
from firomm.trade_dashboard import TradeDashboard
from firomm.trade_dialog import MODES
from firomm.trade_setup import TradeSetup
from firomm.trading import SessionUpdate, preview_details
from tests import delete_widgets
from tests.test_trading import BOOK, RANGE, price_book


class DashboardBalances(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(delete_widgets)
        self.dash = TradeDashboard()
        self.dash.setStyleSheet(stylesheet())
        self.market = replace(BOOK, firo=D("94.987600"), usdt=D("92.25"))

    def test_setup_edits_preserve_snapshot_until_forgotten(self):
        dash = self.dash
        setup = TradeSetup(MODES)
        self.assertTrue(dash.balances.isHidden())
        dash.set_balances(self.market, now=25)
        setup.mode.select("Two-sided range")
        setup.fields["total"].setText("10")
        dash.draft(setup)
        dash.tick(30)
        self.assertFalse(dash.balances.isHidden())
        self.assertEqual([w.text() for w in dash.available], ["94.9876 FIRO", "92.25 USDT"])
        self.assertEqual(
            [w.text() for w in dash.unavailable], ["5.0124 unavailable", "7.75 unavailable"]
        )
        self.assertEqual(dash.balance_age.text(), "Checked 5s ago")
        self.assertEqual(dash.metrics[0].value.text(), "10")
        dash.set_balances(None)
        dash.draft(setup)
        dash.tick(60)
        self.assertTrue(dash.balances.isHidden())
        self.assertFalse(any(w.text() for w in (*dash.available, *dash.unavailable, dash.balance_age)))

    def test_review_and_running_show_free_first_and_refresh_only_from_account_checks(self):
        dash = self.dash
        dash.set_balances(BOOK)
        profile = Path(self.enterContext(TemporaryDirectory()))
        _, tickets, risk = preview_details(RANGE, self.market, profile, dashboard=True)
        dash.review(RANGE, self.market, tickets, risk, checked_at=4)
        dash.tick(9)
        self.assertTrue(dash.balances.isHidden())
        self.assertEqual(dash.age.text(), "Account checked 5s ago")
        firo, usdt, _ = dash.metrics
        self.assertEqual((firo.title.text(), firo.value.text()), ("Available FIRO", "94.9876"))
        self.assertEqual((usdt.title.text(), usdt.value.text()), ("Available USDT", "92.25"))
        self.assertIn("5.0124 unavailable", firo.note.text())
        self.assertIn("100 total", usdt.note.text())
        held = replace(self.market, usdt=D(0))
        progress = SessionUpdate(10, 12, held, risk, D(0), D(0), (), book=price_book(at=31000))
        dash.running(RANGE, progress)
        dash.tick(32)
        self.assertEqual(usdt.value.text(), "0")
        self.assertIn("100 unavailable", usdt.note.text())
        self.assertIn("Account checked 20s ago", dash.age.text())
        self.assertIn("Book 1s ago", dash.age.text())
        dash.running(RANGE, replace(progress, market=BOOK, checked_at=32))
        self.assertEqual(usdt.value.text(), "100")
        self.assertIn("0 unavailable", usdt.note.text())

    def test_compact_setup_keeps_full_decimal_precision(self):
        dash = self.dash
        amount = D("999999999999.123456789012")
        dash.set_balances(replace(BOOK, total_firo=amount, firo=amount, total_usdt=amount, usdt=amount))
        dash.tick(dash.balance_checked_at + 42)
        dash.resize(480, dash.sizeHint().height())
        dash.show()
        self.app.processEvents()
        self.assertLessEqual(dash.width(), 480)
        for item in dash.balances.findChildren(QLabel):
            self.assertGreaterEqual(item.width(), item.sizeHint().width(), item.text())
            self.assertTrue(dash.balances.rect().contains(item.geometry()), item.text())
        self.assertEqual(dash.available[0].text(), f"{amount} FIRO")
        self.assertEqual(dash.available[1].text(), f"{amount} USDT")

    def test_available_restriction_is_not_mislabeled_as_an_order_lock(self):
        # MEXC can report free=90, available=70 and locked=3.
        # Market preserves the total of 93 and the spendable amount of 70.
        market = replace(BOOK, usdt=D(70), total_usdt=D(93))
        dash = self.dash
        dash.set_balances(market)
        self.assertEqual(dash.available[1].text(), "70 USDT")
        self.assertEqual(dash.unavailable[1].text(), "23 unavailable")
        profile = Path(self.enterContext(TemporaryDirectory()))
        _, tickets, risk = preview_details(RANGE, market, profile, dashboard=True)
        dash.review(RANGE, market, tickets, risk)
        cash = dash.metrics[1]
        self.assertEqual(cash.value.text(), "70")
        self.assertEqual(cash.note.text(), "23 unavailable   ·   93 total")
        dash.running(RANGE, SessionUpdate(10, 12, market, risk, D(0), D(0), ()))
        self.assertEqual(cash.note.text(), "23 unavailable   ·   93 total")
