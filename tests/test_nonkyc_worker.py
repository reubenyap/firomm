"""Exercise the actual desk with in-memory feeds and an isolated profile."""

import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from firomm.dashboard import snapshot
from firomm.engine import Engine
from firomm.model import EPOCH, Command, LiveTrade, preset
from firomm.store import Store
from firomm.venues import RULES, demo, live_rules, use_live_rules
from firomm.worker import Worker


class NonKycWorker(unittest.TestCase):
    def setUp(self):
        self.addCleanup(use_live_rules, {})
        self.mexc = self.enterContext(patch("firomm.mexc_feed.MarketFeed"))
        self.nonkyc = self.enterContext(patch("firomm.nonkyc_feed.MarketFeed"))
        self.ms = 0
        profile = Path(self.enterContext(TemporaryDirectory()))
        self.w = Worker(profile, clock=lambda: self.ms / 1000, wall=lambda: (EPOCH + self.ms) / 1000)
        self.w.store = self.enterContext(closing(Store(profile)))
        self.w.engine = Engine(preset("Observe"))
        self.books = {b.venue: replace(b, at=0) for b in islice(demo(), 3)}
        self.rules = replace(RULES["NonKYC"], min_qty=D(0))
        self.config = replace(preset("Protected range"), venue="NonKYC", live=True, single=True)

    def send(self, market, *events):
        for event in events:
            market.publish(event)
        market.update(self.w.engine, self.w.clock)

    def connect(self):
        self.w.handle(Command("connect", path="NonKYC"))
        self.send(self.w.market, self.rules, replace(self.books["NonKYC"], at=self.ms))

    def view(self):
        return snapshot(self.w.engine, **self.w.market_view())

    def sheet(self, name):
        return next(t.rows for t in self.view().tables if t.name == name)

    def start(self):
        self.w.handle(Command("preview", self.config))
        self.assertIn("Live NonKYC", self.w.text)
        self.assertIsNotNone(self.w.preview_digest)
        self.w.handle(Command("start", self.config))
        self.assertEqual(live_rules("NonKYC"), self.rules)
        self.assertIsNone(live_rules("MEXC"))
        return self.w.engine

    def test_single_venue_paper_fill_recovery_and_feed_identity(self):
        self.connect()
        self.assertEqual(self.view().live_venue, "NonKYC")
        self.assertEqual(self.sheet("Venues")[0][0], "NonKYC")
        self.w.handle(Command("preview", replace(self.config, venue="MEXC")))
        self.assertIsNone(self.w.preview_digest)
        e = self.start()
        self.assertEqual(set(e.ledgers), {"NonKYC"})
        self.ms = 500
        self.send(self.w.market, LiveTrade("NonKYC", "sell", D(".54"), D(4), 500, 400))
        self.assertEqual(len(e.broker.executions), 1)
        self.assertEqual(e.broker.executions[0]["venue"], "NonKYC")
        self.ms = 600
        self.send(self.w.market, replace(self.books["MEXC"], at=self.ms))
        self.assertEqual(e.status, "Paused")
        self.assertFalse(self.view().live_ready or e.broker.active)
        self.w.handle(Command("disconnect"))
        state = self.w.store.read()
        self.assertFalse(state["books"] or state["last_trade"])
        use_live_rules({})
        e = self.w.engine = Engine.recover(self.w.store, state)
        self.assertEqual(e.status, "Paused")
        self.assertEqual(set(e.books), {"NonKYC"})
        self.assertEqual(len(e.broker.executions), 1)
        for venue in ("MEXC", "Compare", "Biconomy"):
            with self.assertRaises(ValueError):
                self.w.handle(Command("connect", path=venue))
        self.mexc.assert_not_called()
        self.connect()
        for _ in range(6):
            self.ms += 1000
            self.send(self.w.market, replace(self.books["NonKYC"], at=self.ms))
        self.w.handle(Command("resume"))
        self.assertEqual(e.status, "Running")
        self.w.handle(Command("emergency"))
        self.assertFalse(self.w.market or e.broker.active)
        self.assertEqual(e.status, "Stopped")

    def test_restarting_never_restores_consumed_nonkyc_depth_on_the_same_sequence(self):
        book = self.books["NonKYC"]
        self.connect()
        e = self.start()
        self.w.handle(Command("pause"))
        for self.ms in (1000, 2000, 2350):
            self.send(self.w.market, replace(book, at=self.ms))
        request = replace(
            self.config, exit_confirmed=True, exit_qty=D(10), exit_price=D(".54"), exit_loss=D(1)
        )
        self.w.handle(Command("exit", request))
        self.ms += 200
        self.send(self.w.market)
        self.assertEqual(e.ledgers["NonKYC"].exit_used, D(10))
        self.w.handle(Command("disconnect"))
        self.w.engine = Engine.recover(self.w.store, self.w.store.read())
        self.w.handle(Command("connect", path="NonKYC"))
        self.send(self.w.market, self.rules, replace(book, seq=1, at=self.ms))
        self.assertFalse(self.view().live_ready)
        self.ms += 100
        self.send(self.w.market, replace(book, at=self.ms))
        self.assertTrue(self.view().live_ready)
        e = self.w.engine
        self.assertEqual(e.broker.remaining(e.books["NonKYC"]).bids[0][1], book.bids[0][1] - 10)

    def test_stale_or_overflowed_feed_cannot_enable_an_account_read(self):
        self.connect()
        self.w.market.overflow.set()
        self.assertFalse(self.view().live_ready or self.view().live_book)
        self.w.market.overflow.clear()
        self.ms = 2001
        self.assertFalse(self.view().live_ready or self.view().live_book)

    def test_stopped_session_never_appears_under_another_venue(self):
        self.connect()
        self.start()
        self.w.handle(Command("emergency"))
        self.w.handle(Command("connect", path="MEXC"))
        self.send(self.w.market, RULES["MEXC"], self.books["MEXC"])
        self.assertTrue(self.view().live_ready)
        self.assertEqual(self.sheet("Venues")[0][0], "MEXC")
        self.assertFalse(self.sheet("Balances") or self.sheet("Orders"))
        self.w.handle(Command("preview", replace(self.config, venue="MEXC")))
        self.assertIsNotNone(self.w.preview_digest)
        self.assertEqual(live_rules("NonKYC"), self.rules)
        self.assertIsNone(live_rules("MEXC"))

    def compare(self, rules=None):
        self.w.handle(Command("connect", path="Compare"))
        self.send(self.w.market, RULES["MEXC"], self.books["MEXC"])
        self.assertFalse(self.sheet("Scanner"))
        self.upper = replace(
            self.books["NonKYC"], bids=((D(".59"), D(100)),), asks=((D(".60"), D(100)),)
        )
        self.send(self.w.comparison, rules or self.rules, self.upper)

    def test_compare_uses_current_depth_and_assumed_costs_without_execution(self):
        with patch("firomm.strategy.restoration", side_effect=AssertionError("fixture cost")):
            self.compare()
            self.assertTrue(self.view().live_ready)
            rows = self.sheet("Scanner")
        self.assertEqual(len(rows), 6)
        best = next(r for r in rows if r[:3] == ("MEXC", "NonKYC", "50"))
        self.assertEqual(best[3], "Above")
        self.assertIn("Observe only", best[-1])
        self.assertEqual(D(best[10]), D(".05"))
        self.assertEqual(D(best[11]), D(".02"))
        self.assertGreater(D(best[4]), 0)
        for cfg in (self.config, replace(self.config, venue="MEXC"), preset("Observe")):
            self.w.handle(Command("preview", cfg))
            self.assertIsNone(self.w.preview_digest)
            with self.assertRaises(ValueError):
                self.w.handle(Command("start", cfg))
        self.assertFalse(self.w.store.read() or self.w.engine.broker.active)
        self.w.handle(Command("disconnect"))
        self.mexc.return_value.stop.assert_called_once()
        self.nonkyc.return_value.stop.assert_called_once()

    def test_venue_minimum_overrides_profitable_price_difference(self):
        self.compare(replace(self.rules, min_value=D(40)))
        rows = self.sheet("Scanner")
        self.assertEqual(len(rows), 6)
        self.assertTrue(all("minimum" in r[-1] for r in rows))

    def test_sell_limit_must_meet_minimum_even_when_the_sweep_would_pay_more(self):
        self.compare()
        layered = replace(
            self.upper,
            bids=((D(".90"), D(1)), (D(".45"), D(1))),
            asks=((D(".95"), D(50)),),
            seq=self.upper.seq + 1,
        )
        self.send(self.w.comparison, layered)
        row = next(r for r in self.sheet("Scanner") if r[:3] == ("MEXC", "NonKYC", "2"))
        self.assertGreater(D(row[4]), D(".10"))
        self.assertEqual(row[3], "Skip")
        self.assertIn("minimum", row[-1])

    def test_comparison_drops_skewed_expired_and_disconnected_books(self):
        self.compare()
        self.ms = 500
        self.send(self.w.comparison, replace(self.upper, at=500))
        self.assertEqual(self.view().live_deadline, 2)
        self.assertTrue(self.sheet("Scanner"))
        self.ms = 501
        self.send(self.w.comparison, replace(self.upper, at=501))
        self.assertFalse(self.sheet("Scanner"))
        self.assertIn("skew", self.view().message)
        self.send(self.w.market, replace(self.books["MEXC"], at=501, expires_at=2000))
        self.assertFalse(self.sheet("Scanner"))
        self.send(self.w.market, replace(self.books["MEXC"], at=501))
        self.assertTrue(self.sheet("Scanner"))
        self.send(self.w.market, "Lost feed")
        self.assertFalse(self.sheet("Scanner"))
        self.assertTrue(self.sheet("Ladder"))
        self.ms = 2502
        self.assertFalse(self.sheet("Ladder") or self.view().live_ready)
