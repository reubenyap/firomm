"""Paper loss caps belong to the session, including other venues and pending exits."""

import unittest
from contextlib import ExitStack, closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from firomm.engine import Engine
from firomm.model import EPOCH, VENUES, Book, Quote, preset
from firomm.store import Store
from firomm.venues import record

CROSS = preset("Cross-venue lab")
HEDGE = replace(CROSS, exit_confirmed=True, exit_qty=D(50), exit_loss=D(".15"), exit_price=D(".5464"))


def alternating_books():
    """Move the sell bid away between the default 150 ms and 280 ms leg arrivals."""
    for second in range(16):
        sell = {1: "Biconomy", 9: "NonKYC"}.get(second)
        buy = {1: "NonKYC", 9: "Biconomy"}.get(second)
        for venue in VENUES:
            mid = D(".5549") if venue == sell else D(".5468") if venue == buy else D(".55")
            book = Book(
                venue,
                ((mid - D(".0001"), D(1000)),),
                ((mid + D(".0001"), D(1000)),),
                EPOCH + second * 1000,
                second * 10,
            )
            if venue == sell:
                expensive = book
            yield book
        if sell:
            yield replace(
                expensive, at=expensive.at + 200, seq=expensive.seq + 1, bids=((D(".5538"), D(1000)),)
            )


class ExitLimitTests(unittest.TestCase):
    def test_pending_hedge_keeps_its_original_window_during_restart_and_interrupt(self):
        for action, at in (
            ("restart", 1150),
            ("restart", 1200),
            ("restart", 2000),
            ("interrupt", 1200),
            ("interrupt", 2000),
        ):
            with self.subTest(action=action, at=at), TemporaryDirectory() as folder:
                path = Path(folder) / "decision.jsonl"
                record(path, alternating_books(), permitted=True)
                with closing(Store(Path(folder))) as store, ExitStack() as tapes:
                    e = Engine(replace(CROSS, replay=str(path)), store)
                    tapes.callback(e.tape.close)
                    e.start()
                    e.advance(EPOCH + at, wait_for_hedge=True)
                    self.assertEqual(e.hedge_waiting, at >= 1280)
                    self.assertEqual(bool(e.broker.active), at < 1280)
                    if action == "restart":
                        e.tape.close()
                        original = path.read_bytes()
                        path.write_bytes(original + b"{}\n")
                        with self.assertRaisesRegex(ValueError, "Recording changed"):
                            Engine.recover(store, store.read())
                        path.write_bytes(original)
                        e = Engine.recover(store, store.read())
                        tapes.callback(e.tape.close)
                    else:
                        e.interrupt("lost heartbeat")
                    e.advance(EPOCH + 9000, wait_for_hedge=True)
                    self.assertTrue(e.hedge_waiting)
                    self.assertEqual((e.now, e.hedge_remaining_ms), (EPOCH + 1280, 4850))
                    self.assertFalse(e.broker.active)
                    with self.assertRaisesRegex(ValueError, "confirmation"):
                        e.command("exit", replace(HEDGE, exit_confirmed=False))
                    self.assertTrue(e.hedge_waiting)
                    e.command("exit", HEDGE)
                    e.advance(e.now + 150, wait_for_hedge=True)
                    self.assertEqual((e.status, e.residual), ("Paused", 0))
                    self.assertEqual(e.warm_until, e.now + 5000)
                    self.assertIn("Warming up", e.reason)

    def test_interrupted_pair_with_no_residual_warms_up_after_settlement(self):
        events = [b for b in alternating_books() if b.at != EPOCH + 1200]
        e = Engine(CROSS, events=events)
        e.start()
        e.advance(EPOCH + 1150)
        self.assertTrue(e.broker.active)
        e.interrupt("lost heartbeat")
        e.advance(EPOCH + 1280, wait_for_hedge=True)
        self.assertEqual((e.residual, e.warm_until), (0, e.now + 5000))
        self.assertFalse(e.deferred_warmup or e.broker.active)
        self.assertIn("Warming up", e.reason)

    def test_opposite_routes_share_caps_in_replay_and_after_restart(self):
        for restart in (False, True):
            with self.subTest(restart=restart), TemporaryDirectory() as folder:
                path = Path(folder) / "alternating.jsonl"
                record(path, alternating_books(), permitted=True)
                with closing(Store(Path(folder))) as store, ExitStack() as tapes:
                    e = Engine(replace(CROSS, replay=str(path)), store)
                    tapes.callback(e.tape.close)
                    e.start()
                    e.advance(EPOCH + 1280)
                    self.assertEqual((e.status, e.residual), ("Paused", 50))
                    e.command("exit", HEDGE)
                    e.advance(EPOCH + 1500)
                    self.assertEqual(e.residual, 0)
                    self.assertEqual(e.ledgers["NonKYC"].exit_loss, D(".11936"))
                    if restart:
                        e.tape.close()
                        e = Engine.recover(store, store.read())
                        tapes.callback(e.tape.close)
                    e.advance(EPOCH + 8000)
                    e.command("resume")
                    e.advance(EPOCH + 9280)
                    self.assertEqual((e.status, e.residual), ("Paused", 50))
                    self.assertEqual(e.broker.orders[e.pair[0]].q.venue, "Biconomy")
                    with self.assertRaisesRegex(ValueError, "session exit cap"):
                        e.command("exit", HEDGE)
                    with self.assertRaisesRegex(ValueError, "remaining session allowance"):
                        e.command("exit", replace(HEDGE, exit_qty=D(100)))
                    self.assertFalse(e.broker.active or any(l.reserves for l in e.ledgers.values()))
                    self.assertEqual(store.read()["activity"][0][1], "rejected")
                    # A larger cumulative cap of 70 authorizes only 20 more FIRO.
                    request = replace(HEDGE, exit_qty=D(70), exit_loss=D(".30"))
                    e.command("exit", request)
                    e.advance(e.now + 150)
                    self.assertEqual(e.residual, 30)
                    e.command("exit", replace(request, exit_qty=D(100)))
                    e.advance(e.now + 150)
                    self.assertEqual((e.status, e.residual), ("Paused", 0))
                    self.assertEqual(sum(l.exit_used for l in e.ledgers.values()), 100)
                    self.assertEqual(sum(l.exit_loss for l in e.ledgers.values()), D(".23872"))

    def test_other_venue_pending_exit_counts_toward_quantity_and_loss(self):
        e = Engine(CROSS)
        c = replace(HEDGE.local(), exit_price=D(".54"), exit_qty=D(20), exit_loss=D(".2216"))
        first = Quote("MEXC", "sell", c.exit_price, D(10), "ioc", "exit")
        second = replace(first, venue="Biconomy")
        args = e.ledgers, e.books, e.now
        self.assertTrue(e.broker.submit([first], c, *args))
        e.broker.cancel(e.now)
        self.assertFalse(e.broker.submit([second], replace(c, exit_qty=D(19)), *args))
        self.assertFalse(e.broker.submit([second], replace(c, exit_loss=D(".2215")), *args))
        self.assertTrue(e.broker.submit([second], c, *args))

    def test_rejections_are_actionable_and_a_valid_sale_is_still_possible(self):
        c = preset("Protected range")
        e = Engine(c)
        e.start()
        e.command("pause")
        e.advance(EPOCH + 500)
        request = replace(c, exit_confirmed=True, exit_qty=D(10), exit_price=D(".54"), exit_loss=D(5))
        with self.assertRaisesRegex(ValueError, "Loss exit rejected.*outside"):
            e.command("exit", replace(request, exit_price=D(".49")))
        with self.assertRaisesRegex(ValueError, "Loss exit rejected.*exposure"):
            e.command("exit", replace(request, exit_qty=D(120)))
        e.interrupt("test")
        with self.assertRaisesRegex(ValueError, "Warming up"):
            e.command("exit", request)
        self.assertFalse(e.broker.active or e.ledgers["MEXC"].reserves)
        e.advance(EPOCH + 6000)
        e.command("exit", request)
        e.advance(e.now + 150)
        self.assertEqual(e.ledgers["MEXC"].exit_used, 10)
        self.assertEqual(e.status, "Paused")
