"""Read-only real trading dashboard snapshots against disposable order journals."""

import sqlite3
import time
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from decimal import localcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from firomm.execution import (
    Fill,
    Report,
    Ticket,
    TradingError,
    confirm_fee,
    dashboard_records,
    mark_unsent,
    new_id,
    order_cursor,
    reconcile,
    recovery_rows,
    reserve,
    verify_closed,
)
from firomm.model import EPOCH


class DashboardOrderTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.profile / "real-orders.sqlite"
        self.bid = Ticket("MEXC", "buy", D(".55"), D(5), new_id())
        self.first = Fill("a", EPOCH, D(".54"), D(2), D("1.08"), D(".002"), "FIRO", True)

    def test_missing_journal_and_session_boundaries_do_not_write(self):
        self.assertEqual(order_cursor(self.profile), 0)
        self.assertEqual(dashboard_records(self.profile, "MEXC"), ())
        self.assertFalse(self.path.exists())
        reserve(self.profile, self.bid, "key")
        mark_unsent(self.profile, self.bid)
        start = order_cursor(self.profile)
        for i in range(14):
            venue = "NonKYC" if i == 1 else "MEXC"
            ticket = replace(self.bid, venue=venue, client_id=new_id())
            reserve(self.profile, ticket, "key")
            if i < 13:
                mark_unsent(self.profile, ticket)
        before = self.path.read_bytes()
        records = dashboard_records(self.profile, "MEXC", since=start)
        session = [r.order for r in records]
        self.assertEqual(len(session), 13)
        self.assertTrue(all(row.rowid > start and row.venue == "MEXC" for row in session))
        self.assertEqual([r.rowid for r in session], sorted((r.rowid for r in session), reverse=True))
        self.assertEqual(session[0].rowid, order_cursor(self.profile))
        self.assertEqual(session[0].client_id, ticket.client_id)
        self.assertTrue(session[0].possibly_live)
        self.assertEqual(session[0].status, "Unknown")
        self.assertIsNone(session[0].gross)
        self.assertEqual(session[1].gross, D(0))
        self.assertEqual(dashboard_records(self.profile, "MEXC"), records[:11])
        self.assertEqual(len(dashboard_records(self.profile, "NonKYC")), 1)
        self.assertEqual(self.path.read_bytes(), before)

    def test_possibly_live_and_waiting_for_trades_are_distinct(self):
        reserve(self.profile, self.bid, "key")
        reconcile(self.profile, self.bid, Report("bid", D(0), False, "Open"))
        ask = Ticket("MEXC", "sell", D(".56"), D(4), new_id())
        reserve(self.profile, ask, "key", self.bid)
        reconcile(self.profile, ask, Report("ask", D(0), False, "Open"))
        reconcile(self.profile, self.bid, Report("bid", D(2), True, "Canceled", D("1.08")))
        sell, buy = (r.order for r in dashboard_records(self.profile, "MEXC"))
        self.assertTrue(sell.possibly_live)
        self.assertEqual((sell.order_id, sell.filled), ("ask", 0))
        self.assertFalse(buy.possibly_live or buy.terminal)
        self.assertTrue(buy.awaiting_settlement)
        self.assertEqual((buy.status, buy.filled), ("Awaiting fills", 2))
        self.assertIsNone(buy.gross)

    def test_recovery_reads_only_pending_tickets_and_the_recent_counterpart_without_fills(self):
        for i in range(12):
            bid = replace(self.bid, client_id=new_id())
            reserve(self.profile, bid, "key")
            reconcile(
                self.profile,
                bid,
                Report(f"bid{i}", D(2), True, "Canceled"),
                fills=(replace(self.first, trade_id=f"trade{i}"),),
            )
        cursor = order_cursor(self.profile)
        ask = Ticket("MEXC", "sell", D(".56"), D(4), new_id())
        reserve(self.profile, ask, "key")
        with patch("firomm.execution._fills", side_effect=AssertionError):
            pending = recovery_rows(self.profile, "MEXC")
            self.assertEqual([r.client_id for r in pending], [ask.client_id])
            self.assertEqual(recovery_rows(self.profile, "MEXC", since=cursor), pending)
            sell, buy = recovery_rows(self.profile, "MEXC", since=0)
            self.assertTrue(sell.possibly_live)
            self.assertEqual((buy.client_id, buy.filled, buy.gross), (bid.client_id, 2, None))

    def test_receipt_uses_settled_fills_and_groups_fees_without_rounding(self):
        reserve(self.profile, self.bid, "key")
        partial = Report("bid", D(2), False, "Partially filled")
        reconcile(self.profile, self.bid, partial, fills=(self.first,))
        second = Fill("b", EPOCH, D(".55"), D(2), D("1.10"), D(".00123"), "USDT", False)
        third = Fill("c", EPOCH, D(".55"), D(1), D(".55"), D(".00001"), "USDT", False)
        final = Report("bid", D(5), True, "Filled")
        reconcile(self.profile, self.bid, final)
        row = dashboard_records(self.profile, "MEXC")[0].order
        self.assertEqual(row.filled, 5)
        self.assertEqual(row.fees, ())
        self.assertIsNone(row.gross)
        reconcile(self.profile, self.bid, final, fills=(self.first, second, third))
        with localcontext(prec=2):
            row = dashboard_records(self.profile, "MEXC", since=0)[0].order
        self.assertTrue(row.terminal)
        self.assertFalse(row.possibly_live or row.awaiting_settlement)
        self.assertEqual(row.gross, D("2.73"))
        self.assertEqual(row.fees, (("FIRO", D(".002")), ("USDT", D(".00124"))))

    def test_biconomy_requires_fee_confirmation_before_receipt(self):
        bid = replace(self.bid, venue="Biconomy")
        reserve(self.profile, bid, "key")
        reconcile(
            self.profile,
            bid,
            Report("bid", D(2), True, "Canceled"),
            fills=(replace(self.first, fee_asset="UNKNOWN"),),
        )
        row = dashboard_records(self.profile, bid.venue)[0].order
        self.assertTrue(row.awaiting_settlement)
        self.assertFalse(row.possibly_live or row.terminal)
        self.assertEqual(row.status, "Awaiting fee")
        self.assertEqual((row.gross, row.fees), (None, ()))
        confirm_fee(self.profile, "key", bid, "FIRO")
        row = dashboard_records(self.profile, bid.venue)[0].order
        self.assertEqual(row.gross, D("1.08"))
        self.assertEqual(row.fees, (("FIRO", D(".002")),))

    def test_legacy_unknowns_stay_unknown(self):
        reserve(self.profile, self.bid, "key")
        verify_closed(
            self.profile,
            "key",
            self.bid,
            "CLOSED " + self.bid.client_id,
            server_ms=EPOCH,
            sampled_at=time.monotonic(),
        )
        old = replace(self.bid, venue="NonKYC", client_id=new_id())
        reserve(self.profile, old, "key")
        with closing(sqlite3.connect(self.path)) as db, db:
            for name in ("quote", "quote_filled", "fee", "fee_filled", "closed_day"):
                db.execute(f"ALTER TABLE orders DROP COLUMN {name}")
            db.execute("UPDATE orders SET terminal=1, status='Filled', filled='5' WHERE venue='NonKYC'")
        before = self.path.read_bytes()
        manual = dashboard_records(self.profile, "MEXC")[0].order
        self.assertTrue(manual.terminal)
        self.assertIsNone(manual.filled)
        self.assertIsNone(manual.gross)
        legacy = dashboard_records(self.profile, "NonKYC")[0].order
        self.assertEqual(legacy.filled, D(5))
        self.assertIsNone(legacy.gross)
        self.assertEqual(self.path.read_bytes(), before)

    def test_bad_state_cannot_look_closed(self):
        reserve(self.profile, self.bid, "key")
        with closing(sqlite3.connect(self.path)) as db:
            for flag, filled in ((None, "0"), (2, "0"), (1, "NaN"), (1, "6")):
                with db:
                    db.execute("UPDATE orders SET terminal=?, filled=?", (flag, filled))
                with self.assertRaises(TradingError):
                    dashboard_records(self.profile, "MEXC")
