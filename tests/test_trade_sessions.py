"""Completed sessions in a disposable real-order journal."""

import csv
import json
import os
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from firomm.execution import (
    Fill,
    OrderFilter,
    Ticket,
    TradingError,
    dashboard_records,
    new_id,
    order_records,
    reconcile,
    reserve,
)
from firomm.model import EPOCH
from firomm.trade_form import field_names
from firomm.trade_history import TradeHistory, export_rows, save_session
from tests import delete_widgets
from tests.test_trading import MANUAL, RANGE, fills, report


class SessionHistoryTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.profile / "real-orders.sqlite"
        self.enterContext(patch("firomm.execution.time.time", return_value=100))
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(delete_widgets)

    def trade(self, venue="MEXC", side="buy"):
        ticket = Ticket(venue, side, D(".55"), D(3), new_id())
        reserve(self.profile, ticket, "key")
        closed = report(ticket, 2, terminal=True)
        reconcile(self.profile, ticket, closed, fills=fills(ticket, closed))
        return dashboard_records(self.profile, venue)[0]

    def dialog(self, **kwargs):
        dialog = TradeHistory(None, self.profile, "MEXC", **kwargs)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        return dialog

    def test_exact_membership_across_filters_pages_and_both_exports(self):
        old, first, other, second = [self.trade() for _ in range(4)]
        self.assertFalse(list(order_records(self.profile, OrderFilter(session=1))))
        session = save_session(self.profile, 100, MANUAL, (first, second))
        save_session(self.profile, 100, MANUAL, (other,))
        before = self.path.read_bytes()
        filters = OrderFilter(session=session)
        self.assertEqual(list(order_records(self.profile, filters)), [second, first])
        self.assertEqual(list(order_records(self.profile, filters, limit=1, offset=1)), [first])
        for more in ({"side": "sell"}, {"since": 101}, {"terminal": False}, {"venue": "NonKYC"}):
            self.assertFalse(list(order_records(self.profile, replace(filters, **more))))
        for include_fills in (False, True):
            path = self.profile / f"{include_fills}.csv"
            list(export_rows(self.profile, path, filters, fills=include_fills))
            with path.open(newline="", encoding="utf8") as data:
                ids = [row["client_id"] for row in csv.DictReader(data)]
            self.assertEqual(ids, [second.order.client_id, first.order.client_id])
        self.assertIn(old, list(order_records(self.profile, OrderFilter())))
        self.assertEqual(self.path.read_bytes(), before)

    def test_damaged_membership_blocks_summary_reuse_and_both_filtered_exports(self):
        buy, sell = self.trade(), self.trade(side="sell")
        extra, other = self.trade(), self.trade("NonKYC")
        session = save_session(self.profile, 100, replace(RANGE, venue="MEXC"), (buy, sell))
        filters = OrderFilter(venue="MEXC", side="buy", session=session)
        with closing(sqlite3.connect(self.path)) as db:
            for replacement in (None, "missing", other.order.client_id, extra.order.client_id):
                with self.subTest(replacement=replacement):
                    with db:
                        db.execute(
                            "DELETE FROM session_orders WHERE client_id<>?", (buy.order.client_id,)
                        )
                        if replacement:
                            db.execute("INSERT INTO session_orders VALUES(?,?)", (session, replacement))
                    with self.assertRaisesRegex(TradingError, "Incomplete session"):
                        list(order_records(self.profile, filters, limit=1))
                    for include_fills in (False, True):
                        path = self.profile / "partial.csv"
                        with self.assertRaisesRegex(TradingError, "Incomplete session"):
                            list(export_rows(self.profile, path, filters, fills=include_fills))
                        self.assertFalse(path.exists())
            with db:
                db.execute("DELETE FROM session_orders")
        d = self.dialog(allow_reuse=True)
        d.session.setCurrentIndex(1)
        self.assertIn("unavailable", d.session_summary.text())
        self.assertIn("Incomplete session", d.notice.text())
        self.assertFalse(
            d.orders_csv.isEnabled() or d.fills_csv.isEnabled() or d.use_settings.isEnabled()
        )
        d.session.setCurrentIndex(0)
        self.assertEqual(d.orders.rowCount(), 3)
        self.assertEqual(len(list(order_records(self.profile, OrderFilter()))), 4)

    def test_old_groups_without_membership_proof_are_not_certified_on_upgrade(self):
        old = save_session(self.profile, 100, MANUAL, (self.trade(),))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE sessions DROP COLUMN membership")
        new = save_session(self.profile, 101, MANUAL, (self.trade(),))
        with self.assertRaisesRegex(TradingError, "Incomplete session"):
            list(order_records(self.profile, OrderFilter(session=old)))
        self.assertEqual(len(list(order_records(self.profile, OrderFilter(session=new)))), 1)
        self.assertEqual(len(list(order_records(self.profile, OrderFilter()))), 2)

    def test_holding_result_reopens_at_its_own_bid_across_filters_and_mixed_fees(self):
        for side, price, qty, fee, asset in (
            ("buy", ".50", 4, ".004", "FIRO"),
            ("sell", ".58", 2, ".001", "USDT"),
        ):
            ticket = Ticket("NonKYC", side, D(price), D(4), new_id())
            reserve(self.profile, ticket, "key")
            fill = Fill(side, EPOCH, D(price), D(qty), D(price) * qty, D(fee), asset, True)
            reconcile(self.profile, ticket, report(ticket, qty, terminal=True), fills=(fill,))
        records = dashboard_records(self.profile, "NonKYC")
        key = save_session(self.profile, 100, RANGE, records, closing_bid=D(".55"))
        save_session(self.profile, 101, RANGE, (self.trade("NonKYC"),), closing_bid=D(".54"))
        before = self.path.read_bytes()
        d = self.dialog()
        d.exchange.setCurrentText("NonKYC")
        d.session.setCurrentIndex(1)
        self.assertIn("P&L vs holding -0.02 USDT", d.session_summary.text())
        d.session.setCurrentIndex(d.session.findData(key))
        d.side.setCurrentText("Sell")
        self.assertEqual(d.orders.rowCount(), 1)
        # Cash -0.841 plus 1.996 extra FIRO at 0.55.
        self.assertIn("P&L vs holding +0.2568 USDT at last bid 0.55 USDT", d.session_summary.text())
        d.close()
        reopened = self.dialog()
        reopened.exchange.setCurrentText("NonKYC")
        reopened.session.setCurrentIndex(reopened.session.findData(key))
        self.assertEqual(reopened.session_summary.text(), d.session_summary.text())
        self.assertEqual(self.path.read_bytes(), before)

    def test_legacy_history_stays_readable_without_backfilling_a_price(self):
        old = save_session(self.profile, 100, MANUAL, (self.trade(),))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE sessions DROP COLUMN closing_bid")
        before = self.path.read_bytes()
        d = self.dialog()
        d.session.setCurrentIndex(1)
        self.assertIn("P&L vs holding unavailable", d.session_summary.text())
        self.assertIn("Volume 1.1 USDT", d.session_summary.text())
        self.assertEqual(self.path.read_bytes(), before)
        new = save_session(self.profile, 101, MANUAL, (self.trade(),), closing_bid=D(".55"))
        upgraded = self.dialog()
        upgraded.session.setCurrentIndex(upgraded.session.findData(new))
        self.assertIn("P&L vs holding 0 USDT", upgraded.session_summary.text())
        upgraded.session.setCurrentIndex(upgraded.session.findData(old))
        self.assertIn("P&L vs holding unavailable", upgraded.session_summary.text())

    def test_invalid_saved_bid_never_hides_fills_or_substitutes_a_price(self):
        key = save_session(self.profile, 100, MANUAL, (self.trade(),), closing_bid=D(".55"))
        for bad in ("", "bad", "0", "-1", "1e100", "NaN", "1e-13", "5__4.01", "1._e+2"):
            with self.subTest(bad=bad), closing(sqlite3.connect(self.path)) as db:
                with db:
                    db.execute("UPDATE sessions SET closing_bid=? WHERE id=?", (bad, key))
                d = self.dialog()
                d.session.setCurrentIndex(1)
                self.assertIn("P&L vs holding unavailable", d.session_summary.text())
                self.assertEqual(d.trades.rowCount(), 1)
                d.close()

    def test_settings_require_explicit_reuse_on_the_original_exchange(self):
        plan = replace(RANGE, venue="MEXC", target_firo=D(100), private_updates=True, one_sided=True)
        save_session(self.profile, 100, plan, (self.trade(), self.trade(side="sell")))
        save_session(self.profile, 100, RANGE, (self.trade("NonKYC"),))
        read_only = self.dialog()
        read_only.session.setCurrentIndex(1)
        self.assertTrue(read_only.use_settings.isHidden())
        read_only.use_settings.click()
        self.assertIsNone(read_only.choice)

        d = self.dialog(allow_reuse=True)
        self.assertFalse(d.use_settings.isEnabled())
        d.exchange.setCurrentText("NonKYC")
        d.session.setCurrentIndex(1)
        self.assertFalse(d.use_settings.isEnabled())
        d.exchange.setCurrentText("MEXC")
        self.assertEqual(d.session.currentIndex(), 0)
        self.assertTrue(d.session_summary.isHidden())
        d.session.setCurrentIndex(1)
        d.side.setCurrentText("Sell")
        self.assertEqual(d.orders.rowCount(), 1)
        self.assertIn("Bought 2 FIRO", d.session_summary.text())
        self.assertIn("Sold 2 FIRO", d.session_summary.text())
        self.assertIn("Fills 2", d.session_summary.text())
        self.assertIn("Matched net 0 USDT", d.session_summary.text())
        d.use_settings.click()
        self.assertTrue(d.result())
        self.assertEqual(set(d.choice), {"venue", "mode", "fields"})
        self.assertEqual(set(d.choice["fields"]), set(field_names(plan.mode)))
        self.assertEqual(d.choice["fields"]["target_firo"], "100")
        with closing(sqlite3.connect(self.path)) as db:
            raw = db.execute("SELECT settings FROM sessions WHERE venue='MEXC'").fetchone()[0]
        self.assertEqual(json.loads(raw), d.choice)

    def test_invalid_numeric_setting_does_not_hide_a_valid_default_range(self):
        plan = replace(RANGE, venue="MEXC")
        valid = save_session(self.profile, 100, plan, (self.trade(),))
        broken = save_session(self.profile, 100, plan, (self.trade(),))
        with closing(sqlite3.connect(self.path)) as db, db:
            raw = db.execute("SELECT settings FROM sessions WHERE id=?", (broken,)).fetchone()[0]
            item = json.loads(raw)
            item["fields"]["minutes"] = "later"
            db.execute("UPDATE sessions SET settings=? WHERE id=?", (json.dumps(item), broken))
        d = self.dialog(allow_reuse=True)
        self.assertEqual((d.session.count(), d.orders.rowCount()), (2, 2))
        d.session.setCurrentIndex(1)
        self.assertEqual(d.filters.session, valid)
        d.use_settings.click()
        fields = d.choice["fields"]
        self.assertEqual((fields["skew_bp"], fields["target_firo"]), ("0", ""))

    def test_incomplete_or_conflicting_membership_rolls_back_and_never_changes_orders(self):
        self.assertIsNone(save_session(self.profile, 100, MANUAL, ()))
        self.assertFalse(self.path.exists())
        first, second = self.trade(), self.trade()
        session = save_session(self.profile, 100, MANUAL, (first,))
        with self.assertRaises(TradingError):
            save_session(self.profile, 100, MANUAL, (second, first))
        with self.assertRaises(TradingError):
            save_session(self.profile, 100, RANGE, (second,))
        reserve(self.profile, Ticket("MEXC", "buy", D(".55"), D(3), new_id()), "key")
        with self.assertRaises(TradingError):
            save_session(self.profile, 100, MANUAL, dashboard_records(self.profile, "MEXC")[:1])
        self.assertEqual(list(order_records(self.profile, OrderFilter(session=session))), [first])
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)
            db.execute("UPDATE sessions SET settings='{}'")
        d = self.dialog(allow_reuse=True)
        self.assertTrue(d.session.isHidden())
        self.assertEqual(d.orders.rowCount(), 3)
