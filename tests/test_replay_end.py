"""Only an exhausted, clean and fully settled replay can retire automatically."""

import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from firomm.broker import Latency
from firomm.engine import Engine
from firomm.model import EPOCH, Quote, Trade, preset
from firomm.store import Store
from firomm.venues import demo, record


class ReplayEndTests(unittest.TestCase):
    def setUp(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        self.store = self.enterContext(closing(Store(profile)))
        self.path = profile / "replay.jsonl"
        record(self.path, islice(demo(), 6), permitted=True)

    def start(self, template="Observe", **kwargs):
        cfg = replace(preset(template), replay=str(self.path))
        engine = Engine(cfg, self.store, **kwargs)
        self.addCleanup(engine.tape.close)
        engine.start()
        return engine

    def recover(self):
        engine = Engine.recover(self.store, self.store.read())
        self.addCleanup(engine.tape.close)
        return engine

    def test_v1_recordings_exclude_live_book_expiry(self):
        self.assertNotIn(b'"expires_at"', self.path.read_bytes())
        live = replace(next(demo()), expires_at=EPOCH + 1000)
        with self.assertRaisesRegex(ValueError, "Live snapshots"):
            record(self.path.with_name("live.jsonl"), [live], permitted=True)

    def check_archive(self, engine, outcome):
        keys = ("count", "digest", "recording_hash", "replay_outcome", "now")
        before = self.store.read()
        self.assertEqual(before["replay_outcome"], outcome)
        self.assertTrue(before["count"] and before["recording_hash"])
        self.assertIsNone(engine.tape.next)
        self.path.unlink()
        for _ in range(2):
            engine = self.recover()
            self.assertEqual(engine.status, "Stopped")
            self.assertEqual(engine.tape.outcome, outcome)
            self.assertEqual(engine.tape.preview_digest, (before["recording_hash"], before["digest"]))
            self.assertEqual(engine.tape.count, before["count"])
            after = self.store.read()
            self.assertEqual([before[k] for k in keys], [after[k] for k in keys])
        return engine

    def test_automatic_stop_survives_restart_without_recording(self):
        engine = self.start()
        engine.command("pause")
        engine.advance(EPOCH + 5000)
        self.assertEqual((engine.status, engine.now), ("Stopped", EPOCH + 1000))
        self.assertEqual(self.store.read()["control"], "Stopped")
        restored = self.check_archive(engine, "End of recording")
        with self.assertRaises(ValueError):
            restored.command("resume")

    def test_manual_stop_closes_source_only_after_reconciliation(self):
        engine = self.start("Protected range")
        engine.command("stop")
        self.assertEqual(engine.status, "Stopping")
        self.assertIsNotNone(engine.tape.next)
        engine.advance(EPOCH + 5000)
        self.assertEqual((engine.status, engine.now), ("Stopped", EPOCH + 350))
        self.assertEqual(engine.tape.count, 3)
        self.check_archive(engine, "Replay stopped before the end.")

    def test_manual_stop_preserves_replay_failure(self):
        self.path.write_bytes(self.path.read_bytes() + b"{}\n")
        engine = self.start()
        engine.advance(EPOCH + 5000)
        self.assertIn("Invalid local recording", engine.tape.error)
        engine.command("stop")
        restored = self.check_archive(engine, engine.tape.error)
        self.assertEqual(restored.tape.error, engine.tape.error)

    def test_opening_limit_includes_the_entire_successful_timestamp(self):
        books = list(islice(demo(), 3))
        trade = Trade("MEXC", "sell", D(".54"), D(5), EPOCH)
        with patch("firomm.engine._EVENT_LIMIT", 4):
            with closing(Engine(preset("Observe"), events=books + [trade]).tape) as tape:
                self.assertEqual(tape.count, 4)
            with self.assertRaisesRegex(ValueError, "one millisecond"):
                Engine(preset("Observe"), self.store, events=books + [trade] * 2)
            earlier = replace(trade, at=EPOCH - 1)
            with self.assertRaisesRegex(ValueError, "first 4 events"):
                Engine(preset("Observe"), self.store, events=[earlier] * 2 + books)
        self.assertIsNone(self.store.read())

    def test_oversized_replay_group_keeps_only_complete_timestamps_across_restart(self):
        trade = Trade("MEXC", "sell", D(".54"), D(100), EPOCH + 1000)
        self.path.unlink()
        record(
            self.path,
            list(islice(demo(), 3)) + [trade] * 4 + [replace(trade, at=EPOCH + 2000)] * 5,
            permitted=True,
        )
        with patch("firomm.engine._EVENT_LIMIT", 4):
            engine = self.start("Protected range")
            engine.advance(EPOCH + 5000)
            self.assertIn("one millisecond", engine.tape.error)
            self.assertEqual((engine.status, engine.tape.count), ("Paused", 7))
            self.assertEqual(engine.last_trade, {"MEXC": EPOCH + 1000})
            self.assertFalse(engine.broker.active)
            self.assertEqual(
                self.store.db.execute("SELECT COUNT(*) FROM journal WHERE kind='input'").fetchone()[0],
                7,
            )
            restored = self.recover()
            self.assertEqual(restored.tape.error, engine.tape.error)
            self.assertEqual(restored.tape.preview_digest, engine.tape.preview_digest)
            restored.command("stop")
            self.check_archive(restored, engine.tape.error)

    def test_recovery_streams_old_groups_but_limits_unconsumed_events(self):
        trade = Trade("MEXC", "sell", D(".54"), D(5), EPOCH + 1000)
        self.path.unlink()
        record(
            self.path,
            list(islice(demo(), 3))
            + [trade] * 5
            + [replace(trade, at=EPOCH + 2000)]
            + [replace(trade, at=EPOCH + 3000)] * 5,
            permitted=True,
        )
        engine = self.start()
        engine.advance(EPOCH + 1000)
        self.assertEqual((engine.status, engine.tape.count), ("Running", 8))
        engine.tape.close()
        with patch("firomm.engine._EVENT_LIMIT", 4):
            restored = self.recover()
            self.assertEqual((restored.status, restored.tape.count), ("Paused", 8))
            self.assertEqual(restored.tape.preview_digest, engine.tape.preview_digest)
            restored.advance(EPOCH + 5000)
            self.assertEqual(restored.tape.count, 9)
            self.assertEqual(restored.last_trade, {"MEXC": EPOCH + 2000})
            self.assertIn("one millisecond", restored.tape.error)

    def test_eof_waits_for_unknown_orders_even_across_restart(self):
        engine = self.start("Protected range", latency=Latency(cancel=4000))
        engine.advance(EPOCH + 3100)
        self.assertEqual(engine.status, "Paused")
        self.assertEqual([o.state for o in engine.broker.active], ["unknown", "unknown"])
        self.assertEqual(len(engine.ledgers["MEXC"].reserves), 2)
        original = self.path.read_bytes()
        self.path.write_bytes(original + b"{}\n")
        with self.assertRaisesRegex(ValueError, "Recording changed"):
            self.recover()
        self.path.write_bytes(original)
        restored = self.recover()
        self.assertEqual(restored.status, "Paused")
        restored.advance(EPOCH + 6000)
        self.assertEqual((restored.status, restored.now), ("Stopped", EPOCH + 5000))
        self.assertFalse(restored.broker.active or restored.ledgers["MEXC"].reserves)

    def test_manual_lock_is_never_released_or_hidden_by_automatic_stop(self):
        engine = self.start()
        quote = Quote("MEXC", "buy", D(".54"), D(5), strategy="manual")
        [order] = engine.broker.submit([quote], engine.config, engine.ledgers, engine.books, engine.now)
        engine.advance(EPOCH + 5000)
        self.assertEqual(engine.status, "Paused")
        self.assertIn(order.id, engine.ledgers["MEXC"].reserves)
        self.assertTrue(order.active)

    def test_legacy_end_before_final_cancel_does_not_require_source(self):
        engine = self.start("Protected range")
        engine.advance(EPOCH + 5000)
        self.assertEqual(engine.now, EPOCH + 1350)
        # Earlier versions persisted Paused even after every cancel settled.
        legacy = dict(self.store.read(), control="Paused")
        legacy.pop("replay_outcome")
        self.path.unlink()
        for changed in (False, True):
            with self.subTest(changed=changed):
                if changed:
                    record(self.path, islice(demo(), 12), permitted=True)
                self.store.commit(legacy, [])
                restored = self.recover()
                self.assertEqual(restored.status, "Stopped")
                self.assertEqual(restored.now, engine.now)
                self.assertIsNone(restored.tape.next)

    def test_earlier_session_end_cannot_retire_an_interrupted_replay(self):
        self.start().advance(EPOCH + 1000)
        engine = self.start(session=2)
        engine.command("pause")
        engine.tape.close()
        self.path.write_bytes(self.path.read_bytes() + b"{}\n")
        with self.assertRaisesRegex(ValueError, "Recording changed"):
            self.recover()

    def test_legacy_end_requires_matching_checkpoint_or_verified_input(self):
        self.start().advance(EPOCH + 1000)
        legacy = dict(self.store.read(), control="Paused")
        legacy.pop("replay_outcome")
        self.path.unlink()
        for field, value in (("count", 3), ("digest", "0" * 64)):
            with self.subTest(field=field), self.assertRaises(FileNotFoundError):
                Engine.recover(self.store, dict(legacy, **{field: value}))
        # Earlier releases didn't log an end event if already paused.
        self.store.db.execute("DELETE FROM journal WHERE kind='end'")
        self.store.commit(legacy, [])
        with self.assertRaises(FileNotFoundError):
            self.recover()
        record(self.path, islice(demo(), 6), permitted=True)
        self.assertEqual(self.recover().status, "Stopped")

    def loss_replay(self, *, recover_price=False):
        self.path.unlink()
        opening = list(islice(demo(), 3))
        crash = [
            replace(
                b,
                bids=tuple((p - D(".10"), q) for p, q in b.bids),
                asks=tuple((p - D(".10"), q) for p, q in b.asks),
                seq=b.seq + 1,
                at=b.at + 1000,
            )
            for b in opening
        ]
        events = opening + crash
        if recover_price:
            events.append(
                replace(
                    opening[0], seq=opening[0].seq + 2, at=EPOCH + 1100, healthy=False, reason="gap"
                )
            )
            events.extend(replace(b, seq=b.seq + 3, at=b.at + 2000) for b in opening)
        record(self.path, events, permitted=True)
        engine = self.start()
        engine.advance(EPOCH + 1000)
        return engine

    def test_terminal_loss_remains_latched_after_restart(self):
        engine = self.loss_replay()
        self.assertEqual(engine.status, "Stopped")
        self.assertTrue(engine.account.latch)
        self.path.unlink()
        restored = self.recover()
        self.assertEqual(restored.account.latch, engine.account.latch)
        restored.command("review")
        self.assertFalse(restored.account.latch)
        self.assertEqual(restored.status, "Stopped")

    def test_stopping_a_latched_replay_freezes_the_mark_and_cursor(self):
        engine = self.loss_replay(recover_price=True)
        self.assertEqual(engine.status, "Hard stop")
        equity = engine.account.equity
        engine.command("stop")
        engine.advance(EPOCH + 5000)
        self.assertEqual((engine.now, engine.tape.count), (EPOCH + 1000, 6))
        self.assertEqual(engine.account.equity, equity)
        restored = self.check_archive(engine, "Replay stopped before the end.")
        self.assertTrue(restored.account.latch)
        restored.command("review")
        self.assertEqual(restored.account.opening, equity)

    def test_stopped_unpriced_loss_can_be_archived_without_waiting_for_future_data(self):
        engine = self.loss_replay(recover_price=True)
        engine.advance(EPOCH + 1100)
        self.assertTrue(engine.account.stale and engine.account.latch)
        opening = engine.account.opening
        engine.command("emergency")
        engine.command("review")
        self.assertFalse(engine.account.latch)
        self.assertEqual(engine.account.opening, opening)
        restored = self.check_archive(engine, "Replay stopped before the end.")
        self.assertFalse(restored.account.latch)
        self.assertEqual(restored.now, EPOCH + 1100)

    def test_broken_tail_cannot_retire_a_paused_checkpoint(self):
        self.path.write_bytes(self.path.read_bytes() + b"{}\n")
        engine = self.start()
        engine.advance(EPOCH + 2000)
        self.assertEqual(engine.status, "Paused")
        self.assertTrue(engine.tape.error)
        self.assertEqual(self.recover().status, "Paused")
        self.path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.recover()
