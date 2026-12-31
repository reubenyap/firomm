"""Exercise the real history view and exports with isolated local journals."""

import csv
import hashlib
import os
import sqlite3
import stat
import time
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from firomm import trade_history
from firomm.execution import (
    Fill,
    OrderFilter,
    Report,
    Ticket,
    TradeBatch,
    TradingError,
    confirm_fee,
    dashboard_records,
    history,
    last_report,
    mark_unsent,
    new_id,
    order_records,
    pending,
    reconcile,
    record_identity,
    recovery_rows,
    reserve,
    verify_closed,
)
from firomm.model import EPOCH
from firomm.trade_dashboard import TradeDashboard
from firomm.trade_history import TradeHistory, export_rows
from tests import delete_widgets


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.profile / "real-orders.sqlite"
        self.key = "offline-test-key"
        self.bid = Ticket("MEXC", "buy", D("1.05"), D(5), new_id())
        self.ask = Ticket("NonKYC", "sell", D("1.03"), D(3), new_id())
        self.fill = Fill("trade1", EPOCH + 123, D(1), D(2), D(2), D(".002"), "USDT", True)
        self.socket = self.enterContext(patch("socket.socket", side_effect=AssertionError))
        self.dns = self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError))
        self.addCleanup(self.dns.assert_not_called)
        self.addCleanup(self.socket.assert_not_called)

    def filled(self):
        reserve(self.profile, self.bid, self.key)
        other = Fill("trade2", EPOCH + 456, D("1.01"), D(1), D("1.01"), D(".001"), "FIRO", False)
        report = Report("order1", D(3), True, "CANCELED", D("3.01"))
        reconcile(self.profile, self.bid, report, fills=(other, self.fill))

    def dialog(self, venue="MEXC"):
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(delete_widgets)
        self.errors = self.enterContext(patch("sys.excepthook"))
        self.addCleanup(self.errors.assert_not_called)
        d = TradeHistory(None, self.profile, venue)
        self.addCleanup(d.close)
        d.show()
        self.app.processEvents()
        return d

    def export(self, name, *, fills=False, filters=None):
        dest = self.profile / name
        list(export_rows(self.profile, dest, filters or OrderFilter(), fills=fills))
        text = dest.read_text(encoding="utf8")
        self.assertNotIn(self.key, text)
        self.assertNotIn("key_hash", text)
        self.assertNotIn(hashlib.sha256(self.key.encode()).hexdigest(), text)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
        with dest.open(encoding="utf8", newline="") as file:
            return list(csv.DictReader(file))

    def export_fills_from_dialog(self, dialog, name):
        path = self.profile / name
        with patch.object(trade_history, "QFileDialog") as picker:
            picker.return_value.selectedFiles.return_value = [str(path)]
            dialog.fills_csv.click()
            while dialog.timer.isActive():
                dialog._write_batch()
        with path.open(encoding="utf8", newline="") as stream:
            return list(csv.DictReader(stream))

    def test_empty_history_does_not_create_journal(self):
        d = self.dialog()
        self.assertFalse(d.orders.rowCount() or d.trades.rowCount())
        self.assertFalse(d.orders_csv.isEnabled() or d.copy_ticket.isEnabled())
        self.assertFalse(self.path.exists())

    def test_acknowledged_id_alone_is_not_a_verified_zero_fill(self):
        reserve(self.profile, self.ask, self.key)
        record_identity(self.profile, self.ask, "ask1")
        self.assertIn("fill unknown", history(self.profile))
        self.assertNotIn("filled 0 FIRO", history(self.profile))
        dialog = self.dialog(self.ask.venue)
        self.assertEqual(dialog.orders.item(0, 5).text(), "Unknown")
        self.assertIn("Possibly live", dialog.details.text())
        self.assertFalse(self.export("pending.csv")[0]["reported_firo"])
        dash = TradeDashboard()
        dash.recovery(recovery_rows(self.profile, self.ask.venue), session=False)
        self.assertIn("Fill unknown", dash.sides["sell"].note.text())
        reconcile(self.profile, self.ask, Report("ask1", D(0), False, "Active"))
        self.assertIn("filled 0 FIRO", history(self.profile))
        self.assertEqual(self.export("active.csv")[0]["reported_firo"], "0")
        self.assertEqual(recovery_rows(self.profile, self.ask.venue)[0].filled, 0)

    def test_disputed_quote_does_not_imply_zero_or_erase_a_reported_partial(self):
        reserve(self.profile, self.ask, self.key)
        record_identity(self.profile, self.ask, "ask1", disputed_quote=D("2.06"))
        self.assertIsNone(recovery_rows(self.profile, self.ask.venue)[0].filled)
        self.assertIn("fill unknown", history(self.profile))
        self.assertFalse(self.export("disputed.csv")[0]["reported_firo"])
        reconcile(self.profile, self.ask, Report("ask1", D(1), False, "Partly Filled"))
        self.assertEqual(recovery_rows(self.profile, self.ask.venue)[0].filled, 1)
        self.assertIn("filled 1 FIRO", history(self.profile))
        self.assertEqual(self.export("partial.csv")[0]["reported_firo"], "1")

    def test_order_filters_page_and_snapshot_do_not_modify_the_journal(self):
        with patch("firomm.execution.time.time", return_value=100):
            self.filled()
        with patch("firomm.execution.time.time", return_value=200):
            reserve(self.profile, self.ask, self.key)
        original = self.path.read_bytes()
        data = list(order_records(self.profile, OrderFilter()))
        recent, previous = data
        self.assertEqual(recent.created, 200)
        self.assertTrue(recent.order.possibly_live)
        self.assertEqual(previous.order.gross, D("3.01"))
        self.assertEqual(previous.order.fees, (("FIRO", D(".001")), ("USDT", D(".002"))))
        self.assertEqual(previous.fills[0], self.fill)
        for query in (
            OrderFilter("NonKYC"),
            OrderFilter(side="sell"),
            OrderFilter(terminal=False),
            OrderFilter(since=200, until=201),
        ):
            self.assertEqual(list(order_records(self.profile, query)), [recent])
        query = OrderFilter("MEXC", "buy", True, 100, 200)
        self.assertEqual(list(order_records(self.profile, query)), [previous])
        self.assertEqual(
            list(order_records(self.profile, OrderFilter(), limit=1, offset=1)), [previous]
        )
        self.assertFalse(list(order_records(self.profile, OrderFilter(venue="' OR 1=1 --"))))
        self.assertEqual(self.path.read_bytes(), original)

    def test_dialog_selection_dates_details_and_copy(self):
        with patch("firomm.execution.time.time", return_value=100):
            self.filled()
        reserve(self.profile, self.ask, self.key)
        d = self.dialog()
        self.assertEqual(d.orders.rowCount(), 1)
        self.assertEqual(d.trades.rowCount(), 2)
        self.assertEqual(d.trades.item(0, 6).text(), "USDT")
        self.assertIn("Average price", d.details.text())
        self.assertIn(self.bid.client_id, d.identity.text())
        with patch.object(QApplication, "clipboard") as clipboard:
            d.copy_ticket.click()
            clipboard.return_value.setText.assert_called_once_with(self.bid.client_id)
            d.copy_order.click()
            clipboard.return_value.setText.assert_called_with("order1")
        d.exchange.setCurrentText("All exchanges")
        self.assertEqual(d.orders.rowCount(), 2)
        self.assertIn("Possibly live", d.details.text())
        self.assertFalse(d.copy_order.isEnabled())
        self.assertEqual(d.orders.item(0, 5).text(), "Unknown")
        self.assertEqual(d.trades.rowCount(), 0)
        d.orders.selectRow(1)
        self.assertEqual(d.trades.rowCount(), 2)
        d.period.setCurrentText("Today UTC")
        self.assertEqual(d.orders.rowCount(), 1)
        self.assertEqual(d.orders.item(0, 1).text(), "NonKYC")
        d.state.setCurrentText("Closed")
        self.assertFalse(d.orders.rowCount())
        d.period.setCurrentText("All dates")
        self.assertEqual(d.orders.rowCount(), 1)
        d.side.setCurrentText("Sell")
        self.assertFalse(d.orders.rowCount() or d.copy_ticket.isEnabled())

    def test_long_exchange_id_fits_and_copy_keeps_all_digits(self):
        order_id = "8" * 128
        reserve(self.profile, self.bid, self.key)
        reconcile(self.profile, self.bid, Report(order_id, D(0), False, "NEW"))
        d = self.dialog()
        self.assertLess(d.minimumSizeHint().width(), 800)
        self.assertEqual(d.identity.toolTip(), order_id)
        with patch.object(QApplication, "clipboard") as clipboard:
            d.copy_order.click()
            clipboard.return_value.setText.assert_called_once_with(order_id)

    def test_orders_and_fills_csv_include_only_filtered_rows_and_never_estimate_missing_amounts(self):
        self.filled()
        reserve(self.profile, self.ask, self.key)
        verify_closed(
            self.profile,
            self.key,
            self.ask,
            "CLOSED " + self.ask.client_id,
            server_ms=EPOCH,
            sampled_at=time.monotonic(),
        )
        original = self.path.read_bytes()
        manual, bid = self.export("all.csv")
        self.assertEqual(manual["status"], "Operator verified closed")
        self.assertFalse(
            manual["reported_firo"] or manual["settled_gross_usdt"] or manual["settled_fees"]
        )
        self.assertEqual(bid["settled_gross_usdt"], "3.01")
        self.assertEqual(bid["settled_fees"], "0.001 FIRO, 0.002 USDT")
        self.assertEqual(self.export("orders.csv", filters=OrderFilter(side="buy")), [bid])
        one, two = self.export("fills.csv", fills=True)
        self.assertTrue(one["fill_utc"].endswith(".123"))
        self.assertEqual(one["role"], "Maker")
        self.assertEqual(two["role"], "Taker")
        self.assertEqual(two["trade_id"], "trade2")
        self.assertEqual(self.path.read_bytes(), original)

    def assert_disputed_history(self, ticket):
        (row,) = recovery_rows(self.profile, ticket.venue)
        self.assertEqual(pending(self.profile), ticket)
        self.assertFalse(row.terminal)
        self.assertIsNone(row.filled)
        self.assertIsNone(row.gross)
        self.assertEqual(dashboard_records(self.profile, ticket.venue)[0].order, row)
        self.assertIn("fill unknown", history(self.profile))
        (csv_row,) = self.export("disputed.csv")
        self.assertFalse(
            csv_row["reported_firo"] or csv_row["settled_gross_usdt"] or csv_row["settled_fees"]
        )
        dialog = self.dialog(ticket.venue)
        self.assertIn("Conflicting", dialog.details.text())
        dashboard = TradeDashboard()
        dashboard.recovery([row], session=False)
        note = dashboard.sides[ticket.side].note.text()
        self.assertIn("Fill unknown", note)
        self.assertNotIn("reported filled", note)
        return row, note

    def test_mexc_uncertain_fill_does_not_shrink_displayed_maximum_remainder(self):
        ticket = replace(self.bid, qty=D(10))
        reserve(self.profile, ticket, self.key)
        prior = Report("order1", D(2), True, "PARTIALLY_CANCELED", D("1.08"))
        reconcile(self.profile, ticket, prior)
        first = replace(self.fill, price=D("0.54"), quote=D("1.08"))
        larger = replace(first, qty=D(4), quote=D("2.16"))
        batch = TradeBatch(self.profile, ticket)
        batch.collect([first, larger], lambda f: f, limit=1000, server_ms=EPOCH + 123)
        with self.assertRaises(TradingError):
            batch.verified(prior)
        current = Report("order1", D(4), False, "PARTIALLY_FILLED", D("2.16"))
        reconcile(self.profile, ticket, current)
        batch = TradeBatch(self.profile, ticket)
        batch.collect(
            [first, replace(first, trade_id="trade2")], lambda f: f, limit=1000, server_ms=EPOCH + 123
        )
        self.assertIsNone(batch.verified(current))
        self.assertEqual(last_report(self.profile, ticket).filled, D(6))
        row, note = self.assert_disputed_history(ticket)
        self.assertTrue(row.possibly_live)
        self.assertIn("Up to 10 FIRO remaining", note)

    def test_biconomy_conflicting_pagination_is_not_an_exchange_summary(self):
        ticket = replace(self.bid, venue="Biconomy")
        reserve(self.profile, ticket, self.key)
        report = Report("order1", D(1), True, "Canceled", D("0.54"), D("0.00054"))
        reconcile(self.profile, ticket, report)
        small = Fill("1000", EPOCH, D("0.54"), D("0.009"), D("0.00486"), D(0), "NONE", True)
        first = [replace(small, trade_id=str(1000 + i)) for i in range(100)]
        last = Fill("2000", EPOCH, D("0.54"), D("0.1"), D("0.054"), D("0.00054"), "UNKNOWN", True)
        for trade in (last, replace(last, trade_id=small.trade_id)):
            batch = TradeBatch(self.profile, ticket)
            for page in (first, [trade]):
                batch.collect(page, lambda f: f, limit=100, server_ms=EPOCH)
            if trade == last:
                self.assertEqual(len(batch.verified(report)), 101)
            else:
                with self.assertRaises(TradingError):
                    batch.verified(report)
        self.assertEqual(last_report(self.profile, ticket).filled, D("1.091"))
        row, note = self.assert_disputed_history(ticket)
        self.assertTrue(row.awaiting_settlement)
        self.assertNotIn("remaining", note)

    def test_pending_fee_and_unresolved_order_stay_unresolved_on_export(self):
        ticket = replace(self.bid, venue="Biconomy")
        reserve(self.profile, ticket, self.key)
        report = Report("abc", D(2), True, "Canceled", D(2), D(".002"))
        reconcile(self.profile, ticket, report, fills=(replace(self.fill, fee_asset="UNKNOWN"),))
        (row,) = self.export("awaiting.csv")
        self.assertEqual((row["status"], row["resolved"]), ("Awaiting fee", "no"))
        self.assertFalse(row["settled_gross_usdt"] or row["settled_fees"])
        (fill,) = self.export("partial.csv", fills=True)
        self.assertEqual((fill["fee_asset"], fill["resolved"]), ("UNKNOWN", "no"))
        self.assertEqual(pending(self.profile), ticket)
        confirm_fee(self.profile, self.key, ticket, "FIRO")
        (final,) = self.export("settled.csv")
        self.assertEqual((final["resolved"], final["settled_fees"]), ("yes", "0.002 FIRO"))

    def test_csv_escapes_formula_like_cells_and_rejects_overwrites(self):
        reserve(self.profile, self.bid, self.key)
        report = Report("-order", D(2), True, "Canceled")
        reconcile(self.profile, self.bid, report, fills=(replace(self.fill, trade_id="-5"),))
        (row,) = self.export("orders.csv", fills=True)
        self.assertEqual(row["trade_id"], "'-5")
        self.assertEqual(row["order_id"], "'-order")
        original = (self.profile / "orders.csv").read_bytes()
        with self.assertRaises(FileExistsError):
            self.export("orders.csv")
        self.assertEqual((self.profile / "orders.csv").read_bytes(), original)
        with self.assertRaises(ValueError):
            self.export("real-orders.sqlite")
        for cell in ("=7", " +7", "@data", "\t-5", "\n=7"):
            self.assertTrue(trade_history._safe_cell(cell).startswith("'"))

    def test_pagination_and_export_all_filtered_pages_with_cancel_and_retry(self):
        self.enterContext(patch.object(trade_history, "_PAGE", 2))
        for _ in range(3):
            ticket = replace(self.bid, client_id=new_id())
            reserve(self.profile, ticket, self.key)
            mark_unsent(self.profile, ticket)
        d = self.dialog()
        self.assertTrue(d.older.isEnabled() and not d.newer.isEnabled())
        self.assertEqual(d.orders.rowCount(), 2)
        d.orders.selectRow(1)
        d.older.click()
        self.assertEqual(d.orders.rowCount(), 1)
        self.assertTrue(d.newer.isEnabled() and not d.older.isEnabled())
        dest = self.profile / "result.csv"
        with patch.object(trade_history, "QFileDialog") as dialog:
            dialog.return_value.selectedFiles.return_value = [str(dest)]
            d.orders_csv.click()
            d._write_batch()
            self.assertTrue(d.cancel_export.isVisible())
            d.cancel_export.click()
            self.assertFalse(dest.exists() or d.timer.isActive())
            d.orders_csv.click()
            d._write_batch()
            d._write_batch()
            self.assertFalse(d.timer.isActive())
            self.assertIn("Exported 3 rows", d.notice.text())
            self.assertEqual(len(dest.read_text().splitlines()), 4)

    @unittest.skipUnless(os.name == "posix", "Renaming an open file needs POSIX semantics.")
    def test_export_cancellation_never_removes_a_replacement_file(self):
        self.filled()
        self.enterContext(patch.object(trade_history, "_PAGE", 1))
        path = self.profile / "export.csv"
        with closing(export_rows(self.profile, path, OrderFilter())) as rows:
            self.assertEqual(next(rows), 1)
            path.rename(self.profile / "moved.csv")
            path.write_bytes(b"another file")
        self.assertEqual(path.read_bytes(), b"another file")

    def test_damaged_records_clear_details_and_leave_no_partial_export(self):
        self.filled()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE orders SET created=NULL")
        with self.assertRaises(TradingError):
            self.export("incomplete.csv")
        self.assertFalse((self.profile / "incomplete.csv").exists())
        d = self.dialog()
        self.assertFalse(d.orders.rowCount() or d.fills_csv.isEnabled())
        self.assertIn("Cannot read", d.notice.text())

    def test_invalid_fills_cannot_be_displayed_or_exported_as_settled(self):
        self.filled()
        # Keep an unrelated live ticket visible for recovery even if its
        # predecessor is damaged. The export reaches this valid order first.
        active = replace(self.bid, client_id=new_id())
        reserve(self.profile, active, self.key)
        self.enterContext(patch.object(trade_history, "_PAGE", 1))
        d = self.dialog()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE mexc_fills SET quote='40' WHERE trade_id='trade1'")
        self.assertIn("Inconsistent fill history", history(self.profile))
        self.assertNotIn("41.01", history(self.profile))
        current, damaged = (r.order for r in dashboard_records(self.profile, self.bid.venue))
        self.assertTrue(current.possibly_live)
        self.assertEqual(pending(self.profile), active)
        self.assertIsNone(damaged.gross)
        self.assertIsNone(damaged.filled)
        for fills in (False, True):
            with self.subTest(fills=fills), self.assertRaises(TradingError):
                self.export("corrupt.csv", fills=fills)
            self.assertFalse((self.profile / "corrupt.csv").exists())
        with patch.object(trade_history, "QFileDialog") as picker:
            output = self.profile / "test.csv"
            picker.return_value.selectedFiles.return_value = [str(output)]
            d.fills_csv.click()
            d._write_batch()
            d._write_batch()
            self.assertFalse(output.exists() or d.timer.isActive())
            self.assertIn("Could not verify", d.notice.text())
        d._filter()
        self.assertIn("Cannot read", d.notice.text())
        self.assertFalse(d.orders.rowCount() or d.trades.rowCount() or d.orders_csv.isEnabled())

    def test_recorded_fills_and_totals_are_rechecked_on_read(self):
        self.filled()
        original = self.path.read_bytes()
        for update in (
            "UPDATE orders SET price='1.00'",
            "UPDATE mexc_fills SET price='0.99', quote='1.98' WHERE trade_id='trade1'",
            "UPDATE mexc_fills SET fee='-0.001'",
            "UPDATE mexc_fills SET fee='NaN'",
            "UPDATE mexc_fills SET maker=2",
            "UPDATE mexc_fills SET trade_id='invalid!' WHERE trade_id='trade1'",
            "UPDATE mexc_fills SET time_ms=0",
            "UPDATE orders SET maker=1",
            "UPDATE orders SET filled='2', quote='2', quote_filled='2'",
            "UPDATE orders SET quote='3.02'",
            "UPDATE orders SET quote_filled='5'",
        ):
            with self.subTest(update=update):
                self.path.write_bytes(original)
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute(update)
                with self.assertRaises(TradingError):
                    list(order_records(self.profile, OrderFilter()))

    def test_orphaned_fills_block_history_and_exports_only_for_selected_venues(self):
        self.filled()
        reserve(self.profile, self.ask, self.key)
        for change in (
            "UPDATE orders SET venue='Biconomy' WHERE venue='MEXC'",
            "DELETE FROM orders WHERE venue='Biconomy'",
        ):
            with self.subTest(change=change):
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute(change)
                selected = list(order_records(self.profile, OrderFilter("NonKYC")))
                self.assertEqual([row.order.client_id for row in selected], [self.ask.client_id])
                for filters in (OrderFilter(), OrderFilter("MEXC", side="sell", since=100)):
                    with self.assertRaisesRegex(TradingError, "Cannot match execution"):
                        list(order_records(self.profile, filters))
                    for fills in (True, False):
                        with self.assertRaises(TradingError):
                            self.export("orphan.csv", fills=fills, filters=filters)
                        self.assertFalse((self.profile / "orphan.csv").exists())

    def test_incomplete_settlement_never_appears_as_a_resolved_subtotal(self):
        self.filled()
        for change in (
            "DELETE FROM mexc_fills WHERE trade_id='trade2'",
            "DELETE FROM mexc_fills",
            "DROP TABLE mexc_fills",
            "UPDATE orders SET quote=NULL",
        ):
            with self.subTest(change=change):
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute(change)
                log = history(self.profile)
                self.assertIn("Inconsistent fill history", log)
                self.assertNotIn("USDT gross", log)
                damaged = dashboard_records(self.profile, self.bid.venue)[0].order
                self.assertIsNone(damaged.gross)
                self.assertIsNone(damaged.filled)
                for fills in (True, False):
                    with self.assertRaisesRegex(TradingError, "Incomplete settled order"):
                        self.export("incomplete.csv", fills=fills)
                    self.assertFalse((self.profile / "incomplete.csv").exists())

    def test_conflicting_biconomy_fee_cannot_be_verified_or_exported(self):
        ticket = replace(self.bid, venue="Biconomy")
        reserve(self.profile, ticket, self.key)
        report = Report("order1", D(2), True, "Canceled", D(2), D(".002"))
        reconcile(self.profile, ticket, report, fills=(replace(self.fill, fee_asset="UNKNOWN"),))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE biconomy_fills SET fee='0.005'")
        with self.assertRaises(TradingError):
            confirm_fee(self.profile, self.key, ticket, "FIRO")
        self.assertEqual(pending(self.profile), ticket)
        with self.assertRaises(TradingError):
            self.export("conflict.csv", fills=True)
        self.assertFalse((self.profile / "conflict.csv").exists())

    def test_fills_export_counts_filtered_incomplete_orders_across_pages(self):
        self.filled()
        unsent = replace(self.bid, client_id=new_id())
        reserve(self.profile, unsent, self.key)
        mark_unsent(self.profile, unsent)
        reserve(self.profile, self.ask, self.key)
        reconcile(self.profile, self.ask, Report("pending", D(2), True, "Canceled", D("2.08")))
        self.enterContext(patch.object(trade_history, "_PAGE", 1))
        d = self.dialog()
        self.assertEqual(len(self.export_fills_from_dialog(d, "closed.csv")), 2)
        self.assertNotIn("incomplete", d.notice.text())
        d.exchange.setCurrentText("All exchanges")
        self.assertEqual(len(self.export_fills_from_dialog(d, "all.csv")), 2)
        self.assertIn("Exported 2 rows", d.notice.text())
        self.assertIn("incomplete for 1 matching order.", d.notice.text())
        self.assertIn("orders CSV", d.notice.text())
        d.state.setCurrentText("Unresolved")
        self.assertEqual(self.export_fills_from_dialog(d, "missing.csv"), [])
        self.assertIn("incomplete for 1 matching order.", d.notice.text())

    def test_legacy_and_manually_closed_orders_are_unavailable_not_zero(self):
        reserve(self.profile, self.bid, self.key)
        verify_closed(
            self.profile,
            self.key,
            self.bid,
            "CLOSED " + self.bid.client_id,
            server_ms=EPOCH,
            sampled_at=time.monotonic(),
        )
        reserve(self.profile, self.ask, self.key)
        with closing(sqlite3.connect(self.path)) as db, db:
            for name in ("quote", "quote_filled", "fee", "fee_filled", "closed_day"):
                db.execute(f"ALTER TABLE orders DROP COLUMN {name}")
            db.execute(
                "UPDATE orders SET filled='2', status='Canceled', terminal=1 WHERE venue='NonKYC'"
            )
        before = self.path.read_bytes()
        legacy, manual = self.export("older.csv")
        self.assertEqual(legacy["reported_firo"], "2")
        self.assertFalse(manual["reported_firo"] or legacy["settled_gross_usdt"])
        d = self.dialog()
        d.exchange.setCurrentText("All exchanges")
        self.assertFalse(self.export_fills_from_dialog(d, "older-fills.csv"))
        self.assertIn("incomplete for 2 matching orders.", d.notice.text())
        self.assertEqual(self.path.read_bytes(), before)

        # Upgrading with a new settlement must not reinterpret this older,
        # quantity-only closure as a modern order whose trades disappeared.
        new = replace(self.ask, client_id=new_id())
        reserve(self.profile, new, self.key)
        trade = replace(self.fill, price=D("1.03"), quote=D("2.06"))
        reconcile(self.profile, new, Report("new", D(2), True, "Canceled"), fills=(trade,))
        current, legacy = self.export("upgraded.csv", filters=OrderFilter(venue="NonKYC"))
        self.assertEqual(current["settled_gross_usdt"], "2.06")
        self.assertFalse(legacy["settled_gross_usdt"])

    def test_partial_history_is_preserved_without_claiming_final_totals(self):
        reserve(self.profile, self.bid, self.key)
        reconcile(self.profile, self.bid, Report("trade", D(2), False, "Open"), fills=(self.fill,))
        reconcile(self.profile, self.bid, Report("trade", D(3), True, "Canceled", D("3.01")))
        log = history(self.profile)
        self.assertIn("Awaiting fills", log)
        self.assertIn("2 of 3 FIRO", log)
        self.assertNotIn("USDT gross", log)
        self.assertNotIn("Inconsistent", log)
        d = self.dialog()
        (partial,) = self.export_fills_from_dialog(d, "partial-fills.csv")
        self.assertEqual(partial["quantity_firo"], "2")
        self.assertEqual(partial["resolved"], "no")
        self.assertIn("incomplete for 1 matching order.", d.notice.text())
        (order,) = self.export("partial-orders.csv")
        self.assertEqual(order["reported_firo"], "3")
        self.assertFalse(order["settled_gross_usdt"] or order["settled_fees"])

    def test_disputed_order_keeps_its_verified_partial_in_the_fills_export(self):
        reserve(self.profile, self.bid, self.key)
        current = Report("order1", D(2), False, "PARTIALLY_FILLED", D(2))
        reconcile(self.profile, self.bid, current, fills=(self.fill,))
        revised = replace(self.fill, qty=D(3), quote=D(3))
        batch = TradeBatch(self.profile, self.bid)
        batch.collect([revised], lambda f: f, limit=1000, server_ms=EPOCH + 123)
        self.assertIsNone(batch.verified(current))
        row, _ = self.assert_disputed_history(self.bid)
        self.assertTrue(row.possibly_live)
        self.assertNotIn("2 of 3 FIRO", history(self.profile))
        (partial,) = self.export("verified-fills.csv", fills=True)
        self.assertEqual(partial["trade_id"], self.fill.trade_id)
        self.assertEqual(partial["quantity_firo"], "2")
        self.assertEqual(partial["resolved"], "no")
