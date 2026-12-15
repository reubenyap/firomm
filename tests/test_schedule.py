"""Pacing, progress and reconciliation on deterministic paper inputs."""

import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from firomm.dashboard import preview, snapshot
from firomm.engine import Engine
from firomm.model import EPOCH, LiveTrade, preset
from firomm.store import Store
from firomm.venues import RULES, demo, use_live_rules

SELL = preset("Liquidation")
BUY = preset("Buyback")


class ScheduleTests(unittest.TestCase):
    def test_preview_shows_the_order_cap_after_book_and_caution_reductions(self):
        for preset_config in (SELL, BUY):
            # Single-book opt-in does not reduce the budget if multiple books qualify.
            config = replace(preset_config, single=True, duration_min=D(1))
            for events, cap in ((None, D(5)), ([next(demo())], D("2.5"))):
                e = Engine(config, events=events)
                for caution in (False, True):
                    with self.subTest(template=config.template, books=len(e.books), caution=caution):
                        e.caution = caution
                        e._evaluate(False)
                        budget = cap / 2 if caution else cap
                        self.assertIn(f"Up to {budget} USDT", preview(e))
                        (order,) = e.candidates
                        value = order.price * order.qty
                        if order.side == "buy":
                            value *= 1 + config.fee
                        self.assertLessEqual(value, budget)
                        self.assertLess(budget - value, D(".01"))

    def test_invalid_limits_and_incompatible_controls(self):
        for changes in (
            {"schedule_amount": D(0)},
            {"duration_min": D("0.5")},
            {"duration_min": D("1.5")},
            {"duration_min": D(10081)},
            {"price_limit": D(".61")},
            {"price_limit": D(".49")},
            {"participation": D(0)},
            {"participation": D(".101")},
            {"high": D(0)},
            {"ordinary": True},
            {"exit_confirmed": True},
        ):
            for config in (BUY, SELL):
                with (
                    self.subTest(config=config.template, changes=changes),
                    self.assertRaises(ValueError),
                ):
                    Engine(replace(config, **changes))
        for config in (
            replace(SELL, basis=None),
            replace(SELL, inventory=D(80)),
            replace(BUY, budget=D(10)),
            replace(BUY, buy_budget=D(49)),
        ):
            with self.assertRaises(ValueError):
                Engine(config)
        # No target or deadband for a one-way program.
        Engine(replace(BUY, high=D(".06")).derive())

    def test_minute_release_and_fee_inclusive_progress(self):
        for c, target, side in ((SELL, D(9), "sell"), (BUY, D(5), "buy")):
            e = Engine(replace(c, schedule_amount=target, duration_min=D(3)).derive())
            self.assertIn("One maker order per minute", preview(e))
            self.assertFalse(e.broker.orders)
            e.start()
            for minute in range(3):
                e.advance(EPOCH + minute * 60_000 + 59_000)
                self.assertEqual(e.broker.serial, minute + 1)
                self.assertLessEqual(e.schedule_done, target * (minute + 1) / 3)
                self.assertGreater(e.schedule_done, target * (minute + 1) / 3 - D(".01"))
            e.advance(EPOCH + 300_000)
            self.assertEqual(e.status, "Stopped")
            self.assertLessEqual(e.now, EPOCH + 180_000)
            self.assertFalse(e.broker.active or e.ledgers["MEXC"].reserves)
            self.assertIn("Finished", snapshot(e).message)
            self.assertIn("Schedule progress", dict(snapshot(e).metrics))
            for i, order in enumerate(e.broker.orders.values()):
                self.assertEqual(order.created, EPOCH + i * 60_000)
                self.assertEqual((order.q.kind, order.q.side), ("maker", side))
            if side == "buy":
                spent = sum(f["price"] * f["qty"] + f["fee"] for f in e.broker.executions)
                self.assertEqual(e.schedule_done, spent)
                self.assertLessEqual(spent, target)
            else:
                self.assertEqual(e.schedule_done, target)
                self.assertGreaterEqual(e.ledgers["MEXC"].realized, 0)

    def test_unmarketable_limits_cancel_without_a_final_sweep(self):
        for c, limit in ((SELL, ".60"), (BUY, ".50")):
            e = Engine(replace(c, duration_min=D(2), price_limit=D(limit)))
            e.start()
            e.advance(EPOCH + 59_650)
            self.assertEqual(e.broker.active[0].state, "cancel pending")
            e.advance(EPOCH + 120_000)
            self.assertEqual(e.status, "Stopped")
            self.assertEqual(e.schedule_done, 0)
            self.assertEqual(e.broker.serial, 2)
            for order in e.broker.orders.values():
                self.assertEqual(order.q.price, D(limit))
                self.assertEqual(order.state, "canceled")

    def test_paused_minutes_do_not_trigger_a_burst_or_extend_the_deadline(self):
        e = Engine(replace(BUY, duration_min=D(3)))
        e.start()
        e.advance(EPOCH + 2000)
        self.assertTrue(e.broker.executions[-1]["partial"])
        e.command("pause")
        e.advance(EPOCH + 3000)
        with self.assertRaisesRegex(ValueError, "Scheduled strategies"):
            e.command("exit", SELL)
        e.command("resume")
        self.assertFalse(e.broker.active)
        e.command("pause")
        e.advance(EPOCH + 150_000)
        e.command("resume")
        self.assertEqual(len(e.broker.active), 1)
        self.assertLessEqual(
            BUY.budget - e.ledgers["MEXC"].free_cash - e.schedule_done, BUY.order_value
        )
        e.advance(EPOCH + 181_000)
        self.assertEqual(e.broker.serial, 2)
        self.assertEqual(e.status, "Stopped")
        self.assertLessEqual(e.schedule_done, BUY.order_value * 2)

    def test_restart_during_a_partial_fill_preserves_both_clocks(self):
        with TemporaryDirectory() as directory:
            with closing(Store(Path(directory))) as store:
                e = Engine(replace(BUY, duration_min=D(2)), store)
                e.start()
                e.advance(EPOCH + 2000)
                spent = e.schedule_done
                self.assertGreater(spent, 0)
                self.assertTrue(e.broker.active)
            with closing(Store(Path(directory))) as store:
                e = Engine.recover(store, store.read())
                e.advance(EPOCH + 8000)
                self.assertEqual(e.schedule_done, spent)
                e.command("resume")
                e.advance(EPOCH + 59_999)
                self.assertFalse(e.broker.active)
                e.advance(EPOCH + 60_000)
                self.assertEqual(len(e.broker.active), 1)
                e.advance(EPOCH + 120_000)
                self.assertEqual(e.status, "Stopped")
                self.assertEqual(e.broker.serial, 2)
                self.assertLessEqual(e.schedule_done, spent + BUY.order_value)

    def test_live_paper_clock_starts_on_confirmation_and_uses_realistic_delay(self):
        self.addCleanup(use_live_rules, {})
        use_live_rules({"MEXC": RULES["MEXC"]})
        book = next(demo())
        e = Engine(replace(BUY, single=True, live=True, duration_min=D(1)), events=[book])
        self.assertIn("Up to 2.5 USDT per order", preview(e))
        e.now += 500
        start = e.now
        e.start()
        self.assertLessEqual(BUY.budget - e.ledgers["MEXC"].free_cash, BUY.order_value / 2)
        e.live_tick(start + 300, LiveTrade("MEXC", "sell", D(".54"), D(20), start + 300, start + 200))
        self.assertGreater(e.schedule_done, 0)
        for second in range(1, 61):
            at = start + second * 1000
            e.live_tick(at, replace(book, at=at))
        self.assertEqual(e.now, start + 60_000)
        self.assertEqual(e.status, "Stopped")
        self.assertEqual(e.broker.serial, 1)

    def test_stopped_demo_loss_during_gap_can_be_acknowledged_without_repricing(self):
        config = replace(SELL, venue="NonKYC", daily_loss=D(".00001"), duration_min=D(3))
        e = Engine(config)
        e.start()
        e.advance(EPOCH + 90500)
        self.assertTrue(e.account.stale and e.account.latch)
        refs = e.account.peak, e.account.opening
        e.command("stop")
        e.advance(EPOCH + 99000)
        e.command("review")
        self.assertEqual((e.status, e.now), ("Stopped", EPOCH + 90500))
        self.assertEqual((e.account.peak, e.account.opening), refs)
        self.assertFalse(e.account.latch)

    def test_shrinking_depth_withdraws_an_oversize_bid(self):
        self.addCleanup(use_live_rules, {})
        use_live_rules({"MEXC": RULES["MEXC"]})
        book = next(demo())
        c = replace(BUY, single=True, live=True, participation=D(".005"), duration_min=D(2))
        e = Engine(c, events=[book])
        e.start()
        bids = tuple((price, qty / 2) for price, qty in book.bids)
        e.live_tick(EPOCH + 500, replace(book, seq=book.seq + 1, bids=bids, at=EPOCH + 500))
        self.assertFalse(e.reason)
        self.assertEqual(e.broker.active[0].state, "cancel pending")
        e.live_tick(EPOCH + 1000)
        self.assertTrue(e.ledgers["MEXC"].reserves)
        e.live_tick(EPOCH + 1500, replace(e.books["MEXC"], at=EPOCH + 1500))
        e.live_tick(EPOCH + 2850)
        self.assertFalse(e.broker.active)
        self.assertEqual(e.broker.serial, 1)
