"""Check bounded recovery state against the full paper journal."""

import csv
import os
import stat
import unittest
from contextlib import closing
from hashlib import sha256
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from firomm.dashboard import export, snapshot
from firomm.engine import Engine, Tape
from firomm.model import EPOCH, preset
from firomm.store import Store, _private_file, dumps, loads
from firomm.venues import FIXTURES, demo


def checkpoint(store):
    # Store.read() deliberately adds recent history to this on-disk state.
    return loads(store.db.execute("SELECT data FROM checkpoint WHERE id=1").fetchone()[0])


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.config = preset("Protected range")

    def check_history(self, engine, fills, closed):
        active = [o.id for o in engine.broker.active]
        tables = {t.name: t.rows for t in snapshot(engine).tables}
        self.assertEqual([r[0] for r in tables["Orders"]], active + list(reversed(closed)))
        self.assertEqual([r[1] for r in tables["Fills"]], [f["id"] for f in reversed(fills)])
        self.assertEqual(len(engine.broker.orders), len(active) + len(closed))
        self.assertEqual(engine.broker.executions, fills)

    def check_duplicates(self, engine, fill):
        order = fill["id"].split(".")[0]
        self.assertNotIn(order, engine.broker.orders)
        ledger = engine.ledgers[fill["venue"]]
        self.assertFalse(ledger.order_ids or ledger.fills)
        before = dumps(ledger)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            ledger.reserve(
                order, engine.broker.active[0].q, self.config, engine.books["MEXC"], engine.now
            )
        self.assertFalse(ledger.fill(order, fill["id"], fill["qty"], fill["price"], engine.now))
        self.assertEqual(dumps(ledger), before)

    def check_export(self, engine, fills):
        path = self.profile / f"fills-{engine.session}.csv"
        export(engine, path)
        with path.open(encoding="utf8", newline="") as file:
            rows = list(csv.DictReader(file))
        fields = ("at", "venue", "side", "price", "qty", "fee", "currency", "partial")
        self.assertEqual(rows, [{k: str(f[k]) for k in fields} for f in fills])

    def test_eviction_restart_and_new_session_keep_distinct_histories(self):
        limit = 10  # Exercise eviction without thousands of synchronous disk writes.
        self.enterContext(patch("firomm.engine.HISTORY_LIMIT", limit))
        self.enterContext(patch("firomm.store.HISTORY_LIMIT", limit))
        with closing(Store(self.profile)) as store:
            engine = Engine(self.config, store)
            engine.start()
            engine.advance(EPOCH + 90_000)
            fills = list(store.fills(1))
            closed = [order["id"] for order in store.recent(1, "closed")]
            self.assertGreater(len(fills), limit)
            self.assertEqual(len(closed), limit)
            self.assertGreater(engine.broker.serial, limit + len(engine.broker.active))
            raw = checkpoint(store)
            self.assertNotIn("executions", raw)
            self.assertEqual(set(raw["orders"]), {o.id for o in engine.broker.active})
            ledger = raw["account"]["ledgers"]["MEXC"]
            self.assertFalse(ledger["order_ids"] or ledger["fills"])
            self.check_history(engine, fills[-limit:], closed)
            self.check_duplicates(engine, fills[0])

        with closing(Store(self.profile)) as store:
            restored = Engine.recover(store, store.read())
            self.check_history(restored, fills[-limit:], closed)
            self.check_duplicates(restored, fills[0])
            self.check_export(restored, fills)
            restored.command("stop")
            restored.advance(restored.now + 1000)
            self.assertEqual(restored.status, "Stopped")

            second = Engine(self.config, store, session=2)
            second.start()
            second.advance(EPOCH + 2000)
            self.assertEqual(list(store.fills(1)), fills)
            self.assertEqual(list(store.fills(2)), fills[:1])
            self.check_history(second, fills[:1], [])
            self.check_export(second, fills[:1])

    def test_demo_inputs_are_reproducible_from_version_count_and_hash(self):
        with closing(Store(self.profile)) as store:
            engine = Engine(self.config, store)
            engine.start()
            engine.advance(EPOCH + 2000)
            self.assertEqual(list(store.recent(1, "demo")), [{"generator": 1, "fixtures": 1}])
            self.assertFalse(list(store.recent(1, "input")))
            raw = checkpoint(store)
            self.assertEqual(raw["count"], 12)
            digest = sha256()
            for event in islice(demo(), raw["count"]):
                digest.update(dumps(event).encode())
            self.assertEqual(raw["digest"], digest.hexdigest())
            # Prior to the live-only Book.expires_at field.
            self.assertEqual(
                raw["digest"], "103f20dba84496e226d0c9c15d9edd03432f5dfe5ebca32ab6e9fdadd84404e8"
            )
            with self.assertRaisesRegex(ValueError, "changed"):
                Engine.recover(store, dict(store.read(), digest="0" * 64))

    def test_migrate_long_demo_preserving_cursor_and_audit_records(self):
        with closing(Store(self.profile)) as store:
            engine = Engine(self.config, store)
            engine.start()
            # Keep the journal but batch writes for this test. Stop inside
            # a partial cycle just before the simulated NonKYC outage.
            with patch.object(engine, "save"):
                engine.advance(EPOCH + 809_125)
            engine.save()
            original = checkpoint(store)
            fills = list(store.fills(1))
            seen = store.db.execute("SELECT COUNT(*) FROM seen").fetchone()
            self.assertGreater(len(fills), 100)
            old = original.copy()
            del old["demo_cycle"]
            stream, digest = demo(), sha256()
            for event in islice(stream, old["count"]):
                digest.update(dumps(event).encode())
            old["digest"] = digest.hexdigest()
            self.assertNotEqual(original["digest"], old["digest"])
            store.commit(old, [])
            with self.assertRaisesRegex(ValueError, "changed"):
                Engine.recover(store, dict(store.read(), digest="0" * 64))
            self.assertEqual(checkpoint(store), old)
            after = list(islice(stream, 120))
            for _ in range(2):
                restored = Engine.recover(store, store.read())
                self.assertEqual(restored.books, engine.books)
                self.assertEqual(restored.broker.serial, engine.broker.serial)
                self.assertEqual(restored.tape.count, original["count"])
                self.assertEqual(restored.tape.prefix_digest, original["digest"])
                self.assertEqual([restored.tape.pop() for _ in after], after)
                self.assertEqual(list(store.fills(1)), fills)
                self.assertEqual(store.db.execute("SELECT COUNT(*) FROM seen").fetchone(), seen)
                self.assertEqual(checkpoint(store)["demo_cycle"], original["demo_cycle"])

    def test_demo_seek_verifies_cycle_and_is_bounded_after_one_day(self):
        # The pre-cycle implementation hashed all 387,363 serialized events.
        old = {
            "now": EPOCH + 86_400_000,
            "count": 387_363,
            "digest": "dcab5dfa90e9d6fcc79ab5e9dab90062e9881dc462f82f95018cce4c91bd210d",
        }
        tape = Tape(self.config)
        tape.seek_demo(old)
        self.assertEqual(tape.next, next(demo(start=86_401)))
        state = dict(old, demo_cycle=tape.demo_cycle, digest=tape.prefix_digest)
        restored = Tape(self.config)
        with patch.object(restored, "pop", wraps=restored.pop) as pop:
            restored.seek_demo(state)
        self.assertEqual(pop.call_count, tape.demo_cycle + 3)
        self.assertEqual(restored.next, tape.next)
        for bad in ({"count": old["count"] - 1}, {"now": EPOCH}, {"demo_cycle": 12}, {"digest": "bad"}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "changed"):
                Tape(self.config).seek_demo(dict(state, **bad))
        with (
            patch.dict(FIXTURES["NonKYC"]["snapshot"]["params"], sequence="334"),
            self.assertRaisesRegex(ValueError, "changed"),
        ):
            Tape(self.config).seek_demo(state)

    def test_stale_partial_backup_does_not_block_a_healthy_profile(self):
        with closing(Store(self.profile)) as store:
            Engine(self.config, store).start()
        stale = self.profile / "backup.tmp"
        prefix = (self.profile / "desk.sqlite").read_bytes()[:4096]
        stale.write_bytes(prefix)
        with closing(Store(self.profile)) as store:
            restored = Engine.recover(store, store.read())
            self.assertEqual(restored.status, "Paused")
        self.assertTrue((self.profile / "backup-v2.sqlite").is_file())
        self.assertEqual(stale.read_bytes(), prefix)
        # Abandon the new backup if the checkpoint does not pass recovery.
        with closing(Store(self.profile)) as store:
            state = dict(store.read(), digest="0" * 64)
            with self.assertRaisesRegex(ValueError, "changed"):
                Engine.recover(store, state)
        self.assertFalse((self.profile / ".firomm-recovery.tmp").exists())

    def test_interrupted_backup_only_replaces_the_private_staging_name(self):
        with closing(Store(self.profile)) as store:
            Engine(self.config, store).start()
        other = self.profile / "backup-personal.tmp"
        other.write_bytes(b"keep")
        staging = self.profile / ".firomm-recovery.tmp"
        for data in (b"short", (self.profile / "desk.sqlite").read_bytes()[:4096]):
            staging.write_bytes(data)
            with closing(Store(self.profile)) as store:
                self.assertGreater(staging.stat().st_size, len(data))
                with self.assertRaisesRegex(RuntimeError, "busy"):
                    Store(self.profile)
                Engine.recover(store, store.read())
            self.assertFalse(staging.exists())
            self.assertEqual(other.read_bytes(), b"keep")

    @unittest.skipUnless(os.name == "posix", "POSIX file permissions")
    def test_private_sqlite_files_in_an_existing_shared_folder(self):
        self.profile.chmod(0o755)
        other = self.profile / "notes.txt"
        other.touch()
        other.chmod(0o644)
        with closing(Store(self.profile)) as store:
            Engine(self.config, store).start()
            store.db.execute("BEGIN IMMEDIATE")
            store.db.execute("UPDATE checkpoint SET data='{}'")
            for name in ("writer.lock", "desk.sqlite", "desk.sqlite-journal"):
                self.assertEqual((self.profile / name).stat().st_mode & 0o777, 0o600, name)
        # Reopen an older profile created under a less restrictive umask.
        backup = self.profile / "backup-v1.sqlite"
        backup.write_bytes((self.profile / "desk.sqlite").read_bytes())
        for name in ("writer.lock", "desk.sqlite", backup.name):
            (self.profile / name).chmod(0o644)
        with closing(Store(self.profile)) as store:
            Engine.recover(store, store.read())
            for name in ("writer.lock", "desk.sqlite", backup.name, "backup-v2.sqlite"):
                self.assertEqual((self.profile / name).stat().st_mode & 0o777, 0o600, name)
        self.assertEqual(other.stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.profile.stat().st_mode & 0o777, 0o755)

    @unittest.skipUnless(os.name == "posix", "POSIX file permissions")
    def test_unlinked_sqlite_sidecar_is_rechecked_once(self):
        owner = os.geteuid()
        regular = stat.S_IFREG | 0o600
        unlinked = SimpleNamespace(st_mode=regular, st_uid=owner, st_nlink=0)
        valid = SimpleNamespace(st_mode=regular, st_uid=owner, st_nlink=1)
        for suffix in ("-journal", "-wal", "-shm"):
            path = self.profile / ("real-orders.sqlite" + suffix)
            for second in (FileNotFoundError(), valid):
                with self.subTest(suffix=suffix, second=second):
                    with patch.object(Path, "lstat", side_effect=[unlinked, second]) as lookup:
                        _private_file(path)
                    self.assertEqual(lookup.call_count, 2)
        for invalid in (
            unlinked,
            SimpleNamespace(st_mode=regular, st_uid=owner, st_nlink=2),
            SimpleNamespace(st_mode=regular, st_uid=owner + 1, st_nlink=1),
            SimpleNamespace(st_mode=stat.S_IFLNK, st_uid=owner, st_nlink=1),
        ):
            with (
                self.subTest(invalid=invalid),
                patch.object(Path, "lstat", side_effect=[unlinked, invalid]) as lookup,
            ):
                with self.assertRaises(PermissionError):
                    _private_file(self.profile / "real-orders.sqlite-journal")
                self.assertEqual(lookup.call_count, 2)

    @unittest.skipUnless(os.name == "posix", "POSIX file permissions")
    def test_non_sidecar_and_unsafe_paths_are_never_retried(self):
        file = stat.S_IFREG | 0o600
        owner = os.geteuid()
        for name, create, mode, uid, links in (
            ("desk.sqlite", True, file, owner, 0),
            ("backup-v1.sqlite", False, file, owner, 0),
            ("desk.sqlite-journal", False, file, owner, 2),
            ("desk.sqlite-journal", False, file, owner + 1, 0),
            ("desk.sqlite-journal", False, stat.S_IFLNK, owner, 0),
        ):
            info = SimpleNamespace(st_mode=mode, st_uid=uid, st_nlink=links)
            with (
                self.subTest(name=name, info=info),
                patch.object(Path, "lstat", return_value=info) as lookup,
            ):
                with self.assertRaises(PermissionError):
                    _private_file(self.profile / name, create=create)
                lookup.assert_called_once()

    @unittest.skipUnless(os.name == "posix", "POSIX file permissions")
    def test_linked_sqlite_names_cannot_change_unrelated_permissions(self):
        other = self.profile / "notes.txt"
        other.touch()
        other.chmod(0o644)
        for name, link in (("writer.lock", Path.symlink_to), ("desk.sqlite", Path.hardlink_to)):
            path = self.profile / name
            link(path, other)
            with self.assertRaises(PermissionError):
                Store(self.profile)
            path.unlink()
            self.assertEqual(other.stat().st_mode & 0o777, 0o644)

    def test_failed_checkpoint_rolls_back_journal_and_identifiers(self):
        with closing(Store(self.profile)) as store:
            Engine(self.config, store).start()
            before = checkpoint(store)
            keys = [(1, "MEXC", "order", "pending"), (1, "MEXC", "fill", "pending.1")]
            with self.assertRaises(TypeError):
                store.commit(dict(before, invalid=object()), [(EPOCH, "fill", {})], identifiers=keys)
            self.assertEqual(checkpoint(store), before)
            self.assertFalse(list(store.fills(1)))
            self.assertFalse(any(store.seen(*key) for key in keys))

    def test_v1_upgrade_preserves_prior_fills_and_closed_orders_once(self):
        with closing(Store(self.profile)) as store:
            engine = Engine(self.config, store)
            engine.start()
            engine.advance(EPOCH + 12_000)
            # Recreate v1, where the checkpoint held all terminal orders and
            # deduplication IDs. Fills were already recorded in the journal.
            legacy = store.read()
            orders, fills = legacy["orders"], legacy["executions"]
            self.assertTrue(orders and fills)
            ledger = legacy["account"]["ledgers"]["MEXC"]
            ledger["order_ids"] = {k: o["created"] for k, o in orders.items()}
            ledger["fills"] = {f["id"]: f["id"].split(".")[0] for f in fills}
            with store.db:
                store.db.execute("UPDATE checkpoint SET data=?", (dumps(legacy),))
                store.db.execute("DELETE FROM journal WHERE kind='closed'")
                store.db.execute("DROP TABLE seen")
                store.db.execute("PRAGMA user_version=1")

        for _ in range(2):
            with closing(Store(self.profile)) as store:
                Engine.recover(store, store.read())
                self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], 2)
                self.assertNotIn("executions", checkpoint(store))
                self.assertEqual(list(store.fills(1)), fills)
                self.assertCountEqual([o["id"] for o in store.recent(1, "closed")], orders)
                self.assertTrue(all(store.seen(1, "MEXC", "order", k) for k in orders))
                self.assertTrue(all(store.seen(1, "MEXC", "fill", f["id"]) for f in fills))
