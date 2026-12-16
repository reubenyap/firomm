"""Real FIRO/USDT order invariants and crash recovery, separate from the simulator."""

import hashlib
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from decimal import Decimal as D

from .model import LIVE_VENUES, Rules
from .risk import accounting_precision, positive
from .store import _connect
from .strategy import external
from .venues import local_path


class TradingError(ValueError):
    """Fixed text safe to show to an operator."""


def amount(n):
    return positive(n) and n <= 10**12 and n.as_tuple().exponent >= -12


@dataclass(frozen=True)
class Market:
    rules: Rules
    bid: D
    ask: D
    bid_qty: D
    ask_qty: D
    firo: D
    usdt: D
    fee: D

    def __post_init__(self):
        r = self.rules
        if not (
            all(amount(x) for x in (r.step, r.tick, self.bid, self.ask, self.bid_qty, self.ask_qty))
            and self.bid < self.ask
            and all(
                isinstance(x, D) and x.is_finite() and x >= 0
                for x in (r.min_qty, r.min_value, self.firo, self.usdt, self.fee)
            )
            and self.fee < 1
        ):
            raise TradingError("Unavailable price, exchange rules, balances or fees.")


@dataclass(frozen=True)
class Ticket:
    venue: str
    side: str
    price: D
    qty: D
    client_id: str
    maker: bool = False

    def __post_init__(self):
        if not (
            self.venue in LIVE_VENUES
            and self.side in ("buy", "sell")
            and amount(self.price)
            and amount(self.qty)
            and isinstance(self.client_id, str)
            and re.fullmatch(r"FD[0-9a-f]{24}", self.client_id)
            and type(self.maker) is bool
            and (not self.maker or self.venue == "MEXC")
        ):
            raise TradingError("Invalid FIRO/USDT order.")


@dataclass(frozen=True)
class Report:
    order_id: str
    filled: D
    terminal: bool
    status: str


def outside_book(book, active, bounds=None):
    # A REST snapshot and private fill reports can race. Remove up to the full
    # original size, so our resting quote alone never establishes a midpoint.
    result = external(book, active)
    if not result.bids or not result.asks:
        raise TradingError("Missing external prices after excluding our orders.")
    if active and bounds is not None:
        # A fill can race the snapshot. At a shared price the external size may
        # be anywhere between the fully stripped and unadjusted book. Require
        # both extreme midpoints to fit, including when only one side moves.
        low = (result.bids[0][0] + book.asks[0][0]) / 2
        high = (book.bids[0][0] + result.asks[0][0]) / 2
        if not bounds[0] <= low <= high <= bounds[1]:
            raise TradingError("Range crossed or uncertain. Stopping both quotes.")
    return result


@accounting_precision
def validate_ticket(ticket, market):
    rules = market.rules
    value = ticket.price * ticket.qty
    if ticket.price % rules.tick or ticket.qty % rules.step:
        raise TradingError(
            f"Use price increments of {rules.tick:f} and size increments of {rules.step:f}."
        )
    if ticket.qty < rules.min_qty or value < rules.min_value:
        raise TradingError(
            f"Below exchange minimum ({rules.min_qty:f} FIRO, {rules.min_value:f} USDT)."
        )
    if ticket.side == "buy":
        if value * (1 + market.fee) > market.usdt:
            raise TradingError("Insufficient free USDT including the fee reserve.")
        crosses = ticket.price >= market.ask
    else:
        if ticket.qty > market.firo:
            raise TradingError("Insufficient free FIRO.")
        crosses = ticket.price <= market.bid
    if ticket.maker and crosses:
        raise TradingError("Maker price would cross the book.")


@contextmanager
def _journal(profile, *, create=False):
    try:
        path = local_path(profile / "real-orders.sqlite")
        if not create and not path.exists():
            yield None
            return
        with closing(_connect(path, timeout=1)) as db:
            if create:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("""CREATE TABLE IF NOT EXISTS orders (
                    client_id TEXT PRIMARY KEY, venue TEXT, side TEXT, price TEXT, qty TEXT,
                    maker INTEGER, key_hash TEXT, created INTEGER, order_id TEXT DEFAULT '',
                    filled TEXT DEFAULT '0', status TEXT DEFAULT 'Unknown', terminal INTEGER DEFAULT 0
                )""")
            db.row_factory = sqlite3.Row
            with db:
                yield db
    except TradingError:
        raise
    except (ValueError, ArithmeticError, OSError, sqlite3.Error, TypeError, IndexError):
        raise TradingError(
            "Cannot verify the real order journal. Check open orders on the exchange."
        ) from None


def _ticket(row):
    return Ticket(
        row["venue"], row["side"], D(row["price"]), D(row["qty"]), row["client_id"], bool(row["maker"])
    )


def _fingerprint(key):
    return hashlib.sha256(key.encode()).hexdigest()


def _unresolved(db):
    rows = db.execute("SELECT * FROM orders WHERE terminal IS NOT 1 ORDER BY rowid").fetchall()
    if any(row["terminal"] != 0 for row in rows):
        raise TradingError("Invalid real order state. Check the exchange.")
    return rows


def outstanding(profile, key=None):
    with _journal(profile) as db:
        if db is None:
            return ()
        rows = _unresolved(db)
        if key is not None and any(row["key_hash"] != _fingerprint(key) for row in rows):
            raise TradingError("Use the original trading key to reconcile pending orders.")
        return tuple(_ticket(row) for row in rows)


def pending(profile):
    return next(iter(outstanding(profile)), None)


def verify_closed(profile, key, ticket, confirmation):
    """Manual recovery for lost acknowledgements the venue cannot resolve by client ID."""
    if confirmation != "CLOSED " + ticket.client_id or ticket not in outstanding(profile, key):
        raise TradingError("Verify closure at the exchange and enter CLOSED followed by the client ID.")
    with _journal(profile) as db:
        if (
            db is None
            or db.execute(
                """UPDATE orders SET status='Operator verified closed', terminal=1
               WHERE client_id=? AND key_hash=? AND terminal=0""",
                (ticket.client_id, _fingerprint(key)),
            ).rowcount
            != 1
        ):
            raise TradingError("Order changed. Check the exchange.")


def reserve(profile, ticket, key, allow=None):
    """Commit the exact intent before the first byte of the order can go out."""
    with _journal(profile, create=True) as db:
        db.execute("BEGIN IMMEDIATE")
        rows = _unresolved(db)
        if (rows or allow is not None) and not (
            len(rows) == 1
            and _ticket(rows[0]) == allow
            and allow.venue == ticket.venue
            and allow.side == "buy"
            and ticket.side == "sell"
            and ticket.price > allow.price
            and rows[0]["key_hash"] == _fingerprint(key)
            and rows[0]["order_id"]
        ):
            raise TradingError("Resolve outstanding orders before submitting another.")
        db.execute(
            """INSERT INTO orders(client_id,venue,side,price,qty,maker,key_hash,created)
                      VALUES(?,?,?,?,?,?,?,?)""",
            (
                ticket.client_id,
                ticket.venue,
                ticket.side,
                str(ticket.price),
                str(ticket.qty),
                int(ticket.maker),
                _fingerprint(key),
                int(time.time()),
            ),
        )


def mark_unsent(profile, ticket):
    """Close only a new local intent that never reached the order transport."""
    with _journal(profile) as db:
        if (
            db is None
            or db.execute(
                """UPDATE orders SET status='Not sent', terminal=1
               WHERE client_id=? AND order_id='' AND status='Unknown' AND terminal=0""",
                (ticket.client_id,),
            ).rowcount
            != 1
        ):
            raise TradingError("Cannot confirm unused reservation. Check the exchange.")


def reconcile(profile, ticket, report):
    with _journal(profile) as db:
        if db is None:
            raise TradingError("Missing real order journal. Check the exchange.")
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM orders WHERE client_id=?", (ticket.client_id,)).fetchone()
        if not (
            row
            and _ticket(row) == ticket
            and row["terminal"] == 0
            and isinstance(report, Report)
            and isinstance(report.order_id, str)
            and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", report.order_id)
            and row["order_id"] in ("", report.order_id)
            and isinstance(report.filled, D)
            and report.filled.is_finite()
            and D(row["filled"]) <= report.filled <= ticket.qty
            and type(report.terminal) is bool
            and isinstance(report.status, str)
            and re.fullmatch(r"[a-zA-Z0-9_ -]{1,45}", report.status)
        ):
            raise TradingError("Inconsistent order response. Check the exchange.")
        db.execute(
            "UPDATE orders SET order_id=?, filled=?, status=?, terminal=? WHERE client_id=?",
            (
                report.order_id,
                str(report.filled),
                report.status,
                int(report.terminal),
                ticket.client_id,
            ),
        )


def history(profile):
    with _journal(profile) as db:
        if db is None:
            return ""
        return "\n".join(
            f"{row['venue']} {row['side']} {row['qty']} at {row['price']}  /  "
            f"{row['status']}  /  filled {row['filled']} FIRO  /  {row['client_id']}"
            for row in db.execute("SELECT * FROM orders ORDER BY terminal, rowid DESC LIMIT 10")
        )


def new_id():
    return "FD" + os.urandom(12).hex()
