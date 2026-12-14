"""One local writer. Each journal batch and its recovery state commit together."""

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, is_dataclass
from decimal import Decimal
from pathlib import Path


def _encode(obj):
    if isinstance(obj, Decimal):
        return {"$decimal": str(obj)}
    if is_dataclass(obj):
        return asdict(obj)
    raise TypeError(type(obj).__name__)


def dumps(obj):
    return json.dumps(obj, default=_encode, sort_keys=True, separators=(",", ":"), allow_nan=False)


def loads(data):
    return json.loads(
        data, object_hook=lambda d: Decimal(d["$decimal"]) if d.keys() == {"$decimal"} else d
    )


class Store:
    def __init__(self, profile: Path):
        profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = sqlite3.connect(profile / "writer.lock", timeout=0)
        try:
            self.lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            self.lock.close()
            raise RuntimeError("Profile busy or unwritable. Close the other desk first.") from exc
        try:
            self.pending_backup = None
            path = profile / "desk.sqlite"
            self.db = sqlite3.connect(path)
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version > 1:
                raise RuntimeError("This profile belongs to a newer version.")
            if path.stat().st_size:
                if self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RuntimeError("Profile damaged. Restore the last verified backup.")
                tmp = profile / "backup.tmp"
                with closing(sqlite3.connect(tmp)) as copy:
                    self.db.backup(copy)
                    if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise RuntimeError("Backup verification failed.")
                self.pending_backup = (tmp, profile / f"backup-v{version}.sqlite")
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
            self.db.execute("PRAGMA synchronous=FULL")
        except Exception:
            self.close()
            raise

    def read(self):
        row = self.db.execute("SELECT data FROM checkpoint WHERE id=1").fetchone()
        if not row:
            return None
        state = loads(row[0])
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

    def confirm_recovery(self):
        # Structural integrity alone cannot establish that the engine can
        # decode the checkpoint or reconstruct its outstanding locks.
        if self.pending_backup:
            os.replace(*self.pending_backup)
            self.pending_backup = None

    def commit(self, state, events):
        with self.db:
            self.db.executemany(
                "INSERT INTO journal(session,at,kind,data) VALUES(?,?,?,?)",
                ((state["session"], at, kind, dumps(data)) for at, kind, data in events),
            )
            self.db.execute("INSERT OR REPLACE INTO checkpoint VALUES(1,?)", (dumps(state),))

    def close(self):
        if hasattr(self, "db"):
            self.db.close()
        self.lock.close()
