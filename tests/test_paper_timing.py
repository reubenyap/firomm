"""Paper decisions on the same price path with different event timing."""

import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from firomm.engine import Engine
from firomm.model import EPOCH, Book, Trade, preset
from firomm.store import Store
from firomm.venues import record


def book(ms, venue="MEXC", mid=".55"):
    tick = D(".0001")
    bids = ((D(mid) - tick, D(500)),)
    asks = ((D(mid) + tick, D(500)),)
    return Book(venue, bids, asks, EPOCH + ms, seq=ms + 1)


def print_at(ms, price=".55"):
    return Trade("MEXC", "sell", D(price), D(10), EPOCH + ms)


class PaperTimingTests(unittest.TestCase):
    def test_reference_expiry_latches_the_same_cooldown_as_a_trade(self):
        for with_print in (False, True):
            with self.subTest(with_print=with_print):
                events = [
                    book(0),
                    book(0, "Biconomy"),
                    book(0, "NonKYC", ".56"),
                    book(1000),
                    book(1000, "NonKYC", ".56"),
                ]
                if with_print:
                    events.append(print_at(2001))  # Cannot fill the resting .5445 bid.
                events.append(book(2100, "Biconomy"))
                for ms in range(3000, 18000, 1000):
                    events.extend((book(ms), book(ms, "Biconomy")))
                desk = Engine(preset("Protected range"), events=events)
                desk.start()
                desk.advance(EPOCH + 2001)
                self.assertEqual(desk.status, "Suspended")
                self.assertIn("180.18 bp", desk.reason)
                self.assertEqual(len(desk.broker.active), 2)
                self.assertTrue(all(o.cancel_at for o in desk.broker.active))
                shock = desk.shocks["MEXC"]
                self.assertEqual(shock.until, EPOCH + 2001 + 1_800_000)
                self.assertIsNone(shock.healthy_since)
                if not with_print:
                    self.assertEqual(shock.last, EPOCH + 1000)
                    self.assertEqual(shock.closes[-1][0], EPOCH + 1000)
                desk.advance(EPOCH + 15000)
                self.assertFalse(desk.broker.executions or desk.broker.active)
                self.assertEqual(desk.status, "Suspended")
                self.assertIn("Cooldown", desk.reason)

    def test_stepped_opening_move_suspends_like_a_single_move(self):
        for stepped in (False, True):
            events = [book(0)]
            if stepped:
                events.extend((book(250, mid=".553"), book(500, mid=".556"), book(750, mid=".559")))
            events.extend(book(t, mid=".562") for t in (999, 1030, 2030))
            for restart in (False, True):
                with self.subTest(stepped=stepped, restart=restart):
                    profile = Path(self.enterContext(TemporaryDirectory()))
                    path = profile / "opening.jsonl"
                    record(path, events, permitted=True)
                    store = self.enterContext(closing(Store(profile)))
                    cfg = replace(preset("Protected range"), single=True, replay=str(path))
                    desk = Engine(cfg, store)
                    self.addCleanup(desk.tape.close)
                    desk.start()
                    if restart:
                        desk.advance(EPOCH + 250)
                        desk.tape.close()
                        desk = Engine.recover(store, store.read())
                        self.addCleanup(desk.tape.close)
                    desk.advance(EPOCH + 1030)
                    if restart:
                        desk.command("resume")
                    elif not stepped:
                        self.assertEqual([o.state for o in desk.broker.active], ["cancel pending"] * 2)
                    self.assertEqual(desk.status, "Suspended")
                    self.assertIn("Midpoint moved 2.182% in 60 s and 2.182% in 5 min", desk.reason)
                    self.assertTrue(all(o.cancel_at for o in desk.broker.active))

    def test_scheduled_minute_is_independent_of_trade_arrival(self):
        cfg = replace(
            preset("Buyback"), single=True, duration_min=D(2), schedule_amount=D("1.5")
        ).derive()
        for with_print in (False, True):
            with self.subTest(with_print=with_print):
                events = [book(t) for t in range(0, 60000, 1000)]
                if with_print:
                    events.append(print_at(60000))  # No prior order exists.
                events.extend((print_at(60300, ".54"), book(61000)))
                desk = Engine(cfg, events=events)
                desk.start()
                self.assertIn("below minimum", desk.skipped[0])
                desk.advance(EPOCH + 60000)
                self.assertGreaterEqual(desk.books["MEXC"].valid_until, desk.now)
                (bid,) = desk.broker.active
                self.assertEqual(bid.created, EPOCH + 60000)
                self.assertEqual((bid.q.qty, bid.q.price), (D("2.72"), D(".55")))
                desk.advance(EPOCH + 60300)
                self.assertEqual(bid.done, bid.q.qty)
