"""The desktop consumes a bounded stream with fresh opt-in on each launch."""

import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from hashlib import file_digest
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from firomm.engine import Engine
from firomm.model import EPOCH, Command, LiveTrade, Trade, preset
from firomm.store import Store
from firomm.venues import RULES, demo, live_mexc_rules, record, use_mexc_rules
from firomm.worker import Worker
from tests.test_exit_limits import alternating_books


class ReplaySetupTests(unittest.TestCase):
    def setup_with_delay(self, failure=None):
        profile = Path(self.enterContext(TemporaryDirectory()))
        path = profile / "replay.jsonl"
        record(path, islice(demo(), 25), permitted=True)
        config = replace(preset("Protected range"), replay=str(path))
        now = offset = calls = 0
        worker = Worker(profile, clock=lambda: now, wall=lambda: now + offset)

        def slow_hash(*args):
            nonlocal now, offset, calls
            calls += 1
            for _ in range(8):
                now += 0.5
                if calls == 2 and failure == "lost heartbeat":
                    continue
                worker.send(Command("heartbeat"))
            if calls == 2 and failure == "wall jump":
                offset += 10
            return file_digest(*args)

        worker.send(Command("preview", config))
        worker.send(Command("start", config))
        worker.send(Command("heartbeat"))
        worker.send(Command("close"))
        with patch("firomm.venues.file_digest", side_effect=slow_hash):
            worker.run()
        self.assertEqual(calls, 2)
        return worker.poll()

    def test_slow_preview_and_start_do_not_advance_or_pause_the_replay(self):
        view = self.setup_with_delay()
        self.assertEqual((view.status, view.now), ("Running", EPOCH))

    def test_slow_hash_does_not_mask_interruption(self):
        for failure in ("lost heartbeat", "wall jump"):
            with self.subTest(failure=failure):
                view = self.setup_with_delay(failure)
                self.assertEqual((view.status, view.now), ("Paused", EPOCH))
                self.assertIn("interrupted", view.message)


class LiveWorkerTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(use_mexc_rules, None)
        self.time = 0
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.feed = self.enterContext(patch("firomm.mexc_feed.MarketFeed"))
        self.w = Worker(
            self.profile, clock=lambda: self.time / 1000, wall=lambda: (self.time + EPOCH) / 1000
        )
        self.w.store = self.enterContext(closing(Store(self.profile)))
        self.w.engine = Engine(preset("Observe"))
        self.feed.assert_not_called()
        self.w.handle(Command("connect"))
        self.cfg = replace(
            preset("Protected range"), live=True, single=True, lower=None, upper=None, max_qty=None
        )
        self.preview = Command("preview", self.cfg, request_id=1)
        self.start = Command("start", self.cfg, request_id=1)
        self.rules = RULES["MEXC"]
        self.first = replace(next(demo()), at=0)

    def publish(self, *events):
        for event in events:
            self.w.market.publish(event)
        self.w.market.update(self.w.engine, self.w.clock)

    def launch(self):
        self.publish(self.rules, self.first)
        self.w.handle(self.preview)
        self.w.handle(self.start)
        return self.w.engine

    def launch_schedule(self):
        config = replace(preset("Liquidation"), live=True, single=True, duration_min=D(1))
        self.publish(self.rules, self.first)
        self.w.handle(Command("preview", config))
        self.w.handle(Command("start", config))
        return self.w.engine

    def run_loop(self, *steps):
        commands = iter(steps)

        def receive(timeout):
            self.time, action = next(commands)
            return Command(action)

        with patch.object(self.w.commands, "get", side_effect=receive):
            self.w.loop()
        return self.w.poll()

    def test_generation_survives_a_gap_and_explicit_reconnect(self):
        self.publish(self.rules)
        self.assertIn("Waiting", self.w.market.status)
        self.publish(self.first)
        generation = self.w.market.generation
        self.publish("Gap", self.rules, self.first)
        self.assertGreater(self.w.market.generation, generation)
        generation = self.w.market.generation
        self.w.handle(Command("disconnect"))
        self.w.handle(Command("connect"))
        self.publish(self.rules, self.first)
        view = self.run_loop((0, "close"))
        self.assertTrue(view.live_ready)
        self.assertGreater(view.live_generation, generation)

    def test_expired_source_depth_blocks_opening_and_cannot_restart_on_restamp(self):
        self.time = 1000
        self.publish(self.rules, replace(self.first, at=900, expires_at=999))
        self.assertIsNone(self.w.market.book)
        self.w.handle(self.preview)
        self.assertIsNone(self.w.preview_digest)
        self.first = replace(self.first, at=1000)
        e = self.launch()
        self.time = 1500
        self.publish()
        self.publish(replace(self.first, at=1300, seq=self.first.seq + 1, expires_at=1600))
        b = e.books["MEXC"]
        self.assertEqual((b.at, b.valid_until), (EPOCH + 1500, EPOCH + 1600))
        self.assertEqual(self.w.market.book.at, EPOCH + 1300)
        self.time = 1600
        self.assertEqual(self.w.live_book().valid_until, EPOCH + 1600)
        self.time = 1601
        with self.assertRaises(ValueError):
            self.w.live_book()
        self.publish(LiveTrade("MEXC", "sell", D(".54"), D(4), 1601, 1600))
        self.assertEqual(e.status, "Paused")
        self.assertFalse(e.broker.executions or e.broker.active)

    def test_delayed_receipt_after_clock_tick_keeps_original_execution_time(self):
        e = self.launch()
        self.time = 500
        self.publish()
        self.publish(LiveTrade("MEXC", "sell", D(".54"), D(4), 400, 149))
        self.assertFalse(e.broker.executions)
        self.publish(LiveTrade("MEXC", "sell", D(".54"), D(4), 450, 300))
        self.assertEqual(len(e.broker.executions), 1)
        self.assertEqual(e.broker.executions[0]["at"], EPOCH + 300)
        self.assertEqual(e.now, EPOCH + 500)

    def test_stale_execution_does_not_fill_even_when_receipt_and_depth_are_fresh(self):
        e = self.launch()
        self.time = 1500
        self.publish(replace(self.first, at=1500))
        self.time = 2400
        self.publish(LiveTrade("MEXC", "sell", D(".54"), D(4), 2300, 300))
        self.assertEqual(e.status, "Paused")
        self.assertFalse(e.broker.executions or e.broker.active)

    def test_disconnected_schedule_times_out_without_reconnecting(self):
        e = self.launch_schedule()
        self.w.handle(Command("disconnect"))
        self.assertEqual(e.status, "Paused")
        view = self.run_loop(*[(t, "heartbeat") for t in range(1000, 61000, 1000)], (60000, "close"))
        self.assertEqual((view.status, view.now), ("Stopped", e.schedule_end))
        self.assertFalse(view.live_ready or e.broker.executions)
        self.feed.assert_called_once()

    def test_failed_queue_still_expires_the_schedule(self):
        e = self.launch_schedule()
        self.w.market.overflow.set()
        self.publish()
        self.assertTrue(self.w.market.failed)
        self.time = 61000
        view = self.run_loop((61000, "close"))
        self.assertEqual((view.status, view.now), ("Stopped", e.schedule_end))
        self.assertFalse(view.live_ready)

    def test_expired_schedule_stops_on_first_view_after_recovery(self):
        e = self.launch_schedule()
        self.w.handle(Command("disconnect"))
        self.w.engine = Engine.recover(self.w.store, self.w.store.read())
        self.time = 70000
        view = self.run_loop((70000, "close"))
        self.assertEqual((view.status, view.now), ("Stopped", e.schedule_end))
        self.assertEqual(self.w.store.read()["control"], "Stopped")
        self.feed.assert_called_once()

    def test_heartbeat_recovery_defers_warmup_for_pending_hedge(self):
        self.w.handle(Command("disconnect"))
        e = self.w.engine = Engine(preset("Cross-venue lab"), events=alternating_books())
        e.start()
        e.advance(EPOCH + 2000, wait_for_hedge=True)
        self.assertTrue(e.hedge_waiting)
        original = e.now, e.warm_until
        self.run_loop((3000, "heartbeat"), (3100, "heartbeat"), (4000, "heartbeat"), (4000, "close"))
        self.assertTrue(e.deferred_warmup and e.hedge_waiting)
        self.assertEqual((e.now, e.warm_until), original)

    def test_latched_stopped_schedules_and_replays_stay_frozen(self):
        self.w.handle(Command("disconnect"))
        path = self.profile / "history.jsonl"
        record(path, alternating_books(), permitted=True)
        for config in (replace(preset("Observe"), replay=str(path)), preset("Liquidation")):
            self.time = 0
            e = self.w.engine = Engine(config)
            with self.subTest(template=config.template), closing(e.tape):
                e.start()
                e.command("stop")
                e.advance(EPOCH + 500)
                e.account.latch = "Unreviewed loss"
                self.assertEqual(e.status, "Stopped")
                with patch.object(e, "advance") as advance:
                    self.run_loop((1000, "heartbeat"), (1000, "close"))
                    advance.assert_not_called()

    def test_start_uses_latest_prices_and_retains_reviewed_limits(self):
        self.w.handle(self.preview)
        self.assertIsNone(self.w.preview_digest)
        self.publish(self.rules, self.first)
        self.w.handle(Command("preview", preset("Observe")))
        self.assertIsNone(self.w.preview_digest)
        self.w.handle(self.preview)
        frozen = self.w.live_preview[0]
        self.assertIsNone(live_mexc_rules())
        self.time = 450
        moved = replace(self.first, asks=((D(".5511"), D(500)),), seq=110, at=450)
        self.publish(moved)
        self.time = 500
        self.w.handle(self.start)
        e = self.w.engine
        self.assertEqual(e.config, frozen)
        self.assertEqual(e.books["MEXC"].at, EPOCH + 450)
        self.assertEqual(e.books["MEXC"].mid, moved.mid)
        self.assertEqual(e.now, EPOCH + 500)
        self.assertTrue(e.broker.active)
        self.assertTrue(all(o.created == e.now for o in e.broker.active))
        self.assertEqual(live_mexc_rules(), self.rules)
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.w.recording(str(self.profile / "prices.jsonl"))
        self.assertFalse((self.profile / "prices.jsonl").exists())
        self.w.handle(Command("emergency"))
        self.assertIsNone(self.w.market)
        self.assertEqual(e.status, "Stopped")
        self.feed.return_value.stop.assert_called_once()
        draft = preset("Observe")
        self.w.handle(Command("preview", draft))
        self.w.handle(Command("start", draft))
        self.assertIsNone(live_mexc_rules())
        self.assertFalse(self.w.engine.config.live)

    def test_no_start_after_preview_timeout_disconnect_or_rules_change(self):
        self.publish(self.rules, self.first)
        self.w.handle(self.preview)
        self.time = 30001
        self.publish(replace(self.first, at=self.time))
        with self.assertRaisesRegex(ValueError, "expired"):
            self.w.handle(self.start)
        self.w.handle(self.preview)
        self.publish("Market unavailable", self.rules, replace(self.first, at=self.time))
        with self.assertRaisesRegex(ValueError, "expired"):
            self.w.handle(self.start)
        self.w.handle(self.preview)
        self.publish(replace(self.rules, min_qty=D(3)), replace(self.first, at=self.time))
        with self.assertRaisesRegex(ValueError, "expired"):
            self.w.handle(self.start)
        self.w.handle(Command("disconnect"))
        with self.assertRaisesRegex(ValueError, "Preview"):
            self.w.handle(self.start)
        self.assertFalse(self.w.store.read())

    def test_stale_depth_drops_orders_before_a_delayed_trade(self):
        e = self.launch()
        self.time = 500
        self.publish()
        self.time = 2100
        self.publish(Trade("MEXC", "sell", D(".54"), D(100), self.time))
        self.assertFalse(e.broker.executions)
        self.assertFalse(e.broker.active)
        self.assertEqual(e.status, "Paused")
        self.assertIsNone(self.w.market.book)
        with self.assertRaises(ValueError):
            self.w.handle(Command("resume"))
        for delta in range(6):
            self.time = 3000 + delta * 1000
            self.publish(replace(self.first, at=self.time))
        self.assertEqual(e.status, "Paused")
        self.w.handle(Command("resume"))
        self.assertEqual(e.status, "Running")
        old = self.w.market
        self.w.handle(Command("disconnect"))
        self.assertEqual(e.status, "Paused")
        self.w.handle(Command("connect"))
        old.publish(self.first)
        self.assertIsNone(self.w.market.book)
        self.publish(replace(self.rules, min_qty=D(5)), replace(self.first, at=self.time))
        self.assertIsNone(self.w.market.book)
        self.assertIn("rules changed", self.w.market.status)

    def test_queue_overrun_pauses_without_simulating_buffered_prints(self):
        e = self.launch()
        self.time = 500
        self.publish()
        burst = [Trade("MEXC", "sell", D(".54"), D(100), 500)] * 130
        self.publish(*burst)
        self.assertEqual(e.status, "Paused")
        self.assertFalse(e.broker.executions)
        self.assertFalse(e.broker.active)
        self.assertIsNone(self.w.market.book)
        self.feed.return_value.stop.assert_called_once()

    def test_delayed_print_cannot_fill_a_later_order(self):
        e = self.launch()
        self.time = 160
        self.publish()
        self.publish(Trade("MEXC", "sell", D(".54"), D(4), 149))
        self.time = 400
        self.publish(LiveTrade("MEXC", "sell", D(".54"), D(4), 400, 149))
        self.assertFalse(e.broker.executions)
        self.time = 500
        self.publish(LiveTrade("MEXC", "sell", D(".54"), D(4), 500, 450))
        self.assertEqual(len(e.broker.executions), 1)
