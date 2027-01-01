"""One local writer. Each journal batch and its recovery state commit together."""

import json
import os
import sqlite3
import stat
from contextlib import closing, suppress
from dataclasses import asdict, is_dataclass
from decimal import Decimal
from pathlib import Path

from .model import Book

HISTORY_LIMIT = 100
_SQLITE_SIDECARS = ("-journal", "-wal", "-shm")


def _encode(obj):
    if isinstance(obj, Decimal):
        return {"$decimal": str(obj)}
    if is_dataclass(obj):
        data = asdict(obj)
        # A live-only deadline must not change existing demo and replay hashes.
        if isinstance(obj, Book) and obj.expires_at is None:
            del data["expires_at"]
        return data
    raise TypeError(type(obj).__name__)


def dumps(obj):
    return json.dumps(obj, default=_encode, sort_keys=True, separators=(",", ":"), allow_nan=False)


def loads(data):
    return json.loads(
        data, object_hook=lambda d: Decimal(d["$decimal"]) if d.keys() == {"$decimal"} else d
    )


def _owned_regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()


def _private_file(path, *, create=False):
    """Restrict desk files without changing permissions on the selected folder."""
    if os.name != "posix":
        return
    if create:
        # SQLite inherits the database mode for newly created journals.
        with suppress(FileExistsError):
            path.touch(mode=0o600, exist_ok=False)
    try:
        info = path.lstat()
        # macOS can report zero links as SQLite removes a transient file at
        # commit. Check the name once more and fully validate any replacement.
        if (
            info.st_nlink == 0
            and not create
            and path.name.endswith(_SQLITE_SIDECARS)
            and _owned_regular(info)
        ):
            info = path.lstat()
    except FileNotFoundError:
        if create:
            raise
        return
    if info.st_nlink != 1 or not _owned_regular(info):
        raise PermissionError("Use regular profile files owned by this user, without links.")
    if info.st_mode & 0o077:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not os.path.samestat(info, os.fstat(fd)):
                raise PermissionError("Profile file changed during opening.")
            os.fchmod(fd, info.st_mode & 0o600)
        finally:
            os.close(fd)


def _connect(path, **options):
    _private_file(path, create=True)
    for suffix in _SQLITE_SIDECARS:
        _private_file(path.with_name(path.name + suffix))
    return sqlite3.connect(path, **options)


class Store:
    def __init__(self, profile: Path):
        profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = _connect(profile / "writer.lock", timeout=0)
        try:
            self.lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            self.lock.close()
            raise RuntimeError("Profile busy or unwritable. Close the other desk first.") from exc
        try:
            self.profile = profile
            self.pending_backup = None
            path = profile / "desk.sqlite"
            self.db = _connect(path)
            for version in (0, 1, 2):
                _private_file(profile / f"backup-v{version}.sqlite")
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version > 2:
                raise RuntimeError("This profile belongs to a newer version.")
            if path.stat().st_size:
                if self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RuntimeError("Profile damaged. Restore the last verified backup.")
                # Only the profile writer owns this staging name. Discard an
                # interrupted copy without opening it or sweeping other files.
                tmp = profile / ".firomm-recovery.tmp"
                tmp.unlink(missing_ok=True)
                tmp.touch(mode=0o600, exist_ok=False)
                self.pending_backup = (tmp, profile / f"backup-v{version}.sqlite")
                with closing(sqlite3.connect(tmp)) as copy:
                    # This copy is disposable until verified. Don't leave a
                    # hot rollback journal alongside it on a second crash.
                    copy.execute("PRAGMA journal_mode=MEMORY")
                    self.db.backup(copy)
                    if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise RuntimeError("Backup verification failed.")
            if version == 0:
                self.confirm_recovery()
                self.db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE journal(
                      id INTEGER PRIMARY KEY, session INTEGER NOT NULL, at INTEGER NOT NULL,
                      kind TEXT NOT NULL, data TEXT NOT NULL
                    );
                    CREATE TABLE checkpoint(id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL);
                    PRAGMA user_version=1;
                    COMMIT;
                """)
            # On v1 leave the old checkpoint readable until the first
            # successful commit replaces it and promotes the schema together.
            if version < 2:
                self.db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE INDEX IF NOT EXISTS history ON journal(session,kind,id);
                    CREATE TABLE IF NOT EXISTS seen(
                      session INTEGER, venue TEXT, kind TEXT, identifier TEXT,
                      PRIMARY KEY(session,venue,kind,identifier)
                    ) WITHOUT ROWID;
                    COMMIT;
                """)
            self.upgrade = version < 2
            self.db.execute("PRAGMA synchronous=FULL")
        except Exception:
            self.close()
            raise

    def read(self):
        row = self.db.execute("SELECT data FROM checkpoint WHERE id=1").fetchone()
        if not row:
            # Only a recovered desk gets a backup. A fresh desk here would
            # later replace that backup with its own shorter history.
            for version in (2, 1):
                if (self.profile / f"backup-v{version}.sqlite").exists():
                    raise RuntimeError(
                        f"Desk data is missing but backup-v{version}.sqlite remains. Restore it "
                        "into a new profile folder, or move it away to start a new desk."
                    )
            return None
        state = loads(row[0])
        if "executions" not in state:
            state["executions"] = list(self.recent(state["session"], "fill"))
            for order in self.recent(state["session"], "closed"):
                # A settled leg of an unresolved pair can also be in the
                # checkpoint. Preserve that copy and restore history order.
                key = order["id"]
                state["orders"][key] = state["orders"].pop(key, order)
        else:
            # Older profiles already journaled every fill, but only stored
            # terminal order details in the checkpoint.
            state["legacy_orders"] = True
        if "consumed" not in state:
            # Early v1 checkpoints did not track taker liquidity. Reconstruct
            # conservatively, counting all prints since the latest snapshot.
            # The next snapshot resets these deductions.
            state["consumed"] = {}
            for fill in state["executions"]:
                venue = fill["venue"]
                book = state["books"][venue]
                if fill["at"] < book["at"]:
                    continue
                depth = state["consumed"].setdefault(
                    venue, {"at": book["at"], "seq": book["seq"], "buy": {}, "sell": {}}
                )
                side = depth[fill["side"]]
                price = str(fill["price"].normalize())
                side[price] = side.get(price, Decimal(0)) + fill["qty"]
        return state

    def recent(self, session, kind):
        rows = self.db.execute(
            "SELECT data FROM journal WHERE session=? AND kind=? ORDER BY id DESC LIMIT ?",
            (session, kind, HISTORY_LIMIT),
        ).fetchall()
        return (loads(raw) for (raw,) in reversed(rows))

    def fills(self, session):
        rows = self.db.execute(
            "SELECT data FROM journal WHERE session=? AND kind='fill' ORDER BY id", (session,)
        )
        for (raw,) in rows:
            yield loads(raw)

    def seen(self, session, venue, kind, identifier):
        return (
            self.db.execute(
                "SELECT 1 FROM seen WHERE session=? AND venue=? AND kind=? AND identifier=?",
                (session, venue, kind, identifier),
            ).fetchone()
            is not None
        )

    def replay_outcome(self, state):
        """Recover a legacy outcome only when it matches this exact input."""

        def last(kind):
            return self.db.execute(
                "SELECT id,at,data FROM journal WHERE session=? AND kind=? ORDER BY id DESC LIMIT 1",
                (state["session"], kind),
            ).fetchone()

        end = last("end")
        if not end:
            return ""
        event = last("input")
        if not event or event[0] >= end[0] or event[1] != end[1] or end[1] > state["now"]:
            return ""
        marker = loads(event[2])
        if (
            isinstance(marker, dict)
            and marker.get("index") == state["count"]
            and marker.get("digest") == state["digest"]
        ):
            return loads(end[2])
        return ""

    def confirm_recovery(self):
        # Structural integrity alone cannot establish that the engine can
        # decode the checkpoint or reconstruct its outstanding locks.
        if self.pending_backup:
            os.replace(*self.pending_backup)
            self.pending_backup = None

    def commit(self, state, events, *, identifiers=()):
        with self.db:
            self.db.executemany("INSERT INTO seen VALUES(?,?,?,?)", identifiers)
            self.db.executemany(
                "INSERT INTO journal(session,at,kind,data) VALUES(?,?,?,?)",
                ((state["session"], at, kind, dumps(data)) for at, kind, data in events),
            )
            self.db.execute("INSERT OR REPLACE INTO checkpoint VALUES(1,?)", (dumps(state),))
            if self.upgrade:
                self.db.execute("PRAGMA user_version=2")
        self.upgrade = False

    def close(self):
        if hasattr(self, "db"):
            self.db.close()
        self.lock.close()
        if self.pending_backup:
            with suppress(OSError):
                self.pending_backup[0].unlink(missing_ok=True)
            self.pending_backup = None
