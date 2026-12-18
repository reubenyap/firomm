"""Real FIRO/USDT order invariants and crash recovery, separate from the simulator."""

import hashlib
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal as D

from .model import LIVE_VENUES, Rules
from .risk import accounting_precision, positive
from .store import _connect
from .strategy import external
from .venues import local_path


class TradingError(ValueError):
    """Fixed text safe to show to an operator."""


class BookRejected(TradingError):
    """Keep the external bid and any preflight balances when the midpoint is unsafe."""

    def __init__(self, message, bid):
        super().__init__(message)
        self.bid = bid
        self.totals = None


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
    total_firo: D | None = None
    total_usdt: D | None = None
    server_ms: int | None = None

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
    quote: D | None = None


@dataclass(frozen=True)
class Fill:
    trade_id: str
    time_ms: int
    price: D
    qty: D
    quote: D
    fee: D
    fee_asset: str
    maker: bool


def outside_book(book, active, bounds=None):
    # Remove the maximum remaining size so that our resting quote alone never
    # establishes a midpoint, even if a fill races the snapshot.
    result = external(book, active)
    if not result.bids:
        raise TradingError("Missing external prices after excluding our orders.")
    bid = result.bids[0][0]
    if not result.asks:
        raise BookRejected("No external ask after excluding our orders.", bid)
    if active and bounds is not None:
        # A fill can race the snapshot. At a shared price the external size may
        # be anywhere between the fully stripped and unadjusted book. Require
        # both extreme midpoints to fit, including when only one side moves.
        low = (bid + book.asks[0][0]) / 2
        high = (book.bids[0][0] + result.asks[0][0]) / 2
        if not bounds[0] <= low <= high <= bounds[1]:
            raise BookRejected("Range crossed or uncertain. Stopping both quotes.", bid)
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
                    filled TEXT DEFAULT '0', status TEXT DEFAULT 'Unknown', terminal INTEGER DEFAULT 0,
                    quote TEXT, quote_filled TEXT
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
    """Give a potentially live order priority over a closed one missing trades."""
    with _journal(profile) as db:
        rows = _unresolved(db) if db is not None else ()
        return _ticket(min(rows, key=lambda row: row["status"] == "Awaiting fills")) if rows else None


def last_report(profile, ticket):
    """Read the verified exchange state for an outstanding ticket, if acknowledged."""
    with _journal(profile) as db:
        row = (
            db
            and db.execute(
                "SELECT * FROM orders WHERE client_id=? AND terminal=0", (ticket.client_id,)
            ).fetchone()
        )
        if not row or _ticket(row) != ticket:
            raise TradingError("Order changed. Check the exchange.")
        filled = D(row["filled"])
        terminal = row["status"] == "Awaiting fills"
        if terminal and (ticket.venue != "MEXC" or not filled):
            raise TradingError("Invalid final order in the journal. Check the exchange.")
        quote, basis = _known_quote(row)
        if row["order_id"] == "" and row["status"] == "Unknown" and not filled and quote is None:
            return None
        # A previous quote for a smaller fill is a lower bound, not the final gross.
        # On retry the original terminal status is unavailable, so use a neutral label.
        report = Report(
            row["order_id"],
            filled,
            terminal,
            "Closed" if terminal else row["status"],
            quote if basis == filled else None,
        )
        _validate_report(ticket, report)
        return report


def can_verify(profile, ticket):
    """A known execution cannot be replaced by a manual closure attestation."""
    if ticket.venue != "MEXC":
        return True
    with _journal(profile) as db:
        row = (
            db
            and db.execute(
                "SELECT filled FROM orders WHERE client_id=? AND terminal=0", (ticket.client_id,)
            ).fetchone()
        )
        return bool(row and D(row["filled"]) == 0)


def _ensure_fills(db):
    # An older profile may be reopened directly into order recovery.
    db.execute("""CREATE TABLE IF NOT EXISTS mexc_fills (
        seq INTEGER PRIMARY KEY, trade_id TEXT UNIQUE NOT NULL, client_id TEXT NOT NULL, time_ms INTEGER NOT NULL,
        price TEXT NOT NULL, qty TEXT NOT NULL, quote TEXT NOT NULL, fee TEXT NOT NULL,
        fee_asset TEXT NOT NULL, maker INTEGER NOT NULL
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS fills_by_order ON mexc_fills(client_id)")
    db.execute("CREATE INDEX IF NOT EXISTS fills_by_time ON mexc_fills(time_ms)")


def _fills(db, client_id):
    return {
        row[0]: Fill(row[0], row[1], D(row[2]), D(row[3]), D(row[4]), D(row[5]), row[6], bool(row[7]))
        for row in db.execute(
            """SELECT trade_id,time_ms,price,qty,quote,fee,fee_asset,maker FROM mexc_fills
               WHERE client_id=? ORDER BY time_ms,trade_id""",
            (client_id,),
        )
    }


def _merge_fills(db, ticket, report, fills):
    """Match a complete per-order trade snapshot. Never infer a price from the limit."""
    _ensure_fills(db)
    prior = _fills(db, ticket.client_id)
    seen = set()
    qty = quote = D(0)
    for fill in fills:
        if not (
            isinstance(fill, Fill)
            and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", fill.trade_id)
            and fill.trade_id not in seen
            and type(fill.time_ms) is int
            and 0 < fill.time_ms < 32503680000000
            and positive(fill.qty)
            and positive(fill.price)
            and positive(fill.quote)
            and fill.quote == fill.price * fill.qty
            and (fill.price <= ticket.price if ticket.side == "buy" else fill.price >= ticket.price)
            and isinstance(fill.fee, D)
            and fill.fee.is_finite()
            and fill.fee >= 0
            and re.fullmatch(r"[A-Z0-9._-]{1,24}", fill.fee_asset)
            and type(fill.maker) is bool
            and (not ticket.maker or fill.maker)
        ):
            raise TradingError("Invalid MEXC execution. Verify trades at the exchange.")
        seen.add(fill.trade_id)
        qty += fill.qty
        quote += fill.quote
        if fill.trade_id in prior:
            if prior.pop(fill.trade_id) != fill:
                raise TradingError("MEXC changed a recorded fill. Check trade history.")
        else:
            db.execute(
                "INSERT INTO mexc_fills VALUES(NULL,?,?,?,?,?,?,?,?,?)",
                (
                    fill.trade_id,
                    ticket.client_id,
                    fill.time_ms,
                    str(fill.price),
                    str(fill.qty),
                    str(fill.quote),
                    str(fill.fee),
                    fill.fee_asset,
                    int(fill.maker),
                ),
            )
    if prior or qty != report.filled or (report.quote is not None and report.quote != quote):
        raise TradingError("MEXC fills do not match order totals. Retry Check status.")
    return quote


DAY_MS = 86_400_000


def exchange_day(server_ms):
    if type(server_ms) is not int or not 0 < server_ms < 32503680000000:
        raise TradingError("Missing MEXC server time. Cannot apply daily limits.")
    return server_ms // DAY_MS


def _ensure_days(db):
    db.execute("""CREATE TABLE IF NOT EXISTS mexc_days (
        day INTEGER PRIMARY KEY, floor TEXT, cap TEXT, daily TEXT, loss TEXT,
        opening TEXT, base TEXT, cash TEXT, after_fill INTEGER, stopped INTEGER DEFAULT 0
    )""")


def _closure_day(server_ms, sampled_at):
    day = exchange_day(server_ms)
    age = time.monotonic() - sampled_at if type(sampled_at) in (int, float) else -1
    # Include the entire clock request and round the millisecond sample up.
    if not (0 <= age <= 1 and age * 1000 + 1 < DAY_MS - server_ms % DAY_MS):
        raise TradingError("MEXC server time expired. Retry manual verification.")
    return day


def verify_closed(profile, key, ticket, confirmation, *, server_ms=None, sampled_at=None):
    """Manual recovery for lost acknowledgements the venue cannot resolve by client ID."""
    if confirmation != "CLOSED " + ticket.client_id or ticket not in outstanding(profile, key):
        raise TradingError("Verify closure at the exchange and enter CLOSED followed by the client ID.")
    with _journal(profile) as db:
        if db is None:
            raise TradingError("Missing real order journal.")
        db.execute("BEGIN IMMEDIATE")
        if ticket.venue == "MEXC":
            row = db.execute(
                "SELECT filled FROM orders WHERE client_id=?", (ticket.client_id,)
            ).fetchone()
            if row is None or D(row["filled"]) != 0:
                raise TradingError("Known MEXC fills require Check status before closing.")
            # Recovery can precede the first trading session of the UTC day,
            # including immediately after upgrading a profile with a lost ack.
            day = _closure_day(server_ms, sampled_at)
            _ensure_days(db)
            db.execute(
                """INSERT INTO mexc_days(day,stopped) VALUES(?,2)
                   ON CONFLICT(day) DO UPDATE SET stopped=2""",
                (day,),
            )
        if (
            db.execute(
                """UPDATE orders SET status='Operator verified closed', terminal=1
               WHERE client_id=? AND key_hash=? AND terminal=0""",
                (ticket.client_id, _fingerprint(key)),
            ).rowcount
            != 1
        ):
            raise TradingError("Order changed. Check the exchange.")
        if ticket.venue == "MEXC":
            # Roll back both writes if the UTC day became ambiguous during recovery.
            _closure_day(server_ms, sampled_at)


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
            and rows[0]["status"] not in ("Unknown", "Awaiting fills")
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


def record_identity(profile, ticket, order_id):
    """Keep a verified MEXC POST identity even if the status request fails."""
    if ticket.venue != "MEXC" or not _valid_id(order_id):
        raise TradingError("Invalid exchange order identity.")
    with _journal(profile) as db:
        if db is None:
            raise TradingError("Missing real order journal.")
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM orders WHERE client_id=? AND terminal=0 AND status='Unknown'",
            (ticket.client_id,),
        ).fetchone()
        if not row or _ticket(row) != ticket or row["order_id"] not in ("", order_id):
            raise TradingError("Order changed. Check the exchange.")
        db.execute("UPDATE orders SET order_id=? WHERE client_id=?", (order_id, ticket.client_id))


def _valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value)


def _validate_report(ticket, report):
    if not (
        isinstance(report, Report)
        and _valid_id(report.order_id)
        and isinstance(report.filled, D)
        and report.filled.is_finite()
        and 0 <= report.filled <= ticket.qty
        and (
            report.quote is None
            or (
                isinstance(report.quote, D)
                and report.quote.is_finite()
                and report.quote >= 0
                and bool(report.quote) == bool(report.filled)
            )
        )
        and type(report.terminal) is bool
        and isinstance(report.status, str)
        and re.fullmatch(r"[a-zA-Z0-9_ -]{1,45}", report.status)
        and report.status != "Awaiting fills"
    ):
        raise TradingError("Inconsistent order response. Check the exchange.")


def _known_quote(row):
    # The 0.4 journal has neither column. A quote must have a valid quantity basis.
    columns = row.keys()
    total = row["quote"] if "quote" in columns else None
    if total is None:
        return None, None
    quote = D(total)
    basis = D(row["quote_filled"] if "quote_filled" in columns else row["filled"])
    if not (
        basis.is_finite()
        and 0 <= basis <= D(row["filled"])
        and quote.is_finite()
        and quote >= 0
        and bool(quote) == bool(basis)
    ):
        raise TradingError("Invalid quote totals in the journal. Check the exchange.")
    return quote, basis


@accounting_precision
def reconcile(profile, ticket, report, *, fills=None):
    _validate_report(ticket, report)
    with _journal(profile) as db:
        if db is None:
            raise TradingError("Missing real order journal. Check the exchange.")
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM orders WHERE client_id=?", (ticket.client_id,)).fetchone()
        if not (
            row
            and _ticket(row) == ticket
            and row["terminal"] == 0
            and row["order_id"] in ("", report.order_id)
            and 0 <= D(row["filled"]) <= report.filled
        ):
            raise TradingError("Inconsistent order response. Check the exchange.")
        awaiting = ticket.venue == "MEXC" and report.filled > 0 and fills is None
        if row["status"] == "Awaiting fills" and (
            not report.terminal or report.filled != D(row["filled"])
        ):
            raise TradingError("MEXC changed a final order. Check the exchange.")
        quote = report.quote
        if fills is not None:
            if ticket.venue != "MEXC" or not isinstance(fills, tuple):
                raise TradingError("Unexpected trade history.")
            quote = _merge_fills(db, ticket, report, fills)

        # Preserve the quantity a known total describes. After more fills it
        # becomes a strict lower bound until a new total or trade list arrives.
        columns = row.keys()
        if "quote" not in columns:
            db.execute("ALTER TABLE orders ADD COLUMN quote TEXT")
        if "quote_filled" not in columns:
            db.execute("ALTER TABLE orders ADD COLUMN quote_filled TEXT")
        quote_filled = report.filled if quote is not None else None
        previous, previous_filled = _known_quote(row)
        stale_quote = False
        if previous is not None:
            if quote is None:
                quote, quote_filled = previous, previous_filled
            elif report.filled == previous_filled:
                if quote != previous:
                    raise TradingError("MEXC changed order quote totals.")
            elif quote <= previous:
                if fills is not None or ticket.venue != "MEXC" or report.filled <= D(row["filled"]):
                    raise TradingError("MEXC quote total did not increase with fills.")
                # Keep the larger verified quantity and the old gross basis.
                # Commit this evidence before refusing the inconsistent report.
                stale_quote = True
                quote, quote_filled = previous, previous_filled
                report = replace(report, terminal=False, status="Check status")
        db.execute(
            """UPDATE orders SET order_id=?, filled=?, status=?, terminal=?, quote=?, quote_filled=?
               WHERE client_id=?""",
            (
                report.order_id,
                str(report.filled),
                "Awaiting fills" if awaiting and report.terminal else report.status,
                int(report.terminal and not awaiting),
                str(quote) if quote is not None else None,
                str(quote_filled) if quote_filled is not None else None,
                ticket.client_id,
            ),
        )
    if stale_quote:
        raise TradingError("MEXC quote total did not increase with fills.")


def _has_table(db, name):
    return (
        db is not None
        and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        is not None
    )


@accounting_precision
def _settlement(db, row):
    if row["venue"] != "MEXC" or not _has_table(db, "mexc_fills"):
        return ""
    fills = _fills(db, row["client_id"])
    if not fills:
        return ""
    fees = {}
    qty = quote = D(0)
    for fill in fills.values():
        qty += fill.qty
        quote += fill.quote
        fees[fill.fee_asset] = fees.get(fill.fee_asset, D(0)) + fill.fee
    paid = ", ".join(f"{value:f} {asset}" for asset, value in sorted(fees.items()))
    return f"\n    {len(fills)} fills, average {quote / qty:.12f}, {quote:f} USDT gross, fees {paid}"


def history(profile):
    with _journal(profile) as db:
        if db is None:
            return ""
        return "\n".join(
            f"{row['venue']} {row['side']} {row['qty']} at {row['price']}  /  "
            f"{row['status']}  /  filled {row['filled']} FIRO  /  {row['client_id']}"
            + _settlement(db, row)
            for row in db.execute("SELECT * FROM orders ORDER BY terminal, rowid DESC LIMIT 10")
        )


def new_id():
    return "FD" + os.urandom(12).hex()
