"""Live-paper interlocks exercised with local values, no network or keys."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from firomm.engine import Engine
from firomm.model import EPOCH, LiveTrade, Trade, preset
from firomm.store import Store, dumps
from firomm.venues import FIXTURES, RULES, Mexc, demo, use_live_rules

CFG = replace(preset("Protected range"), live=True, single=True)
BOOK = next(demo())
LIVE_RULES = replace(RULES["MEXC"], step=D(".001"))
EXIT = replace(CFG, exit_confirmed=True, exit_qty=D(10), exit_price=D(".54"), exit_loss=D(1))


def sell(at):
    return LiveTrade("MEXC", "sell", D(".5397"), D(15), at, at)


class LiveEngine(unittest.TestCase):
    def setUp(self):
        self.addCleanup(use_live_rules, {})
        use_live_rules({"MEXC": LIVE_RULES})

    def start(self, book=BOOK, config=CFG, store=None):
        e = Engine(config, store, events=[book])
        self.assertIsNone(e.tape.next)
        e.start()
        return e

    def pause_and_settle(self, e, book=BOOK):
        e.command("pause")
        e.live_tick(EPOCH + 1000, replace(book, at=EPOCH + 1000))
        e.live_tick(EPOCH + 2350)
        self.assertFalse(e.broker.active or e.ledgers["MEXC"].reserves)

    def test_requires_explicit_valid_source_snapshot_and_current_rules(self):
        for change in (
            {"single": False},
            {"venue": "NonKYC"},
            {"replay": "bad"},
            {"template": "Cross-venue lab"},
        ):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "Live paper"):
                Engine(replace(CFG, **change), events=[BOOK])
        for events in (None, [], [sell(EPOCH)], [BOOK, BOOK], [replace(BOOK, healthy=False)]):
            with self.assertRaises(ValueError):
                Engine(CFG, events=events)
        with self.assertRaises(ValueError):
            use_live_rules({"MEXC": replace(LIVE_RULES, tick=D(0))})
        with ThreadPoolExecutor(1) as pool:
            self.assertEqual(pool.submit(lambda: RULES["MEXC"].step).result(), D(".01"))
        self.assertEqual(RULES["MEXC"], LIVE_RULES)
        use_live_rules({})
        with self.assertRaisesRegex(ValueError, "symbol rules"):
            self.start()
        with self.assertRaises(ValueError):
            Engine(preset("Observe")).live_tick(EPOCH, BOOK)

    def test_quiet_stream_snapshot_confirms_only_unchanged_depth(self):
        snapshot = FIXTURES["MEXC"]["depth"]
        for difference in ({"bids": [["0.53", "25"]]}, {"asks": [["0.59", "30"]]}):
            feed = Mexc(allow_snapshot=True)
            first = feed.ingest(snapshot, EPOCH)
            self.assertEqual(feed.ingest(snapshot, EPOCH + 1), replace(first, at=EPOCH + 1))
            with self.assertRaisesRegex(ValueError, "resnapshot"):
                feed.ingest(dict(snapshot, **difference), EPOCH + 2)
            self.assertIsNone(feed.book)

    def test_observe_never_scans_or_submits_and_no_eof_pause(self):
        with patch("firomm.engine.scan", side_effect=AssertionError):
            e = self.start(config=replace(CFG, template="Observe"))
            for n in range(1, 20):
                t = EPOCH + n * 1000
                e.live_tick(t, replace(BOOK, at=t))
        self.assertEqual(e.status, "Running")
        self.assertFalse(e.routes or e.broker.orders)

    def test_paper_fills_follow_arrival_and_cancel_deadlines(self):
        e = self.start()
        self.assertEqual(e.candidates[0].qty, D("4.591"))
        e.live_tick(EPOCH + 149, sell(EPOCH + 149))
        self.assertFalse(e.broker.executions)
        e.live_tick(EPOCH + 150)
        self.assertTrue(all(o.live for o in e.broker.active))
        e.live_tick(e.now, sell(e.now))
        self.assertFalse(e.broker.executions)
        e.live_tick(e.now + 1, sell(e.now + 1))
        self.assertEqual(len(e.broker.executions), 1)
        e.command("pause")
        e.live_tick(e.now + 349)
        self.assertTrue(e.broker.active)
        e.live_tick(e.now + 1)
        self.assertTrue(e.broker.active)
        e.live_tick(EPOCH + 1500, replace(BOOK, at=EPOCH + 1500))
        e.live_tick(EPOCH + 2500)
        self.assertTrue(e.ledgers["MEXC"].reserves)
        e.live_tick(EPOCH + 2501)
        self.assertFalse(e.broker.active)
        e.command("resume")
        self.assertEqual(e.status, "Running")

    def test_trade_does_not_refresh_depth_or_fill_during_silence(self):
        e = self.start()
        e.live_tick(EPOCH + 2000, replace(sell(EPOCH + 2000), price=D(".55")))
        self.assertEqual(e.status, "Running")
        e.live_tick(EPOCH + 2001, sell(EPOCH + 2001))
        self.assertEqual(e.status, "Paused")
        self.assertFalse(e.books["MEXC"].healthy)
        self.assertFalse(e.broker.active or e.ledgers["MEXC"].reserves)
        e.live_tick(EPOCH + 3000, sell(EPOCH + 3000))
        self.assertFalse(e.broker.executions)
        self.assertTrue(e.account.stale)

    def test_disconnect_cancels_pending_exit_and_needs_continuous_warmup(self):
        e = self.start()
        self.pause_and_settle(e)
        e.command("exit", EXIT)
        e.live_tick(e.now + 100, "gap")
        self.assertFalse(e.broker.active)
        e.live_tick(e.now + 1, replace(BOOK, at=e.now + 1))
        e.live_tick(e.now + 2001, replace(BOOK, at=e.now + 2001))
        self.assertFalse(e.broker.executions)
        for _ in range(4):
            t = e.now + 1000
            e.live_tick(t, replace(BOOK, at=t))
        with self.assertRaises(ValueError):
            e.command("resume")
        with self.assertRaises(ValueError):
            e.command("exit", EXIT)
        e.live_tick(e.now + 1000, replace(BOOK, at=e.now + 1000))
        self.assertEqual(e.status, "Paused")
        e.command("resume")
        self.assertEqual(e.status, "Running")
        e.interrupt("missing control heartbeat")
        self.assertFalse(e.books["MEXC"].healthy or e.broker.active)
        with self.assertRaises(ValueError):
            e.command("resume")

    def test_same_version_confirmation_cannot_restore_consumed_depth(self):
        e = self.start()
        self.pause_and_settle(e)
        e.command("exit", EXIT)
        e.live_tick(e.now + 200)
        self.assertEqual(len(e.broker.executions), 1)
        e.live_tick(e.now + 300, replace(BOOK, at=e.now + 300))
        self.assertEqual(e.broker.remaining(e.books["MEXC"]).bids[0][1], BOOK.bids[0][1] - 10)

    def test_unrelated_update_cannot_fund_a_second_exit(self):
        price = BOOK.bids[0][0]
        book = replace(BOOK, bids=((price, D(10)), *BOOK.bids[1:]))
        e = self.start(book)
        self.pause_and_settle(e, book)
        request = replace(EXIT, exit_price=price)
        e.command("exit", request)
        e.live_tick(e.now + 150)
        ask, size = book.asks[0]
        for change, expected in ((0, 10), (4, 14)):
            book = replace(
                book,
                at=e.now + 1,
                seq=book.seq + 1,
                asks=((ask, size + 1), *book.asks[1:]),
                bids=((price, D(10 + change)), *book.bids[1:]),
            )
            e.live_tick(book.at, book)
            e.command("exit", replace(request, exit_qty=D(20)))
            e.live_tick(e.now + 150)
            self.assertEqual(e.ledgers["MEXC"].exit_used, expected)
            self.assertEqual(e.broker.remaining(book).bids[0], book.bids[1])

    def test_live_deductions_follow_the_consumed_ask_until_removed_or_absorbed(self):
        e = self.start(config=replace(CFG, ordinary=True))
        price, qty = e.candidates[0].price, e.candidates[0].qty
        # Move the best ask to the resting limit at arrival.
        bid = price - LIVE_RULES.tick
        book = replace(
            BOOK,
            at=e.now + 150,
            seq=BOOK.seq + 1,
            bids=((bid, D(1000)),),
            asks=((price, D(100)), (price + LIVE_RULES.tick, D(900))),
        )
        e.live_tick(book.at, book)
        self.assertEqual(e.broker.executions[0]["qty"], qty)
        for size, expected in ((100, 100 - qty), (98, 100 - qty), (101, 103 - qty), (95, 95)):
            book = replace(
                book,
                at=e.now + 1,
                seq=book.seq + 1,
                asks=((price, D(size)), *book.asks[1:]),
            )
            e.live_tick(book.at, book)
            self.assertEqual(e.broker.remaining(book).asks[0], (price, expected))
        self.assertFalse(e.broker.consumed["MEXC"]["buy"])

    def test_restart_and_reconnect_preserve_own_taker_fills_without_raw_depth(self):
        book = replace(BOOK, bids=((D(".5499"), D(10)), *BOOK.bids[1:]), seq=987654321)
        exit_request = replace(EXIT, exit_price=D(".5499"))
        marks = []
        for restart in (False, True):
            with (
                self.subTest(restart=restart),
                TemporaryDirectory() as folder,
                closing(Store(Path(folder))) as store,
            ):
                e = self.start(book, store=store)
                self.pause_and_settle(e, book)
                e.command("exit", exit_request)
                e.live_tick(e.now + 200)
                self.assertEqual(e.ledgers["MEXC"].exit_used, 10)
                state = store.read()
                self.assertFalse(state["books"])
                self.assertEqual(
                    state["consumed"]["MEXC"], {"seq": book.seq, "buy": {}, "sell": {"0.5499": D(10)}}
                )
                if restart:
                    e = Engine.recover(store, state)
                else:
                    e.live_tick(e.now, "disconnect")
                e.live_tick(e.now + 1, replace(book, at=e.now + 1, seq=book.seq - 1))
                self.assertFalse(e.books["MEXC"].healthy)
                for _ in range(7):
                    e.live_tick(e.now + 1000, replace(book, at=e.now + 1000))
                marks.append(e.account.equity)
                self.assertEqual(e.broker.remaining(e.books["MEXC"]).bids[0], book.bids[1])
                e.command("exit", replace(exit_request, exit_qty=D(20)))
                e.live_tick(e.now + 200)
                self.assertEqual(e.ledgers["MEXC"].exit_used, 10)
                removed = replace(book, at=e.now + 1, seq=book.seq + 1, bids=book.bids[1:])
                e.live_tick(removed.at, removed)
                replenished = replace(book, at=e.now + 1, seq=book.seq + 2)
                e.live_tick(replenished.at, replenished)
                self.assertEqual(e.broker.remaining(replenished), replenished)
        self.assertEqual(marks[0], marks[1])

    def test_restart_onto_a_newer_sequence_keeps_the_prior_deduction(self):
        with TemporaryDirectory() as folder, closing(Store(Path(folder))) as store:
            e = self.start(store=store)
            self.pause_and_settle(e)
            e.command("exit", EXIT)
            e.live_tick(e.now + 150)
            e = Engine.recover(store, store.read())
            book = replace(BOOK, at=e.now + 1, seq=BOOK.seq + 5)
            e.live_tick(book.at, book)
            self.assertEqual(e.broker.remaining(book).bids[0][1], BOOK.bids[0][1] - 10)
            state = store.read()
            self.assertFalse(state["books"])
            self.assertEqual(
                state["consumed"]["MEXC"], {"seq": book.seq, "buy": {}, "sell": {"0.5499": D(10)}}
            )

    def test_legacy_exit_without_depth_must_wait_for_a_newer_book_across_restarts(self):
        with TemporaryDirectory() as folder, closing(Store(Path(folder))) as store:
            e = self.start(store=store)
            self.pause_and_settle(e)
            e.command("exit", EXIT)
            e.live_tick(e.now + 200)
            self.assertEqual(e.ledgers["MEXC"].exit_used, 10)
            legacy = store.read()
            legacy.pop("min_live_seq")
            legacy["consumed"] = {}
            e = Engine.recover(store, legacy)
            e.live_tick(e.now + 1, replace(BOOK, at=e.now + 1))
            self.assertFalse(e.books["MEXC"].healthy)
            e = Engine.recover(store, store.read())
            e.live_tick(e.now + 1, replace(BOOK, at=e.now + 1))
            self.assertFalse(e.books["MEXC"].healthy)
            e.live_tick(e.now + 1, replace(BOOK, at=e.now + 1, seq=BOOK.seq + 1))
            self.assertTrue(e.books["MEXC"].healthy)
            self.assertEqual(e.status, "Paused")

    def test_restored_heartbeat_extends_warmup_for_both_controls(self):
        e = self.start()
        self.pause_and_settle(e)
        e.warm_until = e.now + 5000
        self.assertFalse(e.reason)
        with self.assertRaises(ValueError):
            e.command("resume")
        with self.assertRaises(ValueError):
            e.command("exit", EXIT)

    def test_invalid_clock_book_trade_or_changed_rules_disconnects(self):
        for event in (
            replace(BOOK, seq=BOOK.seq - 1),
            replace(BOOK, bids=BOOK.bids[1:]),
            replace(BOOK, healthy=False),
            replace(sell(EPOCH), venue="NonKYC"),
            Trade("MEXC", "sell", D(".5397"), D(15), EPOCH),
            replace(sell(EPOCH), executed_at=EPOCH + 1),
            sell(EPOCH + 5),
            replace(sell(EPOCH), qty=D(".0001")),
        ):
            e = self.start()
            e.live_tick(EPOCH, event)
            self.assertEqual(e.status, "Paused")
            self.assertFalse(e.books["MEXC"].healthy or e.broker.active)
        e = self.start()
        with self.assertRaises(ValueError):
            e.live_tick(EPOCH - 1)
        self.assertEqual(e.status, "Paused")
        e = self.start()
        use_live_rules({})
        e.live_tick(EPOCH + 10)
        self.assertEqual(e.status, "Paused")

    def test_disconnected_stop_acknowledges_latch_without_rebasing(self):
        e = self.start()
        e.account.latch = "Review required"
        peak = e.account.peak
        e.command("stop")
        e.command("review")
        self.assertFalse(e.account.latch)
        self.assertEqual(e.account.peak, peak)
        e.live_tick(EPOCH + 1, replace(BOOK, at=EPOCH + 1))
        self.assertEqual(e.status, "Stopped")
        self.assertFalse(e.books["MEXC"].healthy)

    def test_restart_retains_virtual_account_and_history_without_feed_storage(self):
        bids = (*BOOK.bids, (D(".5445"), D("76543.21")))
        book = replace(BOOK, bids=bids, seq=987654321)
        with TemporaryDirectory() as folder, closing(Store(Path(folder))) as store:
            e = self.start(book, store=store)
            e.live_tick(
                EPOCH + 200, replace(sell(EPOCH + 200), side="buy", price=D(".5796"), qty=D("456.78"))
            )
            self.assertEqual(e.broker.active[0].ahead, D("76543.21"))
            state = store.read()
            self.assertFalse(state["books"] or state["consumed"] or state["last_trade"])
            self.assertEqual(state["shocks"]["MEXC"]["samples"], [])
            self.assertEqual(state["orders"][e.broker.active[0].id]["ahead"], 0)
            journal = list(store.db.execute("SELECT kind, data FROM journal"))
            self.assertNotIn("input", dict(journal))
            for marker in ("987654321", "76543.21", "0.5796", "456.78"):
                self.assertNotIn(marker, dumps([state, journal]))
            use_live_rules({})
            with patch("firomm.venues.demo", side_effect=AssertionError):
                recovered = Engine.recover(store, state)
            self.assertEqual(recovered.status, "Paused")
            self.assertEqual(recovered.live_rules, LIVE_RULES)
            self.assertEqual(RULES["MEXC"], LIVE_RULES)
            self.assertEqual(recovered.ledgers["MEXC"].firo, e.ledgers["MEXC"].firo)
            self.assertEqual(recovered.account.equity, e.account.equity)
            self.assertEqual(recovered.broker.executions, e.broker.executions)
            self.assertFalse(recovered.broker.active or recovered.ledgers["MEXC"].reserves)
            self.assertFalse(recovered.books["MEXC"].healthy)
            self.assertIsNone(recovered.tape.next)
            with self.assertRaises(ValueError):
                recovered.command("resume")
            recovered.live_tick(EPOCH + 86_400_000, "untrusted-disconnect-message")
            self.assertNotIn("untrusted-disconnect-message", dumps(store.read()))
