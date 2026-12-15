"""Delayed public reports versus the simulated order clock."""

import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from firomm.broker import Latency
from firomm.dashboard import snapshot
from firomm.engine import Engine
from firomm.model import EPOCH, LiveTrade, Trade, preset
from firomm.store import Store
from firomm.venues import RULES, demo, use_live_rules

BOOK = next(demo())


class LiveSettlementTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(use_live_rules, {})
        use_live_rules({"MEXC": RULES["MEXC"]})

    def run_to_last_second(self, name, minutes=1, store=None):
        config = replace(
            preset(name),
            live=True,
            single=True,
            duration_min=D(minutes),
            order_value=D(10),
            schedule_amount=D(4 if name == "Buyback" else 8),
        ).derive()
        e = Engine(config, store, events=[BOOK])
        e.start()
        for sec in range(1, 60):
            t = EPOCH + sec * 1000
            e.live_tick(t, replace(BOOK, at=t))
        return e

    def report(self, e, execution, receipt, qty):
        side, price = ("sell", ".55") if e.config.template == "Buyback" else ("buy", ".552")
        trade = LiveTrade("MEXC", side, D(price), D(qty), EPOCH + receipt, EPOCH + execution)
        e.live_tick(trade.at, trade)

    def test_cancel_wins_at_exact_ioc_arrival(self):
        use_live_rules({})
        latency = Latency(submit=350, second_leg=350, cancel=350)
        e = Engine(preset("Cross-venue lab"), latency=latency)
        e.start()
        e.advance(EPOCH + 20000)
        orders = list(e.broker.active)
        self.assertEqual(len(orders), 2)
        e.command("pause")
        for order in orders:
            self.assertEqual(order.q.kind, "ioc")
            self.assertEqual(order.cancel_at, order.arrival)
        e.advance(EPOCH + 20350)
        self.assertFalse(e.broker.executions or e.broker.active)
        self.assertTrue(all(o.state == "canceled" for o in orders))
        self.assertFalse(any(ledger.reserves for ledger in e.ledgers.values()))

    def test_full_and_partial_reports_across_repricing(self):
        for name in ("Buyback", "Liquidation"):
            for first_qty in (10, 2):
                results = []
                for delay in (0, 110):
                    with self.subTest(name=name, qty=first_qty, delay=delay):
                        e = self.run_to_last_second(name, 2)
                        self.report(e, 59940, 59940 + delay, first_qty)
                        self.assertEqual(e.broker.executions[0]["at"], EPOCH + 59940)
                        e.live_tick(EPOCH + 60300, replace(BOOK, at=EPOCH + 60300))
                        self.report(e, 60400, 60500, 4)
                        if first_qty == 2:
                            self.assertEqual(e.broker.serial, 1)
                            self.assertTrue(e.ledgers["MEXC"].reserves)
                            self.assertEqual(len(e.broker.executions), 1)
                            for ms in (61000, 62000):
                                e.live_tick(EPOCH + ms, replace(BOOK, at=EPOCH + ms))
                            self.report(e, 62400, 62500, 10)
                        self.assertEqual(e.broker.serial, 2)
                        results.append((e.broker.executions, e.schedule_done))
                        if name == "Buyback":
                            self.assertEqual(e.ledgers["MEXC"].firo, D("7.25"))
                            self.assertEqual(e.schedule_done, D("3.995475"))
                        else:
                            self.assertEqual(e.schedule_done, D(8))
                self.assertEqual(*results)

    def test_delayed_trade_keeps_the_original_maker_price_after_a_depth_update(self):
        e = self.run_to_last_second("Buyback", 2)
        order = e.broker.active[0]
        self.assertEqual(order.q.price, D(".55"))
        bids = tuple((p + D(".0005"), q) for p, q in BOOK.bids)
        asks = tuple((p + D(".0005"), q) for p, q in BOOK.asks)
        moved = replace(BOOK, at=EPOCH + 60000, seq=BOOK.seq + 1, bids=bids, asks=asks)
        e.live_tick(moved.at, moved)
        self.assertGreater(moved.bids[0][0], order.q.price)
        self.report(e, 59940, 60050, 1)
        self.assertEqual(e.broker.executions[0]["price"], order.q.price)
        self.assertEqual(e.broker.executions[0]["at"], EPOCH + 59940)

    def test_deadline_is_exclusive_and_final_reports_can_still_settle(self):
        for execution in (59999, 60000, 60001):
            with self.subTest(execution=execution):
                e = self.run_to_last_second("Buyback")
                e.live_tick(EPOCH + 60000, replace(BOOK, at=EPOCH + 60000))
                self.assertEqual(e.status, "Stopping")
                self.assertTrue(e.ledgers["MEXC"].reserves)
                self.report(e, execution, 61999, 1)
                e.live_tick(EPOCH + 62000)
                self.assertEqual(e.status, "Stopped")
                self.assertFalse(e.ledgers["MEXC"].reserves or e.broker.active)
                self.assertEqual(e.broker.serial, 1)
                self.assertEqual(e.ledgers["MEXC"].firo, int(execution < 60000))

    def test_entire_execution_time_estimate_must_precede_cancel(self):
        for uncertainty in (48, 49, 90):
            with self.subTest(uncertainty=uncertainty):
                e = self.run_to_last_second("Buyback")
                trade = LiveTrade(
                    "MEXC", "sell", D(".54"), D(4), EPOCH + 60100, EPOCH + 59951, uncertainty
                )
                e.live_tick(trade.at, trade)
                self.assertEqual(bool(e.broker.executions), uncertainty < 49)

    def test_offline_trade_exactly_at_deadline_cannot_fill(self):
        events = [replace(BOOK, at=EPOCH + sec * 1000) for sec in range(61)]
        events.append(Trade("MEXC", "sell", D(".55"), D(10), EPOCH + 60000))
        e = Engine(replace(preset("Buyback"), single=True, duration_min=D(1)), events=events)
        e.start()
        e.advance(EPOCH + 60000)
        self.assertEqual(e.broker.serial, 1)
        self.assertEqual(e.schedule_done, 0)
        self.assertEqual(e.status, "Stopped")

    def test_reversed_execution_clock_or_expired_report_interrupts(self):
        for first, execution in ((59400, 59300), (57800, 57999)):
            e = self.run_to_last_second("Liquidation", 2)
            self.report(e, first, 59500, 1)
            self.report(e, execution, 60000, 1)
            self.assertEqual(e.status, "Paused")
            self.assertEqual(e.schedule_done, 1)
            self.assertFalse(e.broker.active or e.books["MEXC"].healthy)

    def test_old_depth_expires_during_silence_before_new_print(self):
        e = self.run_to_last_second("Buyback", 2)
        late = replace(BOOK, at=EPOCH + 59400, expires_at=EPOCH + 59500)
        e.live_tick(late.at, late)
        self.assertEqual(e.books["MEXC"], late)
        self.assertEqual(e.status, "Running")
        self.report(e, 59501, 59502, 1)
        self.assertEqual(e.status, "Paused")
        self.assertFalse(e.broker.executions or e.books["MEXC"].healthy)

    def test_automatic_stop_preserves_loss_references_before_and_after_restart(self):
        for restart in (False, True):
            with (
                self.subTest(restart=restart),
                TemporaryDirectory() as folder,
                closing(Store(Path(folder))) as store,
            ):
                e = self.run_to_last_second("Liquidation", store=store)
                refs = e.account.peak, e.account.opening
                bids, asks = (
                    tuple((p - D(".10"), q) for p, q in levels) for levels in (BOOK.bids, BOOK.asks)
                )
                book = replace(BOOK, seq=BOOK.seq + 1, bids=bids, asks=asks)
                for ms in (59200, 60000, 61000, 62000):
                    e.live_tick(EPOCH + ms, replace(book, at=EPOCH + ms))
                if restart:
                    e = Engine.recover(store, store.read())
                self.assertEqual(e.status, "Stopped")
                self.assertTrue(e.account.stale and e.account.latch)
                view = snapshot(e, live_ready=True, live_book=book)
                self.assertEqual(dict(view.metrics)["Equity (USDT)"], "Unpriced")
                e.command("review")
                self.assertFalse(e.account.latch)
                self.assertEqual((e.account.peak, e.account.opening), refs)
