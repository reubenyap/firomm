"""A paper desk failure must not strand a real order, and never weakens the single-writer rule."""

import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Timer
from time import monotonic, perf_counter, sleep
from unittest.mock import Mock, call, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from firomm import store as store_module
from firomm import worker as worker_module
from firomm.engine import Engine
from firomm.execution import Fill, Report, Ticket, TradingError, new_id, pending, reserve
from firomm.key_dialog import KeyDialog
from firomm.model import EPOCH, Command, Config, View, preset
from firomm.reads import ReadError
from firomm.store import Store, writer_lock
from firomm.trade_dialog import TradeDialog
from firomm.trade_history import TradeHistory
from firomm.ui import STYLE, Window
from firomm.venues import demo, record
from firomm.worker import Worker
from tests import borrow
from tests import test_trade_dialog as fixtures

REFUSAL = (
    "Paper desk unavailable. Only recovery works now. "
    "To trade again, repair the paper profile and restart FiroMM."
)
BUSY = "Profile busy"
BUSY_TEXT = "Profile busy. Close the other desk first."
NOT_WRITABLE = (
    "Profile not writable. Free disk space or check the folder's permissions, then restart FiroMM."
)

# A second desk in its own process. It takes the lock of the profile it is told and keeps it
# until it is told to let go.
RACER = """
import sys
from pathlib import Path

from firomm.store import writer_lock

for line in sys.stdin:
    try:
        lock = writer_lock(Path(sys.argv[1]) / line.strip())
    except RuntimeError as exc:
        print("refused:", exc, flush=True)
        continue
    print("held", flush=True)
    sys.stdin.readline()
    lock.close()
    print("released", flush=True)
"""


def unreadable_checkpoint(profile):
    with closing(Store(profile)) as store, store.db:
        store.db.execute("INSERT OR REPLACE INTO checkpoint VALUES(1,'unreadable')")


def newer_database(profile):
    with closing(Store(profile)) as store:
        store.db.execute("PRAGMA user_version=3")


def not_a_database(profile):
    path = profile / "desk.sqlite"
    path.write_bytes(b"not a database" * 300)
    path.chmod(0o600)


def removed_recording(profile):
    """A replay paused by closing the window, whose recording has since gone."""
    tape = profile / "tape.jsonl"
    record(tape, islice(demo(), 25), permitted=True)
    with closing(Store(profile)) as store:
        engine = Engine(replace(preset("Protected range"), replay=str(tape)), store)
        engine.start()
        engine.advance(EPOCH + 1900)
        engine.command("pause")
        engine.tape.close()
    tape.unlink()


def first_view(worker, status=None):
    until = monotonic() + 5
    while monotonic() < until:
        view = worker.poll()
        if view is not None and status in (None, view.status):
            return view
        sleep(0.01)
    raise AssertionError("The paper worker published nothing.")


def flag_at_error_view(worker):
    """Note the worker's flag at the moment it hands an Error view to the window."""
    seen, publish = [], worker.publish

    def note(view):
        if view.status == "Error":
            seen.append(worker.profile_held.is_set())
        publish(view)

    worker.publish = note
    return seen


class Watched:
    """A real connection that tells the test what is about to be called on it."""

    def __init__(self, real, about_to):
        self.real, self.about_to = real, about_to

    def execute(self, sql):
        self.about_to(sql)
        return self.real.execute(sql)

    def commit(self):
        self.about_to("commit")
        self.real.commit()

    def rollback(self):
        self.about_to("rollback")
        self.real.rollback()

    def close(self):
        self.about_to("close")
        self.real.close()


class WriterLockTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))

    def assert_held(self):
        with self.assertRaisesRegex(RuntimeError, BUSY):
            writer_lock(self.profile)

    def watching(self, about_to):
        """Tell `about_to` each call that writer_lock makes on its connection, before it runs."""
        connect = store_module._connect
        return patch.object(
            store_module,
            "_connect",
            lambda path, **options: Watched(connect(path, **options), about_to),
        )

    def old_lock(self):
        """Take the lock as the versions before this one do. They never write to the file."""
        lock = sqlite3.connect(self.profile / "writer.lock", timeout=0)
        self.addCleanup(lock.close)
        lock.execute("BEGIN IMMEDIATE")
        return lock

    def racer(self):
        """Start a second desk in its own process. Leaving the test closes its pipes and ends it."""
        return self.enterContext(
            subprocess.Popen(
                [sys.executable, "-c", RACER, str(self.profile)],
                cwd=Path(store_module.__file__).resolve().parents[1],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        )

    def ask(self, racer, line):
        racer.stdin.write(line + "\n")
        return racer.stdout.readline().strip()

    def test_store_never_releases_a_lock_it_was_given(self):
        newer_database(self.profile)
        with closing(writer_lock(self.profile)) as lock:
            with self.assertRaisesRegex(RuntimeError, "newer"):
                Store(self.profile, lock)
            self.assert_held()
            lock.execute("SELECT 1")
        # A store that took the lock itself still gives it back when it cannot open.
        with self.assertRaisesRegex(RuntimeError, "newer"):
            Store(self.profile)
        writer_lock(self.profile).close()

    def test_store_with_a_callers_lock_closes_only_its_database(self):
        with closing(writer_lock(self.profile)) as lock:
            store = Store(self.profile, lock)
            self.assertIs(store.lock, lock)
            self.assertIsNone(store.read())
            store.close()
            self.assert_held()
        with closing(Store(self.profile)) as store:
            self.assert_held()
        writer_lock(self.profile).close()

    def test_worker_keeps_the_lock_after_any_failure_behind_it(self):
        for damage in (unreadable_checkpoint, newer_database, not_a_database, removed_recording):
            with self.subTest(damage=damage.__name__):
                self.profile = Path(self.enterContext(TemporaryDirectory()))
                damage(self.profile)
                worker = Worker(self.profile)
                flags = flag_at_error_view(worker)
                worker.start()
                try:
                    view = first_view(worker)
                    self.assertEqual(view.status, "Error")
                    self.assertIn("Engine halted", view.message)
                    self.assertTrue(worker.failed.is_set() and worker.profile_held.is_set())
                    # The window stops polling at an Error view. It must find the flag set.
                    self.assertEqual(flags, [True])
                    self.assert_held()
                finally:
                    worker.close()
                # The flag never outlives the lock.
                self.assertFalse(worker.profile_held.is_set())
                writer_lock(self.profile).close()

    def test_worker_keeps_the_lock_after_a_later_engine_failure(self):
        worker = Worker(self.profile)
        flags = flag_at_error_view(worker)
        worker.start()
        try:
            self.assertEqual(first_view(worker).status, "Ready")
            self.assertFalse(worker.profile_held.is_set())
            with patch.object(worker, "handle", side_effect=RuntimeError("disk error")):
                worker.send(Command("pause"))
                self.assertTrue(worker.failed.wait(3))
            self.assertIn("disk error", first_view(worker, "Error").message)
            self.assertEqual(flags, [True])
            self.assertTrue(worker.profile_held.is_set())
            self.assert_held()
        finally:
            worker.close()
        self.assertFalse(worker.profile_held.is_set())
        writer_lock(self.profile).close()

    def test_worker_that_cannot_lock_the_profile_never_claims_it(self):
        with closing(Store(self.profile)):
            worker = Worker(self.profile)
            flags = flag_at_error_view(worker)
            worker.start()
            try:
                view = first_view(worker)
                self.assertEqual(view.status, "Error")
                self.assertIn(BUSY, view.message)
                self.assertTrue(worker.failed.is_set())
                self.assertFalse(worker.profile_held.is_set())
                self.assertEqual(flags, [False])
            finally:
                worker.close()
            self.assertFalse(worker.profile_held.is_set())

    def test_worker_clears_its_flag_before_it_releases_the_lock(self):
        newer_database(self.profile)
        worker, calls = Worker(self.profile), []

        def locked(profile):
            return Watched(
                writer_lock(profile), lambda name: calls.append((name, worker.profile_held.is_set()))
            )

        with patch.object(worker_module, "writer_lock", locked):
            worker.start()
            try:
                self.assertEqual(first_view(worker).status, "Error")
                self.assertTrue(worker.profile_held.is_set())
                self.assertEqual(calls, [])
            finally:
                worker.close()
        # The window may use the profile for as long as the flag is set. The flag goes first.
        self.assertEqual(calls, [("close", False)])
        writer_lock(self.profile).close()

    def test_store_that_fails_with_a_staging_copy_tidies_up_behind_a_callers_lock(self):
        # A version 1 paper database without its journal table opens, is copied and then fails.
        with closing(sqlite3.connect(self.profile / "desk.sqlite")) as db:
            db.execute("CREATE TABLE other(x)")
            db.execute("PRAGMA user_version=1")
        staging = self.profile / ".firomm-recovery.tmp"
        closed, close = [], Store.close

        def tidy(store):
            closed.append((store, staging.exists()))
            close(store)

        with closing(writer_lock(self.profile)) as lock, patch.object(Store, "close", tidy):
            with self.assertRaisesRegex(sqlite3.OperationalError, "journal"):
                Store(self.profile, lock)
            # It gave up once, at a moment when its copy was staged.
            self.assertEqual([staged for _, staged in closed], [True])
            store = closed[0][0]
            self.assertFalse(staging.exists())
            with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
                store.db.execute("SELECT 1")
            # The profile is still the caller's.
            lock.execute("SELECT 1")
            self.assert_held()
        self.assertEqual(sorted(p.name for p in self.profile.iterdir()), ["desk.sqlite", "writer.lock"])

    def test_second_lock_is_refused_as_busy_until_the_first_is_closed(self):
        # The first lock of a new profile writes the one page. The second finds it there.
        for state in ("new lock file", "lock file with its page"):
            with self.subTest(state=state):
                with closing(writer_lock(self.profile)):
                    with self.assertRaises(RuntimeError) as refused:
                        writer_lock(self.profile)
                    self.assertEqual(str(refused.exception), BUSY_TEXT)
                    self.assertEqual(refused.exception.__cause__.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                writer_lock(self.profile).close()

    def test_write_failure_is_not_blamed_on_another_desk(self):
        full = sqlite3.OperationalError("database or disk is full")
        full.sqlite_errorcode = sqlite3.SQLITE_FULL

        def fail(name):
            if name == "BEGIN IMMEDIATE":
                raise full

        with self.watching(fail), self.assertRaises(RuntimeError) as refused:
            writer_lock(self.profile)
        self.assertEqual(str(refused.exception), NOT_WRITABLE)
        self.assertNotIn("Close the other desk", str(refused.exception))
        self.assertIs(refused.exception.__cause__, full)
        # The failed attempt holds nothing.
        writer_lock(self.profile).close()

    def test_lock_is_held_the_old_way_when_the_one_time_page_cannot_be_written(self):
        full = sqlite3.OperationalError("database or disk is full")
        full.sqlite_errorcode = sqlite3.SQLITE_FULL
        lock_file = self.profile / "writer.lock"
        # There is room for the lock's journal but not for the page, or not for saving it.
        for step in ("PRAGMA user_version=1", "commit"):
            with self.subTest(step=step):
                calls = []

                def fail(name, step=step, calls=calls):
                    calls.append(name)
                    if name == step:
                        raise full

                with self.watching(fail), closing(writer_lock(self.profile)):
                    # The profile is ours, exactly as every earlier version held it.
                    self.assertEqual(calls[-2:], ["rollback", "BEGIN IMMEDIATE"])
                    self.assertEqual(lock_file.stat().st_size, 0)
                    self.assert_held()
                    with self.assertRaises(sqlite3.OperationalError):
                        self.old_lock()
        # The next lock that has room writes the page.
        with closing(writer_lock(self.profile)):
            self.assertTrue(lock_file.stat().st_size)
            self.assertFalse((self.profile / "writer.lock-journal").exists())

    def test_lock_file_that_may_not_be_written_is_refused_because_it_would_lock_nobody_out(self):
        lock_file = self.profile / "writer.lock"
        for state in ("empty", "with its page"):
            with self.subTest(state=state):
                if state == "with its page":
                    writer_lock(self.profile).close()
                    self.assertTrue(lock_file.stat().st_size)
                else:
                    lock_file.touch()
                lock_file.chmod(0o400)
                self.addCleanup(lock_file.chmod, 0o600)
                if os.access(lock_file, os.W_OK):
                    self.skipTest("This account may write a read-only file.")
                # SQLite would open it read-only and let every desk take the lock at once.
                for _ in range(2):
                    with self.assertRaises(RuntimeError) as refused:
                        writer_lock(self.profile)
                    self.assertEqual(str(refused.exception), NOT_WRITABLE)
                lock_file.chmod(0o600)
                with closing(writer_lock(self.profile)):
                    self.assert_held()

    def test_every_kind_of_busy_counts_as_another_desk(self):
        # SQLite reports an extended code. Only its low byte says that the file is locked.
        busy = sqlite3.OperationalError("database is locked")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY | 1 << 8

        def fail(name):
            if name == "BEGIN IMMEDIATE":
                raise busy

        with self.watching(fail), self.assertRaises(RuntimeError) as refused:
            writer_lock(self.profile)
        self.assertEqual(str(refused.exception), BUSY_TEXT)

    def test_worker_that_cannot_write_the_lock_file_says_so_and_never_claims_the_profile(self):
        full = sqlite3.OperationalError("database or disk is full")
        full.sqlite_errorcode = sqlite3.SQLITE_FULL

        def fail(name):
            if name == "BEGIN IMMEDIATE":
                raise full

        worker = Worker(self.profile)
        flags = flag_at_error_view(worker)
        with self.watching(fail):
            worker.start()
            try:
                view = first_view(worker)
                self.assertEqual(
                    (view.status, view.message), ("Error", "Engine halted. " + NOT_WRITABLE)
                )
                self.assertTrue(worker.failed.is_set())
                self.assertFalse(worker.profile_held.is_set())
                self.assertEqual(flags, [False])
            finally:
                worker.close()
        writer_lock(self.profile).close()

    def test_lock_file_with_a_page_is_locked_without_a_journal(self):
        lock_file, journal = self.profile / "writer.lock", self.profile / "writer.lock-journal"
        writer_lock(self.profile).close()
        page = lock_file.read_bytes()
        self.assertTrue(page)
        with closing(writer_lock(self.profile)):
            self.assertFalse(journal.exists())
            self.assert_held()
            self.assertFalse(journal.exists())
        # Nothing is written again.
        self.assertEqual(lock_file.read_bytes(), page)

    @unittest.skipUnless(os.name == "posix" and os.geteuid(), "POSIX folder permissions, not as root")
    def test_lock_file_with_a_page_is_taken_where_no_file_can_be_created(self):
        # A folder that refuses new files stands in for a full disk: no journal can be created.
        self.old_lock().close()
        self.addCleanup(self.profile.chmod, 0o700)
        self.profile.chmod(0o500)
        with self.assertRaises(RuntimeError) as refused:
            writer_lock(self.profile)
        self.assertEqual(str(refused.exception), NOT_WRITABLE)
        # One start with room is enough.
        self.profile.chmod(0o700)
        writer_lock(self.profile).close()
        self.profile.chmod(0o500)
        with closing(writer_lock(self.profile)):
            self.assert_held()
        self.assertEqual([p.name for p in self.profile.iterdir()], ["writer.lock"])

    def test_empty_lock_file_of_an_older_version_gets_its_page_on_the_first_lock(self):
        lock_file = self.profile / "writer.lock"
        self.old_lock().close()
        self.assertEqual(lock_file.stat().st_size, 0)
        with closing(writer_lock(self.profile)):
            self.assertTrue(lock_file.stat().st_size)
            self.assertFalse((self.profile / "writer.lock-journal").exists())
            self.assert_held()
        writer_lock(self.profile).close()

    def test_older_versions_and_this_one_exclude_each_other_in_both_orders(self):
        for state in ("empty lock file", "lock file with its page"):
            with self.subTest(state=state):
                old = self.old_lock()
                with self.assertRaises(RuntimeError) as refused:
                    writer_lock(self.profile)
                self.assertEqual(str(refused.exception), BUSY_TEXT)
                old.close()
                with closing(writer_lock(self.profile)):
                    with self.assertRaises(sqlite3.OperationalError) as refused:
                        self.old_lock()
                    self.assertEqual(refused.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)

    def test_desk_that_takes_the_lock_during_the_one_time_write_keeps_it(self):
        calls, others = [], []

        def intrude(name):
            # Saving the page releases the lock for an instant, until the second BEGIN.
            calls.append(name)
            if calls.count("BEGIN IMMEDIATE") == 2 and not others:
                others.append(self.old_lock())

        with self.watching(intrude), self.assertRaises(RuntimeError) as refused:
            writer_lock(self.profile)
        self.assertEqual(str(refused.exception), BUSY_TEXT)
        self.assertEqual(
            calls, ["BEGIN IMMEDIATE", "PRAGMA user_version=1", "commit", "BEGIN IMMEDIATE", "close"]
        )
        # The other desk has the profile. The refused attempt holds nothing.
        self.assert_held()
        others[0].close()
        writer_lock(self.profile).close()

    def test_one_time_write_that_meets_a_reader_still_leaves_one_desk_with_the_lock(self):
        # A desk that is being refused reads the lock file for an instant. When that meets the
        # winner's one-time write, the page cannot be saved. The winner must keep the lock.
        reader = sqlite3.connect(self.profile / "writer.lock", timeout=0)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM sqlite_master").fetchall()
        with closing(writer_lock(self.profile)):
            self.assertEqual((self.profile / "writer.lock").stat().st_size, 0)
            reader.close()
            self.assert_held()
        # With the reader gone the next lock gives the file its page.
        with closing(writer_lock(self.profile)):
            self.assertTrue((self.profile / "writer.lock").stat().st_size)

    def test_two_processes_racing_for_a_new_lock_file_never_both_hold_it(self):
        racers = []
        # A process that stops answering must fail this test, not hang the whole run.
        watchdog = Timer(120, lambda: [racer.kill() for racer in racers])
        watchdog.start()
        self.addCleanup(watchdog.join)
        self.addCleanup(watchdog.cancel)
        racers.extend(self.racer() for _ in range(2))
        refused = "refused: " + BUSY_TEXT
        for number in range(200):
            # Each round has a profile of its own, so the lock file is new and gets its page.
            # The second process starts up to half a millisecond late, at another step of the
            # first. Each delay is tried with either process going first.
            name = f"round{number}"
            first, second = racers if number // 10 % 2 else reversed(racers)
            first.stdin.write(name + "\n")
            until = perf_counter() + number % 10 / 20_000
            while perf_counter() < until:
                pass
            second.stdin.write(name + "\n")
            answers = [first.stdout.readline().strip(), second.stdout.readline().strip()]
            self.assertTrue(all(a == "held" or a.startswith("refused: ") for a in answers), answers)
            self.assertLess(answers.count("held"), 2, f"Both processes hold the lock of {name}.")
            if "held" in answers:
                holder, other = (first, second) if answers[0] == "held" else (second, first)
                # The holder has finished taking the lock. The other process still cannot.
                self.assertEqual(self.ask(other, name), refused, name)
            else:
                # The one-time write is best effort, so one of the two always ends up with
                # the lock, also when that write of one met the read of the other.
                self.fail(f"Neither process holds the lock of {name}: {answers}")
            self.assertEqual(self.ask(holder, "let go"), "released", name)


class RecoveryAccessTests(unittest.TestCase):
    def setUp(self):
        self.harness = borrow(self, fixtures.TradeDialogTests)
        self.profile = self.harness.profile

    def ticket(self, venue="NonKYC", side="sell"):
        order = Ticket(venue, side, D(1), D(10), new_id())
        reserve(self.profile, order, self.harness.entries[venue].key)
        return order

    def desk(self):
        """Open the window on this profile, whatever state its paper desk is in."""
        worker = Worker(self.profile)
        w = Window(worker)
        self.addCleanup(worker.close)
        self.addCleanup(self.close_desk, w)
        worker.start()
        w.resize(1024, 768)
        w.show()
        self.harness.wait(lambda: w.view is not None)
        return w

    def started_desk(self):
        """Open the window and note its own calls for attention while it starts: beeps, alerts."""
        with (
            patch.object(QApplication, "beep") as beep,
            patch.object(QApplication, "alert") as alert,
        ):
            w = self.desk()
        return w, beep.call_args_list, alert.call_args_list

    def close_desk(self, w):
        # Finish any recovery action before the fake exchange clients are removed.
        if w.real_dialog and w.real_dialog.control:
            self.harness.close_dialog(w.real_dialog)
        w.close()

    def page(self, venue, failed, *, recovery_only=False):
        """The Real page on its own, with a worker failure flag this test controls."""
        d = TradeDialog(None, self.profile, venue, failed, recovery_only=recovery_only)
        d.setStyleSheet(STYLE)
        self.addCleanup(self.harness.close_dialog, d)
        d.show()
        self.harness.app.processEvents()
        return d

    def failed_desk_dialog(self, venue, *, recovery_only=True):
        """The Real page as it is after the paper worker has failed."""
        failed = Event()
        failed.set()
        return self.page(venue, failed, recovery_only=recovery_only)

    def fail_paper_desk(self, w):
        with patch.object(w.worker, "handle", side_effect=RuntimeError("disk error")):
            w.worker.send(Command("pause"))
            self.assertTrue(w.worker.failed.wait(3))

    def assert_held(self):
        with self.assertRaisesRegex(RuntimeError, BUSY):
            Store(self.profile)

    def assert_no_requests(self):
        for factory in self.harness.clients.values():
            factory.assert_not_called()

    def test_unreadable_paper_checkpoint_still_resolves_a_live_order(self):
        order = self.ticket()
        unreadable_checkpoint(self.profile)
        w, beeps, alerts = self.started_desk()
        client = self.harness.clients["NonKYC"].return_value
        self.assertEqual(w.view.status, "Error")
        self.assertTrue(w.worker.profile_held.is_set() and w.recovery_only())
        # The paper failure is shown first. Recovery waits for a click.
        self.assertTrue(w.paper_page.isVisible())
        self.assertIsNone(w.real_dialog)
        # No page opens by itself, so the window calls for attention to the order, once.
        self.assertEqual((beeps, alerts), ([call()], [call(w)]))
        self.assertIn("Engine halted", w.notice.text())
        self.assertIn("unresolved real sell order on NonKYC may still be live", w.notice.text())
        self.assertIn("Choose Resolve real orders", w.notice.text())
        # The raw error ends without a full stop. The notice supplies one before its own sentence.
        self.assertRegex(w.notice.text(), r"[.!?] An unresolved real sell order")
        self.assertEqual(w.real.text(), "Resolve real orders")
        self.assertTrue(w.real.isEnabled())
        self.assertFalse(w.keys.isEnabled() or w.emergency.isEnabled() or w.timer.isActive())
        self.assert_no_requests()
        self.assert_held()
        w.real.click()
        d = w.real_dialog
        self.assertTrue(d.isVisible() and d.recovery_only)
        self.assertEqual((d.venue, d.stage.text()), ("NonKYC", "Recovery"))
        self.assertIn("Unresolved sell on NonKYC may still be live", d.status.text())
        for action in (d.query, d.cancel, d.external, d.keys, d.orders):
            self.assertTrue(action.isVisible() and action.isEnabled(), action.text())
        self.assertFalse(d.preview.isVisible() or d.start.isVisible() or d.exchange.isEnabled())
        opened = []

        def look():
            dialog = self.harness.app.activeModalWidget()
            opened.append(isinstance(dialog, KeyDialog) and dialog.venue.currentText())
            if dialog:
                dialog.reject()

        QTimer.singleShot(0, look)
        d.keys.click()
        self.assertEqual(opened, ["NonKYC trading"])
        self.assert_no_requests()
        # Check status finds the order still open. Cancel pending then closes it.
        self.harness.unlock(d, d.query)
        self.harness.wait(lambda: d.control is None)
        client.query.assert_called_once_with(order)
        self.assertEqual(pending(self.profile), order)
        self.assertEqual(d.stage.text(), "Recovery")
        d.cancel.click()
        self.harness.wait(lambda: d.control is None)
        client.cancel.assert_called_once_with(order)
        self.assertIsNone(pending(self.profile))
        # The result stays on screen and says why no new session is offered.
        self.assertIs(w.real_dialog, d)
        self.assertTrue(d.isVisible())
        self.assertEqual(d.status.text(), "All tracked orders are closed.\n" + REFUSAL)
        self.assertEqual(w.real.text(), "Real trading")
        self.assertFalse(w.real.isEnabled())
        # There is no way back to setup in this run.
        self.assertFalse(d.return_button.isVisible())
        d.return_button.click()
        d.return_to_setup()
        self.assertFalse(d.setup.isVisible() or d.preview.isVisible() or d.exchange.isEnabled())
        client.submit.assert_not_called()
        client.preflight.assert_not_called()
        d.close_button.click()
        self.assertIsNone(w.real_dialog)
        self.assertTrue(w.paper_page.isVisible())
        self.assertIn("Check the exchange directly", w.notice.text())
        self.assertNotIn("Resolve real orders", w.notice.text())
        self.assertFalse(w.real.isEnabled())
        # This process stays the profile's only writer until the window has closed.
        self.assert_held()
        w.close()
        w.worker.close()
        writer_lock(self.profile).close()

    def test_database_from_a_newer_version_still_offers_recovery(self):
        order = self.ticket("MEXC", "buy")
        newer_database(self.profile)
        w = self.desk()
        self.assertIn("newer version", w.notice.text())
        self.assertIn("unresolved real buy order on MEXC", w.notice.text())
        self.assertEqual(w.real.text(), "Resolve real orders")
        self.assert_held()
        w.real.click()
        d = w.real_dialog
        self.assertEqual((d.venue, d.stage.text()), ("MEXC", "Recovery"))
        self.harness.unlock(d, d.cancel)
        self.harness.wait(lambda: d.control is None)
        self.harness.clients["MEXC"].return_value.cancel.assert_called_once_with(order)
        self.assertIsNone(pending(self.profile))

    def test_broken_paper_desk_without_an_unresolved_order_keeps_real_trading_disabled(self):
        unreadable_checkpoint(self.profile)
        w, beeps, alerts = self.started_desk()
        self.assertEqual(w.view.status, "Error")
        self.assertTrue(w.journal_ok and w.recovery_only())
        self.assertIsNone(w.unresolved)
        self.assertEqual((beeps, alerts), ([], []))
        self.assertEqual(w.real.text(), "Real trading")
        self.assertFalse(w.real.isEnabled() or w.keys.isEnabled())
        self.assertIn("Check the exchange directly for any open real orders", w.notice.text())
        w.real.click()
        w.real_trading()
        self.assertIsNone(w.real_dialog)
        self.assertTrue(w.paper_page.isVisible())
        self.assert_no_requests()

    def test_profile_busy_keeps_the_full_lock_out(self):
        order = self.ticket()
        with closing(Store(self.profile)), patch("firomm.ui.pending") as journal:
            w, beeps, alerts = self.started_desk()
            self.assertEqual(w.view.status, "Error")
            self.assertFalse(w.worker.profile_held.is_set() or w.recovery_only())
            self.assertEqual((beeps, alerts), ([], []))
            self.assertIn(BUSY, w.notice.text())
            self.assertIn("Check the exchange directly for any open real orders", w.notice.text())
            self.assertNotIn("Resolve real orders", w.notice.text())
            # Another desk owns this profile. Its journal is not even read.
            journal.assert_not_called()
            self.assertFalse(w.journal_ok)
            self.assertIsNone(w.unresolved)
            self.assertEqual(w.real.text(), "Real trading")
            self.assertFalse(w.real.isEnabled() or w.keys.isEnabled())
            w.real.click()
            w.real_trading()
            self.assertIsNone(w.real_dialog)
            self.assertTrue(w.paper_page.isVisible())
            journal.assert_not_called()
        self.assertEqual(pending(self.profile), order)
        self.assert_no_requests()

    @unittest.skipUnless(os.name == "posix" and os.geteuid(), "POSIX folder permissions, not as root")
    def test_start_up_where_no_file_can_be_created_still_offers_recovery(self):
        # A folder that refuses new files stands in for a disk that filled up with an order open.
        order = self.ticket("MEXC", "buy")
        with closing(Store(self.profile)):
            pass  # An earlier start with room. It gave the lock file its page.
        self.addCleanup(self.profile.chmod, 0o700)
        self.profile.chmod(0o500)
        w = self.desk()
        self.assertEqual(w.view.status, "Error")
        self.assertTrue(w.worker.profile_held.is_set() and w.recovery_only())
        self.assertIn("Engine halted", w.notice.text())
        self.assertIn("unresolved real buy order on MEXC may still be live", w.notice.text())
        self.assertEqual(w.real.text(), "Resolve real orders")
        self.assertTrue(w.real.isEnabled())
        w.real.click()
        self.assertTrue(w.real_dialog.recovery_only)
        self.assertEqual((w.real_dialog.venue, w.real_dialog.stage.text()), ("MEXC", "Recovery"))
        self.assertEqual(pending(self.profile), order)
        self.assert_no_requests()

    def test_only_the_workers_own_flag_grants_recovery(self):
        self.ticket()
        halted = View("PAPER", "Error", False, Config(), (), (), "Halted.")
        # A stand-in answers every attribute with something truthy. That is not the flag.
        worker = Mock(profile=self.profile, failed=Event())
        worker.poll.return_value = halted
        w = Window(worker)
        self.addCleanup(w.close)
        with patch("firomm.ui.pending") as journal:
            w.poll()
            journal.assert_not_called()
        self.assertFalse(w.recovery_only() or w.real.isEnabled())
        self.assertIn("Check the exchange directly", w.notice.text())
        held = Event()
        worker = Mock(profile=self.profile, failed=Event(), profile_held=held)
        worker.poll.return_value = halted
        w = Window(worker)
        self.addCleanup(w.close)
        with patch("firomm.ui.pending") as journal:
            w.poll()
            journal.assert_not_called()
        self.assertFalse(w.recovery_only() or w.real.isEnabled())
        # With the flag set, an unreadable journal can be retried from the same button.
        held.set()
        w = Window(worker)
        self.addCleanup(w.close)
        with (
            patch("firomm.ui.pending", side_effect=TradingError),
            patch.object(QApplication, "beep") as beep,
            patch.object(QApplication, "alert") as alert,
        ):
            w.poll()
        # A journal that cannot be read names no order to call attention to.
        self.assertFalse(beep.called or alert.called)
        self.assertTrue(w.recovery_only() and w.real.isEnabled())
        self.assertEqual(w.real.text(), "Check real orders")
        self.assertIsNone(w.real_dialog)
        w.real.click()
        self.assertEqual(w.real.text(), "Resolve real orders")
        self.assertTrue(w.real_dialog.recovery_only)
        self.assertEqual((w.real_dialog.venue, w.real_dialog.stage.text()), ("NonKYC", "Recovery"))
        self.assert_no_requests()

    def running_session(self, w, cancel):
        d = w.real_dialog
        client = self.harness.clients["MEXC"].return_value
        client.cancel.side_effect = cancel
        self.harness.preview(d)
        d.start.click()
        self.harness.wait(lambda: client.submit.called)
        return d, client, client.submit.call_args.args[0]

    def test_paper_failure_during_a_session_keeps_recovery_for_a_live_order(self):
        w = self.harness.open_desk()
        d, client, order = self.running_session(w, ReadError("Exchange unavailable. Retry later."))
        client.cancel_attempted = True
        with patch.object(d, "alert_operator") as alert:
            self.fail_paper_desk(w)
            self.harness.wait(lambda: w.view.status == "Error" and d.control is None)
            alert.assert_called_once_with()
        # The session stopped and asked for the whole retry window. The create was not repeated.
        client.submit.assert_called_once()
        self.assertEqual(client.cancel.call_args_list, [call(order)] * 9)
        self.assertEqual(pending(self.profile), order)
        # The page stays, in Recovery, with the session's final message.
        self.assertIs(w.real_dialog, d)
        self.assertTrue(d.isVisible() and d.recovery_only)
        self.assertEqual(d.stage.text(), "Recovery")
        self.assertEqual(
            d.status.text(),
            "Unresolved buy on MEXC may still be live. "
            "Use Cancel pending or check the exchange directly.\n"
            "Reason: Exchange unavailable. Retry later.\n"
            "Paper desk stopped. Check open orders on the exchange.",
        )
        self.assertIn("Recovery required", d.operation_status.heading.text())
        self.assertTrue(d.cancel.isVisible() and d.query.isVisible())
        self.assertFalse(d.start.isVisible() or d.preview.isVisible())
        self.assert_held()
        # Stopping kept the keys, so cancelling needs no retyping.
        client.cancel.side_effect = None
        d.cancel.click()
        self.harness.wait(lambda: d.control is None)
        self.assertEqual(client.cancel.call_count, 10)
        self.assertIsNone(pending(self.profile))
        # The receipt stays, without an invitation to prepare another session.
        self.assertIs(w.real_dialog, d)
        self.assertEqual(d.stage.text(), "Stopped")
        self.assertEqual(d.status.text(), "All tracked orders are closed.\n" + REFUSAL)
        self.assertEqual(d.dashboard.heading.text(), "Session receipt")
        self.assertFalse(d.return_button.isVisible())
        self.assertIn("Session stopped", d.operation_status.heading.text())
        self.assertEqual(d.operation_status.detail.text(), REFUSAL)
        self.assertTrue(d.operation_status.action.isHidden())
        d.close_button.click()
        self.assertFalse(w.real.isEnabled())
        self.assert_held()
        w.close()
        w.worker.close()
        writer_lock(self.profile).close()

    def test_leaving_recovery_after_a_paper_failure_keeps_the_way_back(self):
        w = self.harness.open_desk()
        d, client, order = self.running_session(w, TimeoutError())
        self.fail_paper_desk(w)
        self.harness.wait(lambda: w.view.status == "Error" and d.control is None)
        self.assertEqual(d.stage.text(), "Recovery")
        d.close_button.click()
        self.assertIsNone(w.real_dialog)
        self.assertTrue(w.paper_page.isVisible())
        self.assertEqual(w.real.text(), "Resolve real orders")
        self.assertTrue(w.real.isEnabled())
        self.assertIn("unresolved real buy order on MEXC", w.notice.text())
        w.real.click()
        again = w.real_dialog
        self.assertTrue(again.recovery_only)
        self.assertEqual(again.stage.text(), "Recovery")
        client.cancel.side_effect = None
        self.harness.unlock(again, again.cancel)
        self.harness.wait(lambda: again.control is None)
        client.cancel.assert_called_with(order)
        self.assertIsNone(pending(self.profile))

    def check_clean_session_keeps_its_receipt(self, *, window_first):
        w = self.harness.open_desk()
        client = self.harness.clients["MEXC"].return_value
        client.cancel.return_value = Report("123", D(1), True, "PARTIALLY_CANCELED", D("0.99"))
        client.fills.return_value = (
            Fill("trade1", EPOCH, D("0.99"), D(1), D("0.99"), D("0.00099"), "USDT", True),
        )
        d, client, order = self.running_session(w, None)
        ended = "Paper desk stopped. Check open orders on the exchange.\n"
        ended += "Session ended. Bought 1 FIRO, sold 0 FIRO."
        # The window's timer brings the Error view and the page's timer the end of the session.
        # Either can fire first. Stop both and make their calls by hand, in the order under test.
        w.timer.stop()
        d.timer.stop()

        def window_hears():
            # The Error view follows the worker's failure flag by a moment. Poll until it is in.
            self.harness.wait(lambda: w.poll() or w.view.status == "Error")

        def page_hears():
            self.harness.wait(lambda: d.receive() or d.control is None)

        with patch.object(d, "alert_operator") as alert:
            self.fail_paper_desk(w)
            if window_first:
                window_hears()
                self.assertTrue(d.recovery_only and d.control is not None)
                self.assertEqual(d.stage.text(), "Stopping")
                page_hears()
                ended += "\n" + REFUSAL
            else:
                page_hears()
                self.assertFalse(d.recovery_only)
                self.assertEqual((d.stage.text(), d.status.text()), ("Stopped", ended))
                self.assertTrue(d.return_button.isVisible())
                window_hears()
                self.assertTrue(d.recovery_only)
                # The receipt was already on screen. It now says why there is no way back.
                ended += "\n" + REFUSAL
            alert.assert_called_once_with()
        client.submit.assert_called_once()
        client.cancel.assert_called_once_with(order)
        self.assertIsNone(pending(self.profile))
        # The page stays, with the receipt and the final message of the session.
        self.assertIs(w.real_dialog, d)
        self.assertTrue(d.isVisible())
        self.assertEqual(d.stage.text(), "Stopped")
        self.assertEqual(d.dashboard.heading.text(), "Session receipt")
        self.assertIn("Bought 1 FIRO at 0.99 USDT on average", d.dashboard.summary.text())
        self.assertEqual(d.status.text(), ended)
        self.assertIn("Session needs review", d.operation_status.heading.text())
        self.assertTrue(d.operation_status.action.isHidden())
        # History lists the session with its order.
        listed = []

        def look(history):
            history.session.setCurrentIndex(1)
            listed.append((history.session.count() - 1, history.orders.rowCount()))
            return 0

        self.assertTrue(d.orders.isVisible() and d.orders.isEnabled())
        with patch.object(TradeHistory, "exec", look):
            d.orders.click()
        self.assertEqual(listed, [(1, 1)])
        # Nothing leads to a new session, a preview or an account read.
        factory = self.harness.clients["MEXC"]
        requests = factory.call_count, len(client.mock_calls)
        self.assertFalse(d.return_button.isVisible() or d.setup.isVisible())
        d.return_button.click()
        d.return_to_setup()
        for action in ("preview", "balances_read", "suggest", "test", "test_order"):
            d.begin(action)
            self.assertIsNone(d.control, action)
        d.start.click()
        d.arm()
        self.assertFalse(d.setup.isVisible() or d.preview.isVisible() or d.exchange.isEnabled())
        self.assertFalse(d.monitoring or d.keys.isVisible())
        self.assertEqual((factory.call_count, len(client.mock_calls)), requests)
        self.assertEqual(w.real.text(), "Real trading")
        self.assertFalse(w.real.isEnabled())
        d.close_button.click()
        self.assertIsNone(w.real_dialog)
        self.assertTrue(w.paper_page.isVisible())
        self.assertFalse(w.real.isEnabled())
        self.assertIn("Check the exchange directly", w.notice.text())
        self.assert_held()

    def test_paper_failure_keeps_the_receipt_of_a_clean_session_when_the_window_hears_first(self):
        self.check_clean_session_keeps_its_receipt(window_first=True)

    def test_paper_failure_keeps_the_receipt_of_a_clean_session_when_the_session_ends_first(self):
        self.check_clean_session_keeps_its_receipt(window_first=False)

    def test_paper_failure_keeps_a_receipt_that_is_already_on_screen(self):
        w = self.harness.open_desk()
        d, _, _ = self.running_session(w, None)
        d.stop.click()
        self.harness.wait(lambda: d.control is None)
        shown = d.status.text()
        self.assertTrue(d.return_button.isVisible())
        self.assertIn("Session stopped", d.operation_status.heading.text())
        self.assertIn("Review the receipt", d.operation_status.detail.text())
        self.fail_paper_desk(w)
        self.harness.wait(lambda: w.view.status == "Error")
        self.assertIs(w.real_dialog, d)
        self.assertTrue(d.isVisible() and d.recovery_only)
        self.assertEqual(d.dashboard.heading.text(), "Session receipt")
        self.assertEqual(d.status.text(), shown)
        # The way back to setup goes, and the status says why.
        self.assertFalse(d.return_button.isVisible())
        self.assertIn("Session stopped", d.operation_status.heading.text())
        self.assertEqual(d.operation_status.detail.text(), REFUSAL)
        self.assertTrue(d.operation_status.action.isHidden())
        d.return_button.click()
        d.return_to_setup()
        self.assertFalse(d.setup.isVisible() or d.preview.isVisible() or d.exchange.isEnabled())
        self.assertTrue(d.orders.isVisible() and d.orders.isEnabled())

    def test_paper_failure_while_recovery_waits_keeps_the_page_open(self):
        order = self.ticket("MEXC", "buy")
        w = self.harness.open_desk()
        d = w.real_dialog
        self.assertEqual(d.stage.text(), "Recovery")
        self.assertFalse(d.recovery_only)
        self.fail_paper_desk(w)
        self.harness.wait(lambda: w.view.status == "Error")
        self.assertIs(w.real_dialog, d)
        self.assertTrue(d.isVisible() and d.recovery_only)
        self.assertEqual(d.stage.text(), "Recovery")
        self.harness.unlock(d, d.cancel)
        self.harness.wait(lambda: d.control is None)
        self.harness.clients["MEXC"].return_value.cancel.assert_called_once_with(order)
        self.assertIsNone(pending(self.profile))
        self.assertIs(w.real_dialog, d)

    def test_paper_failure_while_setup_is_idle_closes_real_trading_as_before(self):
        w = self.harness.open_desk()
        d = w.real_dialog
        self.assertTrue(d.setup.isVisible() and d.control is None)
        self.fail_paper_desk(w)
        self.harness.wait(lambda: w.view.status == "Error" and w.real_dialog is None)
        self.assertFalse(d.isVisible())
        self.assertTrue(w.paper_page.isVisible())
        self.assertEqual(w.real.text(), "Real trading")
        self.assertFalse(w.real.isEnabled())
        self.assertIn("Check the exchange directly", w.notice.text())
        self.assert_no_requests()

    def test_limiting_to_recovery_stops_what_is_running_at_once(self):
        # The page's own stop. Here the worker's failure flag is never set.
        d = self.harness.dialog()
        client = self.harness.clients["MEXC"].return_value
        self.harness.preview(d)
        d.limit_to_recovery()
        self.assertTrue(d.recovery_only and d.control.abort.is_set())
        self.assertEqual(d.stage.text(), "Stopping")
        self.assertFalse(d.start.isVisible())
        self.harness.wait(lambda: d.control is None)
        self.assertFalse(d.isVisible())
        client.submit.assert_not_called()
        # A running session is stopped the same way and still tries to cancel.
        d = self.harness.dialog()
        self.harness.preview(d)
        d.start.click()
        self.harness.wait(lambda: client.submit.called)
        client.cancel.side_effect = TimeoutError()
        with patch.object(d, "alert_operator") as alert:
            d.limit_to_recovery()
            self.assertTrue(d.control.abort.is_set())
            self.assertEqual(d.stage.text(), "Stopping")
            self.harness.wait(lambda: d.control is None)
            alert.assert_called_once_with()
        self.assertEqual(client.cancel.call_args_list, [call(client.submit.call_args.args[0])] * 9)
        self.assertTrue(d.isVisible())
        self.assertEqual(d.stage.text(), "Recovery")
        self.assertIn("may still be live", d.status.text())
        self.assertIsNotNone(pending(self.profile))

    def test_final_message_names_the_paper_failure_even_when_the_page_hears_of_it_first(self):
        failed = Event()
        d = self.page("MEXC", failed)
        client = self.harness.clients["MEXC"].return_value
        self.harness.preview(d)
        d.start.click()
        self.harness.wait(lambda: client.submit.called)
        client.cancel.side_effect = TimeoutError()
        # The session thread is between two of its own checks when the window reacts.
        failed.set()
        d.limit_to_recovery()
        self.harness.wait(lambda: d.control is None)
        self.assertEqual(d.stage.text(), "Recovery")
        self.assertIn("Unresolved buy on MEXC may still be live", d.status.text())
        self.assertIn("Paper desk stopped. Check open orders on the exchange.", d.status.text())
        self.assertNotIn("Desktop interrupted", d.status.text())

    def test_recovery_only_refuses_every_preview_and_account_read(self):
        d = self.failed_desk_dialog("MEXC")
        self.assertTrue(d.setup.isVisible() and d.preview.isVisible())
        self.harness.configure(d)
        actions = (d.preview, d.balances, d.suggest, d.test_mexc, d.test_order)
        for total, action in enumerate(actions, 20):
            with self.subTest(action=action.text()):
                d.fields["total"].setText(str(total))  # A draft edit clears the last message.
                self.assertNotEqual(d.status.text(), REFUSAL)
                self.harness.unlock(d, action)
                self.assertIsNone(d.control)
                self.assertEqual(d.status.text(), REFUSAL)
                self.assertFalse(d.held.unlocked or d.start.isVisible())
        # Unlocking still works, for recovery. The balance read it would start does not.
        d.fields["total"].setText("11")
        d.phrase.setText(self.harness.phrase)
        d.unlock_button.click()
        self.assertTrue(d.held.unlocked)
        self.assertIsNone(d.control)
        self.assertEqual(d.status.text(), REFUSAL)
        self.assert_no_requests()
        self.assertIsNone(pending(self.profile))

    def test_recovery_only_refuses_start_and_balance_confirmation(self):
        d = self.harness.dialog()
        client = self.harness.clients["MEXC"].return_value
        self.harness.preview(d)
        d.recovery_only = True
        d.start.click()
        QTest.mouseClick(d.start, Qt.LeftButton)
        d.arm()
        self.assertFalse(d.control.confirm.is_set() or d.monitoring)
        d.stop.click()
        self.harness.wait(lambda: d.control is None)
        # With nothing to resolve, the page leaves once the check has stopped.
        self.assertFalse(d.isVisible())
        client.submit.assert_not_called()
        d, client, transfer = self.harness.balance_transfer("NonKYC")
        client.preflight.return_value = transfer
        self.harness.unlock(d, d.preview)
        self.harness.wait(d.confirm_transfer.isVisible)
        d.recovery_only = True
        d.confirm_transfer.click()
        d._record_balances()
        self.assertFalse(d.control.confirm.is_set())
        client.preflight.assert_called_once()
        client.submit.assert_not_called()

    def test_manual_verification_is_not_skipped_because_the_paper_desk_failed(self):
        order = self.ticket()
        client = self.harness.clients["NonKYC"].return_value
        client.server_ms.return_value = EPOCH
        for recovery_only in (False, True):
            with (
                self.subTest(recovery_only=recovery_only),
                patch.object(QMessageBox, "warning", return_value=QMessageBox.Yes),
            ):
                d = self.failed_desk_dialog("NonKYC", recovery_only=recovery_only)
                d.confirm.setText("CLOSED " + order.client_id)
                self.harness.unlock(d, d.external)
                self.harness.wait(lambda dialog=d: dialog.control is None)
                if recovery_only:
                    self.assertIn("Recorded external verification", d.status.text())
                    self.assertIsNone(pending(self.profile))
                else:
                    # Without proof that this process holds the profile, the failure stops it.
                    self.assertNotIn("Recorded", d.status.text())
                    self.assertEqual(pending(self.profile), order)
                d.close()
        client.cancel.assert_not_called()
        client.submit.assert_not_called()
