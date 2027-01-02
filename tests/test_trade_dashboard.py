"""Signed balances on the setup, review and running dashboards."""

import os
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QLabel

from firomm.execution import OrderRecord, OrderRow, Report, Ticket, new_id
from firomm.model import EPOCH
from firomm.theme import stylesheet
from firomm.trade_dashboard import TradeDashboard
from firomm.trade_dialog import MODES
from firomm.trade_setup import TradeSetup
from firomm.trading import SessionUpdate, preview_details
from tests import delete_widgets
from tests.test_trade_performance import BUY, SECOND, SELL, START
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
        progress = SessionUpdate(
            10, 12, held, risk, D(0), D(0), (), book=price_book(venue=RANGE.venue, at=31000)
        )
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


class SessionResults(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(delete_widgets)
        self.dash = TradeDashboard()
        self.dash.setStyleSheet(stylesheet())
        self.plan = replace(RANGE, venue="MEXC")
        self.ticket = Ticket("MEXC", "buy", D(".54"), D(4), new_id())
        self.update = SessionUpdate(
            10,
            11,
            START,
            None,
            D(0),
            D(0),
            (self.ticket,),
            (Report("bid", D(0), False, "Open"),),
            book=price_book(".55", ".56"),
        )

    def record(self, side, fills, qty, *, status="Cancelled", order_id="id"):
        row = OrderRow(
            1,
            "MEXC",
            side,
            self.ticket.price,
            D(qty),
            sum((f.qty for f in fills), D(0)),
            status,
            True,
            new_id(),
            order_id,
            tuple((f.fee_asset, f.fee) for f in fills),
            sum((f.quote for f in fills), D(0)),
        )
        return OrderRecord(EPOCH, row, fills)

    def finish(self, *records, **kwargs):
        return self.dash.finished([r.order for r in records], session=True, records=records, **kwargs)

    def values(self):
        self.assertTrue(all(not t.isHidden() for t in self.dash.results))
        return [t.value.text() for t in self.dash.results]

    def test_zero_fills_show_account_movement_without_trading_gain(self):
        self.dash.running(self.plan, self.update)
        self.assertEqual(self.values(), ["0", "0", "+5.5"])
        self.assertIn("0 settled fills", self.dash.performance_heading.text())
        self.dash.running(self.plan, replace(self.update, book=price_book(".48", ".49")))
        self.assertEqual(self.values(), ["0", "0", "-2.2"])
        self.assertEqual(self.dash.results[2].value.property("change"), "loss")
        self.finish(self.record("buy", (), 4))
        self.assertEqual(self.values(), ["0", "0", "-2.2"])
        self.assertIn("1 unfilled", self.dash.sides["buy"].note.text())
        self.dash.reset("Setup")
        self.assertTrue(self.dash.performance_heading.isHidden())
        self.assertTrue(all(t.isHidden() for t in self.dash.results))

    def test_live_and_final_volume_fills_and_hold_values_match_with_mixed_fees(self):
        self.dash.running(self.plan, self.update)
        self.dash.running(
            self.plan,
            replace(
                self.update,
                active=(),
                active_reports=(),
                bought=D(4),
                sold=D(2),
                settled=(("buy", BUY), ("buy", SECOND), ("sell", SELL)),
            ),
        )
        self.dash.tick(23)
        self.assertEqual(self.values(), ["3.24", "+0.1748", "+5.6748"])
        heading = self.dash.performance_heading.text()
        self.assertIn("3 settled fills", heading)
        self.assertIn("2 maker   /   1 taker", heading)
        self.assertIn("Matched net 0.117 USDT", self.dash.breakdown.text())
        self.finish(
            self.record("buy", (BUY, SECOND), 4, status="Filled"),
            self.record("sell", (SELL,), 4, order_id="ask"),
            self.record("sell", (), 4, status="Not sent", order_id=""),
        )
        self.assertEqual(self.values(), ["3.24", "+0.1748", "+5.6748"])
        self.assertEqual(self.dash.performance_heading.text(), heading)
        self.assertEqual(self.dash.results[0].note.text(), "6 FIRO traded")
        self.assertIn("Hold value 160.5 USDT", self.dash.results[1].note.text())
        self.assertIn("160.6748 USDT", self.dash.results[2].note.text())
        self.assertIn("1 fully filled", self.dash.sides["buy"].note.text())
        self.assertIn("1 partial", self.dash.sides["sell"].note.text())
        self.assertIn("1 unsent or rejected", self.dash.sides["sell"].note.text())
        self.assertIn("0.004 FIRO, 0.003 USDT", self.dash.summary.text())

    def test_receipt_values_at_the_session_mark_and_gives_its_age_once_it_is_not_fresh(self):
        # The published book is from the check before. The session last valued at 0.48.
        update = replace(self.update, mark=D(".48"), mark_at=30)
        for ended, age in ((89, ""), (215, ", checked 3 min before the session ended")):
            self.dash.running(self.plan, update)
            self.finish(self.record("buy", (), 4), ended=ended)
            self.assertEqual(self.values(), ["0", "0", "-2.2"])
            heading = self.dash.performance_heading.text()
            self.assertTrue(heading.endswith("Last bid 0.48 USDT" + age), heading)

    def test_disputed_or_unknown_quantity_cannot_report_zero_profit(self):
        for status in ("Disputed fill", "Unknown", "Check status"):
            self.dash.running(
                self.plan, replace(self.update, active_reports=(Report("bid", D(0), False, status),))
            )
            self.assertEqual(self.values(), ["0", "—", "—"])
            self.assertFalse(self.dash.quote_map.orders)
            self.assertNotIn("0 of 4", self.dash.sides["buy"].note.text())
        # An interrupted session is not valued, and History gets no bid to value it with.
        self.assertIsNone(self.finish(self.record("buy", (BUY,), 4), interrupted=True))
        self.assertEqual(self.values(), ["1", "—", "—"])

    def test_no_trades_and_unverified_manual_closure_are_distinct(self):
        self.finish()
        self.assertEqual(self.values(), ["0", "—", "—"])
        r = self.record("buy", (), 4, status="Operator verified closed", order_id="")
        self.finish(
            replace(r, order=replace(r.order, filled=None, gross=None)),
            self.record("sell", (SELL,), 4),
        )
        self.assertIn("Bought quantity unknown", self.dash.summary.text())
        self.assertIn("Sold 2 FIRO at 0.58 USDT on average", self.dash.summary.text())
        self.assertIn("Final fees unavailable", self.dash.summary.text())
        self.assertTrue(all(t.isHidden() for t in self.dash.results))
        self.assertIn("unavailable", self.dash.performance_heading.text())
        self.assertIn("1 manually closed", self.dash.sides["buy"].note.text())
        self.assertNotIn("1 order", self.dash.sides["buy"].note.text())
