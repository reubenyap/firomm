"""Real FIRO/USDT order invariants and crash recovery, separate from the simulator."""

import hashlib
import os
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal as D
from itertools import groupby

from .model import TRADING_VENUES, Book, Rules
from .risk import accounting_precision, positive
from .store import _connect
from .strategy import external
from .venues import local_path


class TradingError(ValueError):
    """Fixed text safe to show to an operator."""


class MissingOrders(TradingError):
    """An otherwise valid open-order snapshot omitted these expected quotes."""

    def __init__(self, tickets):
        super().__init__(
            f"A {tickets[0].venue} quote left the open orders list. Checking its final status."
        )
        self.tickets = tickets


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
    # Display-only snapshot. Order validation uses the verified market fields.
    depth: Book | None = field(default=None, compare=False, repr=False)
    # Venue-specific price and value constraints from this account check.
    check_order_limits: Callable[["Ticket"], None] | None = None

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

    def display_book(self, venue: str, checked_at: float) -> Book:
        """Show depth only when its top levels match this account check."""
        bids, asks = ((self.bid, self.bid_qty),), ((self.ask, self.ask_qty),)
        book = self.depth
        if book and book.venue == venue and book.bids[:1] == bids and book.asks[:1] == asks:
            return book
        return Book(venue, bids, asks, int(checked_at * 1000))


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
            self.venue in TRADING_VENUES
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
    fee: D | None = None  # Biconomy reports a cumulative amount without its asset.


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
                    quote TEXT, quote_filled TEXT, fee TEXT, fee_filled TEXT, closed_day INTEGER
                )""")
                db.execute("CREATE INDEX IF NOT EXISTS orders_by_exchange_id ON orders(venue,order_id)")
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


def foreign(profile, key):
    """Client IDs of the unresolved orders that a key other than this one placed."""
    with _journal(profile) as db:
        if db is None:
            return ()
        mine = _fingerprint(key)
        return tuple(row["client_id"] for row in _unresolved(db) if row["key_hash"] != mine)


def bound(profile, key):
    """The unresolved orders an exchange acknowledged that are bound to this key."""
    with _journal(profile) as db:
        if db is None:
            return ()
        mine = _fingerprint(key)
        return tuple(
            _ticket(row) for row in _unresolved(db) if row["order_id"] and row["key_hash"] == mine
        )


def rebind(profile, ticket, key, order_id):
    """Bind an unresolved order to a key whose signed lookup has just returned that order.

    The caller passes the exchange ID from that lookup. Where the journal already holds
    an ID, it must be the same one. Nothing but the key fingerprint changes.
    """
    rebind_all(profile, key, ((ticket, order_id),))


def rebind_all(profile, key, found):
    """Bind each order to the key that found it under this exchange ID, or bind none."""
    found = tuple(found)
    # Only these two exchanges can look an order up by our client ID.
    if (
        not isinstance(key, str)
        or not key
        or any(
            ticket.venue not in ("MEXC", "NonKYC") or not _valid_id(order_id)
            for ticket, order_id in found
        )
    ):
        raise TradingError("Invalid exchange order identity.")
    with _journal(profile) as db:
        if db is None:
            raise TradingError("Missing real order journal.")
        db.execute("BEGIN IMMEDIATE")
        for ticket, order_id in found:
            row = db.execute(
                "SELECT * FROM orders WHERE client_id=? AND terminal=0", (ticket.client_id,)
            ).fetchone()
            if not row or _ticket(row) != ticket or row["order_id"] not in ("", order_id):
                raise TradingError("Order changed. Check the exchange.")
            _check_identity(db, ticket, order_id)
            db.execute(
                "UPDATE orders SET key_hash=? WHERE client_id=?",
                (_fingerprint(key), ticket.client_id),
            )


def _check_bound(row, key):
    """An order the exchange acknowledged stays with the key it is bound to."""
    if row["key_hash"] != _fingerprint(key):
        # Only MEXC and NonKYC can look an order up by our ID and so accept another key.
        raise TradingError(
            "Use the key this order is tied to, "
            "or let a key of the same account find it with Check status first."
            if row["venue"] in ("MEXC", "NonKYC")
            else "Use the original trading key to reconcile pending orders."
        )


UNVERIFIED_STATUSES = ("Unknown", "Disputed fill", "Check status")
_SETTLING = ("Awaiting fills", "Awaiting fee")
_FILL_STATUSES = (
    *_SETTLING,
    "Disputed fill",
    "FILLED",
    "Filled",
    "PARTIALLY_FILLED",
    "PARTIALLY_CANCELED",
    "Partly Filled",
)
_SETTLEMENT_COLUMNS = ("quote", "quote_filled", "fee", "fee_filled")
# A closed order the operator settled by hand. It keeps the quantity the exchange reported,
# and the journal may hold trades for only part of that quantity, or none.
OPERATOR_SETTLED = "Operator verified fills"
# NonKYC keeps eight decimals, and a FIRO/USDT price times a quantity can have nine. Its
# total and its fee can each be off by less than one unit of the eighth decimal, so the
# gross they leave differs from the product by less than two.
NONKYC_ROUNDING = D("0.00000002")
# One unit of that eighth decimal. A fee that NonKYC rounded exceeds the exact fee by no more.
NONKYC_FEE_ROUNDING = D("0.00000001")


def pending(profile):
    """Give a potentially live order priority over a closed one missing trades."""
    with _journal(profile) as db:
        rows = _unresolved(db) if db is not None else ()
        return _ticket(min(rows, key=lambda row: row["status"] in _SETTLING)) if rows else None


def last_report(profile, ticket):
    """Read reconciliation state, including conservative bounds from disputed trades."""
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
        terminal = row["status"] in _SETTLING
        if terminal and not filled:
            raise TradingError("Invalid final order in the journal. Check the exchange.")
        quote, basis = _known_quote(row)
        fee, fee_basis = _known_fee(row)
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
            fee if fee_basis == filled else None,
        )
        _validate_report(ticket, report)
        _check_identity(db, ticket, report.order_id)
        return report


def _manual_closure_row(db, ticket):
    """Require a consistent, unexecuted ticket both before and during closure."""
    row = db.execute(
        "SELECT * FROM orders WHERE client_id=? AND terminal=0", (ticket.client_id,)
    ).fetchone()
    if not row or _ticket(row) != ticket:
        raise TradingError("Order changed. Check the exchange.")
    columns = row.keys()
    # A damaged quantity must not outweigh an execution amount, fee, or actual trade.
    if (
        D(row["filled"]) != 0
        or row["status"] in _FILL_STATUSES
        or any(
            D(row[name]) != 0
            for name in _SETTLEMENT_COLUMNS
            if name in columns and row[name] is not None
        )
    ):
        raise TradingError(f"Known {ticket.venue} fills require Check status before closing.")
    if row["order_id"]:
        if ticket.venue == "Biconomy":
            raise TradingError("Look up the known Biconomy order before closing.")
        _check_identity(db, ticket, row["order_id"])
    # Client IDs identify a single journal ticket across all venues.
    if (
        _has_table(db, "trade_evidence")
        and db.execute(
            "SELECT 1 FROM trade_evidence WHERE client_id=? LIMIT 1", (ticket.client_id,)
        ).fetchone()
    ):
        raise TradingError(f"Known {ticket.venue} fills require Check status before closing.")
    for venue in TRADING_VENUES:
        table = Ledger(venue).fills
        if (
            _has_table(db, table)
            and db.execute(
                f"SELECT 1 FROM {table} WHERE client_id=? LIMIT 1", (ticket.client_id,)
            ).fetchone()
        ):
            raise TradingError(f"Known {ticket.venue} fills require Check status before closing.")
    return row


def can_verify(profile, ticket):
    """A known execution cannot be replaced by a manual closure attestation."""
    try:
        with _journal(profile) as db:
            if db is None:
                return False
            _manual_closure_row(db, ticket)
    except TradingError:
        return False
    return True


class Ledger:
    """Fixed table names keep the existing MEXC journal and isolate exchange-local IDs."""

    def __init__(self, venue):
        if venue not in TRADING_VENUES:
            raise TradingError("Unknown trading venue.")
        self.venue = venue
        self.days = venue.lower() + "_days"
        self.fills = venue.lower() + "_fills"
        self.balances = venue.lower() + "_balances"


def _ensure_fills(db, ledger):
    # An older profile may be reopened directly into order recovery.
    db.execute(f"""CREATE TABLE IF NOT EXISTS {ledger.fills} (
        seq INTEGER PRIMARY KEY, trade_id TEXT UNIQUE NOT NULL, client_id TEXT NOT NULL, time_ms INTEGER NOT NULL,
        price TEXT NOT NULL, qty TEXT NOT NULL, quote TEXT NOT NULL, fee TEXT NOT NULL,
        fee_asset TEXT NOT NULL, maker INTEGER NOT NULL
    )""")
    # Retain the original MEXC index names on upgrade.
    prefix = "fills" if ledger.venue == "MEXC" else ledger.fills
    db.execute(f"CREATE INDEX IF NOT EXISTS {prefix}_by_order ON {ledger.fills}(client_id)")
    db.execute(f"CREATE INDEX IF NOT EXISTS {prefix}_by_time ON {ledger.fills}(time_ms)")


# A seconds timestamp interpreted as milliseconds would put a real trade in 1970.
# This broad lower bound also protects older journals without a venue clock sample.
_MIN_VENUE_MS = 1_000_000_000_000  # September 2001
_FILL_SKEW_MS = 2_000


def _validate_fill(ticket, fill, seen):
    """Require the same execution evidence on import and when reading the journal."""
    if not (
        isinstance(fill, Fill)
        and _valid_id(fill.trade_id)
        and fill.trade_id not in seen
        and type(fill.time_ms) is int
        and _MIN_VENUE_MS <= fill.time_ms < 32503680000000
        and positive(fill.qty)
        and fill.qty <= ticket.qty
        and positive(fill.price)
        and positive(fill.quote)
        # NonKYC's own gross is booked. Only its rounding may separate it from the product.
        and (
            abs(fill.quote - fill.price * fill.qty) < NONKYC_ROUNDING
            if ticket.venue == "NonKYC"
            else fill.quote == fill.price * fill.qty
        )
        and (fill.price <= ticket.price if ticket.side == "buy" else fill.price >= ticket.price)
        and isinstance(fill.fee, D)
        and fill.fee.is_finite()
        and fill.fee >= 0
        and isinstance(fill.fee_asset, str)
        and re.fullmatch(r"[A-Z0-9._-]{1,24}", fill.fee_asset)
        and type(fill.maker) is bool
        and (not ticket.maker or fill.maker)
    ):
        raise TradingError(f"Invalid {ticket.venue} execution. Verify trades at the exchange.")


_FILL_FIELDS = """f.trade_id, f.time_ms, f.price AS fill_price, f.qty AS fill_qty,
                  f.quote AS fill_quote, f.fee AS fill_fee, f.fee_asset, f.maker AS fill_maker"""


def _read_fills(ticket, rows):
    fills = {}
    for row in rows:
        if row["fill_maker"] not in (0, 1):
            raise TradingError("Invalid execution role in the journal.")
        fill = Fill(
            row["trade_id"],
            row["time_ms"],
            D(row["fill_price"]),
            D(row["fill_qty"]),
            D(row["fill_quote"]),
            D(row["fill_fee"]),
            row["fee_asset"],
            bool(row["fill_maker"]),
        )
        _validate_fill(ticket, fill, fills)
        fills[fill.trade_id] = fill
    return fills


@accounting_precision
def _fills(db, ledger, ticket):
    rows = db.execute(
        f"""SELECT {_FILL_FIELDS} FROM {ledger.fills} f
            WHERE f.client_id=? ORDER BY f.time_ms,f.trade_id""",
        (ticket.client_id,),
    )
    return _read_fills(ticket, rows)


def _check_fill_time(row, fill, server_ms=None):
    # Compare venue clocks, never the operator's local wall clock. Allow for
    # small differences between the time endpoint and the matching engine.
    columns = row.keys() if row is not None else ()
    reserved = row["reserved_ms"] if "reserved_ms" in columns else None
    if reserved is not None and fill.time_ms < reserved - _FILL_SKEW_MS:
        raise TradingError("Execution predates the order. Verify the exchange trade times.")
    if server_ms is not None and not _MIN_VENUE_MS <= fill.time_ms <= server_ms + _FILL_SKEW_MS:
        raise TradingError("Execution time disagrees with the exchange clock.")


def _merge_fills(db, ticket, report, fills, row):
    """Match a complete per-order trade snapshot. Never infer a price from the limit."""
    ledger = Ledger(ticket.venue)
    _ensure_fills(db, ledger)
    _check_trade_evidence(db, ticket, fills)
    prior = _fills(db, ledger, ticket)
    seen = set()
    qty = quote = D(0)
    for fill in fills:
        _validate_fill(ticket, fill, seen)
        _check_fill_time(row, fill)
        seen.add(fill.trade_id)
        qty += fill.qty
        quote += fill.quote
        if fill.trade_id in prior:
            if prior.pop(fill.trade_id) != fill:
                raise TradingError(f"{ticket.venue} changed a recorded fill. Check trade history.")
        else:
            db.execute(
                f"INSERT INTO {ledger.fills} VALUES(NULL,?,?,?,?,?,?,?,?,?)",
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
        raise TradingError(f"{ticket.venue} fills do not match order totals. Retry Check status.")
    if _has_table(db, "trade_evidence"):
        db.execute("DELETE FROM trade_evidence WHERE client_id=?", (ticket.client_id,))
    return quote


# V3 validation failures for limit price, amount or available balance only.
BICONOMY_CREATE_REFUSALS = frozenset(
    {400004, 400005, 400100, 400101, 400108, 400109, 400110, 400111, 400112}
)
DAY_MS = 86_400_000


def exchange_day(server_ms):
    if type(server_ms) is not int or not _MIN_VENUE_MS <= server_ms < 32503680000000:
        raise TradingError("Missing exchange server time. Cannot apply daily limits.")
    return server_ms // DAY_MS


def _ensure_days(db, ledger):
    db.execute(f"""CREATE TABLE IF NOT EXISTS {ledger.days} (
        day INTEGER PRIMARY KEY, floor TEXT, cap TEXT, daily TEXT, loss TEXT,
        opening TEXT, base TEXT, cash TEXT, after_fill INTEGER, stopped INTEGER DEFAULT 0
    )""")


def _check_day(db, ledger, day):
    # A transfer can be confirmed before the first session on a new day.
    for table in (ledger.days, ledger.balances):
        if (
            _has_table(db, table)
            and db.execute(f"SELECT 1 FROM {table} WHERE day > ? LIMIT 1", (day,)).fetchone()
        ):
            raise TradingError(f"{ledger.venue} clock went backwards. Verify server time.")


def _closure_day(server_ms, sampled_at):
    day = exchange_day(server_ms)
    age = time.monotonic() - sampled_at if type(sampled_at) in (int, float) else -1
    # Include the entire clock request and round the millisecond sample up.
    if not (0 <= age <= 1 and age * 1000 + 1 < DAY_MS - server_ms % DAY_MS):
        raise TradingError("Exchange server time expired. Retry manual verification.")
    return day


def verify_closed(profile, key, ticket, confirmation, *, server_ms=None, sampled_at=None):
    """Manual recovery for lost acknowledgements the venue cannot resolve by client ID."""
    if confirmation != "CLOSED " + ticket.client_id or ticket not in outstanding(profile):
        raise TradingError("Verify closure at the exchange and enter CLOSED followed by the client ID.")
    with _journal(profile) as db:
        if db is None:
            raise TradingError("Missing real order journal.")
        # Wait for readers before checking freshness. With a reserved lock,
        # COMMIT could otherwise wait until after the exchange day changed.
        db.execute("BEGIN EXCLUSIVE")
        row = _manual_closure_row(db, ticket)
        # The journal never saw an exchange accept an unacknowledged order, so the key
        # that sent it proves nothing about it and any key may close it. An acknowledged
        # order stays with the key it is bound to.
        if row["order_id"]:
            _check_bound(row, key)
        # Lost acknowledgement recovery can precede the first session of the day.
        day = _closure_day(server_ms, sampled_at)
        ledger = Ledger(ticket.venue)
        _ensure_days(db, ledger)
        _check_day(db, ledger, day)
        db.execute(
            f"""INSERT INTO {ledger.days}(day,stopped) VALUES(?,2)
               ON CONFLICT(day) DO UPDATE SET stopped=2""",
            (day,),
        )
        columns = row.keys()
        if "closed_day" not in columns:
            db.execute("ALTER TABLE orders ADD COLUMN closed_day INTEGER")
        if (
            db.execute(
                """UPDATE orders SET status='Operator verified closed', terminal=1, closed_day=?
               WHERE client_id=? AND (order_id='' OR key_hash=?) AND terminal=0""",
                (day, ticket.client_id, _fingerprint(key)),
            ).rowcount
            != 1
        ):
            raise TradingError("Order changed. Check the exchange.")
        # Roll back both writes if the UTC day became ambiguous during recovery.
        _closure_day(server_ms, sampled_at)


def reserve(profile, ticket, key, allow=None, *, server_ms=None):
    """Commit the exact intent before the first byte of the order can go out."""
    if server_ms is not None:
        exchange_day(server_ms)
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
            and rows[0]["status"] not in ("Unknown", "Disputed fill", *_SETTLING)
        ):
            raise TradingError("Resolve outstanding orders before submitting another.")
        if not _has_column(db, "orders", "reserved_ms"):
            db.execute("ALTER TABLE orders ADD COLUMN reserved_ms INTEGER")
        db.execute(
            """INSERT INTO orders(client_id,venue,side,price,qty,maker,key_hash,created,reserved_ms)
                      VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                ticket.client_id,
                ticket.venue,
                ticket.side,
                str(ticket.price),
                str(ticket.qty),
                int(ticket.maker),
                _fingerprint(key),
                int(time.time()),
                server_ms,
            ),
        )


def mark_unsent(profile, ticket):
    """Close only a new local intent that never reached the order transport."""
    _close_unacknowledged(profile, ticket, "Not sent")


def mark_rejected(profile, ticket, code):
    """Record a definitive creation refusal without fabricating an exchange ID."""
    if ticket.venue != "Biconomy" or type(code) is not int or code not in BICONOMY_CREATE_REFUSALS:
        raise TradingError("Unconfirmed order rejection.")
    _close_unacknowledged(profile, ticket, f"Rejected {code}")


# The transport marks a create refused for the same client errors. This copy decides what may
# close a reservation. A timeout, 408, 409, 425, 429 or a server error never does.
REFUSED_CREATE_STATUSES = frozenset({400, 401, 403, 404, 405, 406, 410, 411, 413, 414, 415, 422})


def mark_refused(profile, ticket, status):
    """Record a create that MEXC or NonKYC answered with a client error instead of an order."""
    if (
        ticket.venue not in ("MEXC", "NonKYC")
        or type(status) is not int
        or status not in REFUSED_CREATE_STATUSES
    ):
        raise TradingError("Unconfirmed order rejection.")
    _close_unacknowledged(profile, ticket, f"Rejected HTTP {status}")


def _close_unacknowledged(profile, ticket, status):
    with _journal(profile) as db:
        if (
            db is None
            or db.execute(
                """UPDATE orders SET status=?, terminal=1
               WHERE client_id=? AND venue=? AND order_id='' AND status='Unknown'
               AND terminal=0 AND filled='0'""",
                (status, ticket.client_id, ticket.venue),
            ).rowcount
            != 1
        ):
            raise TradingError("Cannot confirm unused reservation. Check the exchange.")


def _check_identity(db, ticket, order_id):
    if db.execute(
        "SELECT 1 FROM orders WHERE venue=? AND order_id=? AND client_id<>?",
        (ticket.venue, order_id, ticket.client_id),
    ).fetchone():
        raise TradingError("Exchange order ID already belongs to a different ticket.")


def record_identity(profile, ticket, order_id, *, disputed_quote=None, disputed_fee=None):
    """Keep an identified order and any fill evidence without a known quantity."""
    if not _valid_id(order_id):
        raise TradingError("Invalid exchange order identity.")
    with _journal(profile) as db:
        if db is None:
            raise TradingError("Missing real order journal.")
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM orders WHERE client_id=? AND terminal=0",
            (ticket.client_id,),
        ).fetchone()
        if not row or _ticket(row) != ticket or row["order_id"] not in ("", order_id):
            raise TradingError("Order changed. Check the exchange.")
        _check_identity(db, ticket, order_id)
        if disputed_quote is None and disputed_fee is None:
            if row["status"] != "Unknown":
                raise TradingError("Order changed. Check the exchange.")
            db.execute("UPDATE orders SET order_id=? WHERE client_id=?", (order_id, ticket.client_id))
            return
        if row["status"] == "Awaiting fee" or (disputed_fee and ticket.venue != "Biconomy"):
            raise TradingError("Invalid execution evidence.")
        # Zero means a fill status or fee was present without a usable gross. Never
        # invent a FIRO quantity from a dollar amount or assume the limit price.
        columns = row.keys()
        bounds = []
        for name, value in (("disputed_quote", disputed_quote), ("disputed_fee", disputed_fee)):
            if value is not None and (not value.is_finite() or value < 0):
                raise TradingError("Invalid execution evidence.")
            if name not in columns:
                db.execute(f"ALTER TABLE orders ADD COLUMN {name} TEXT")
            elif row[name] is not None:
                value = max(value or D(0), D(row[name]))
            bounds.append(str(value or D(0)))
        db.execute(
            """UPDATE orders SET order_id=?, disputed_quote=?, disputed_fee=?, status='Disputed fill'
               WHERE client_id=?""",
            (order_id, *bounds, ticket.client_id),
        )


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
        and (
            report.fee is None
            or (
                ticket.venue == "Biconomy"
                and isinstance(report.fee, D)
                and report.fee.is_finite()
                and report.fee >= 0
                and (not report.fee or report.filled > 0)
            )
        )
        and type(report.terminal) is bool
        and isinstance(report.status, str)
        and re.fullmatch(r"[a-zA-Z0-9_ -]{1,45}", report.status)
        and report.status not in _SETTLING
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


def _known_fee(row):
    columns = row.keys()
    if "fee" not in columns or row["fee"] is None:
        return None, None
    fee, basis = D(row["fee"]), D(row["fee_filled"])
    if not (
        row["venue"] == "Biconomy"
        and fee.is_finite()
        and fee >= 0
        and basis.is_finite()
        and 0 <= basis <= D(row["filled"])
        and (not fee or basis)
    ):
        raise TradingError("Invalid Biconomy fee in the journal. Check the exchange.")
    return fee, basis


def _merge_fee(row, filled, fee, *, settling):
    fee_filled = filled if fee is not None else None
    prior_fee, prior_basis = _known_fee(row)
    # Keep the largest observed cumulative fee even on an inconsistent
    # retry. A later zero must never remove the currency confirmation.
    changed_fee = False
    if prior_fee is not None:
        if fee is None:
            fee, fee_filled = prior_fee, prior_basis
        elif fee < prior_fee or (prior_basis == filled and fee != prior_fee):
            if settling:
                raise TradingError("Biconomy changed the cumulative fee. Check trade history.")
            changed_fee = True
            if fee < prior_fee:
                fee, fee_filled = prior_fee, prior_basis
    return fee, fee_filled, changed_fee


def _trade_evidence(db, ticket):
    if not _has_table(db, "trade_evidence"):
        return {}, set()
    rows = db.execute(
        f"""SELECT {_FILL_FIELDS}, f.conflicted FROM trade_evidence f
            WHERE f.venue=? AND f.client_id=? ORDER BY f.time_ms,f.trade_id""",
        (ticket.venue, ticket.client_id),
    ).fetchall()
    if any(row["conflicted"] not in (0, 1) for row in rows):
        raise TradingError("Invalid execution evidence in the journal.")
    return _read_fills(ticket, rows), {r["trade_id"] for r in rows if r["conflicted"]}


def _combine_trade_evidence(prior, fill):
    """Retain immutable execution facts and monotonic fee floors."""
    conflict = any(
        getattr(prior, name) != getattr(fill, name)
        for name in ("time_ms", "price", "qty", "quote", "maker")
    ) or (prior.fee > 0 and fill.fee > 0 and prior.fee_asset != fill.fee_asset)
    strongest = max((prior, fill), key=lambda f: (f.qty, f.quote))
    paid = prior if prior.fee >= fill.fee else fill
    return replace(strongest, fee=paid.fee, fee_asset=paid.fee_asset), conflict


def _remember_trade_evidence(profile, ticket, fills, conflicts):
    """Commit observations separately from settled account activity."""
    with _journal(profile) as db:
        if db is None:
            raise TradingError("Missing real order journal.")
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM orders WHERE client_id=?", (ticket.client_id,)).fetchone()
        if not row or _ticket(row) != ticket or row["terminal"] != 0 or not _valid_id(row["order_id"]):
            raise TradingError("Order changed. Check the exchange.")
        _check_identity(db, ticket, row["order_id"])
        db.execute("""CREATE TABLE IF NOT EXISTS trade_evidence (
            venue TEXT NOT NULL, trade_id TEXT NOT NULL, client_id TEXT NOT NULL,
            time_ms INTEGER NOT NULL, price TEXT NOT NULL, qty TEXT NOT NULL,
            quote TEXT NOT NULL, fee TEXT NOT NULL, fee_asset TEXT NOT NULL,
            maker INTEGER NOT NULL, conflicted INTEGER NOT NULL,
            PRIMARY KEY(venue,trade_id)
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS evidence_by_order ON trade_evidence(client_id)")
        known, disputed = _trade_evidence(db, ticket)
        blocked = set()
        ledger = Ledger(ticket.venue)
        settled_fills = _fills(db, ledger, ticket) if _has_table(db, ledger.fills) else {}
        for fill in fills:
            _validate_fill(ticket, fill, ())
            _check_fill_time(row, fill)
            owner = db.execute(
                "SELECT client_id FROM trade_evidence WHERE venue=? AND trade_id=?",
                (ticket.venue, fill.trade_id),
            ).fetchone()
            settled = None
            if _has_table(db, ledger.fills):
                settled = db.execute(
                    f"SELECT client_id FROM {ledger.fills} WHERE trade_id=?", (fill.trade_id,)
                ).fetchone()
            if (owner and owner["client_id"] != ticket.client_id) or (
                settled and settled["client_id"] != ticket.client_id
            ):
                blocked.add(fill.trade_id)
                continue
            if fill.trade_id in known:
                fill, conflict = _combine_trade_evidence(known[fill.trade_id], fill)
                if conflict:
                    disputed.add(fill.trade_id)
            if fill.trade_id in settled_fills:
                previous = settled_fills[fill.trade_id]
                # Keep a booked commission through a stale, lower reading. The
                # unmodified page must still match this evidence before settlement.
                fill, conflict = _combine_trade_evidence(previous, fill)
                if conflict or fill != previous:
                    disputed.add(fill.trade_id)
            if fill.trade_id in conflicts:
                disputed.add(fill.trade_id)
            db.execute(
                """INSERT INTO trade_evidence VALUES(?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(venue,trade_id) DO UPDATE SET
                   time_ms=excluded.time_ms,price=excluded.price,qty=excluded.qty,
                   quote=excluded.quote,fee=excluded.fee,fee_asset=excluded.fee_asset,
                   maker=excluded.maker,conflicted=excluded.conflicted""",
                (
                    ticket.venue,
                    fill.trade_id,
                    ticket.client_id,
                    fill.time_ms,
                    str(fill.price),
                    str(fill.qty),
                    str(fill.quote),
                    str(fill.fee),
                    fill.fee_asset,
                    int(fill.maker),
                    int(fill.trade_id in disputed),
                ),
            )
        known, disputed = _trade_evidence(db, ticket)
        for key, fill in settled_fills.items():
            if key in known and known[key] != fill:
                disputed.add(key)
            else:
                known[key] = fill
        return (known, disputed), blocked


def _check_trade_evidence(db, ticket, fills):
    known, conflicts = _trade_evidence(db, ticket)
    if conflicts:
        raise TradingError(f"{ticket.venue} changed an observed trade. Verify trade history.")
    current = {}
    for fill in fills:
        _validate_fill(ticket, fill, current)
        current[fill.trade_id] = fill
        if _has_table(db, "trade_evidence"):
            owner = db.execute(
                "SELECT client_id FROM trade_evidence WHERE venue=? AND trade_id=?",
                (ticket.venue, fill.trade_id),
            ).fetchone()
            if owner and owner["client_id"] != ticket.client_id:
                raise TradingError("Observed trade belongs to a different order.")
    if any(current.get(key) != fill for key, fill in known.items()):
        raise TradingError(f"{ticket.venue} history omits or changes an observed trade.")


class TradeBatch:
    """Keep evidence from damaged pages, but only return complete, matching trades."""

    def __init__(self, profile, ticket):
        self._profile, self._ticket = profile, ticket
        self._reservation = None
        if profile is not None:
            with _journal(profile) as db:
                if db is not None:
                    self._reservation = db.execute(
                        "SELECT * FROM orders WHERE client_id=?", (ticket.client_id,)
                    ).fetchone()
        self._trades = {}
        self._conflicts = set()
        self._known = {}
        self._complete = True

    def collect(self, rows, parse, *, limit, server_ms):
        exchange_day(server_ms)
        if not isinstance(rows, list):
            self._complete = False
            return
        if limit is not None and len(rows) > limit:
            self._complete = False
        finished = False
        try:
            # Transport bounds response bytes. Oversized venue pages still
            # contribute evidence, even though this attempt cannot settle.
            for row in rows:
                try:
                    fill = parse(row)
                    _validate_fill(self._ticket, fill, ())
                    _check_fill_time(self._reservation, fill, server_ms)
                except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError):
                    self._complete = False
                    continue
                key = fill.trade_id
                if key in self._trades:
                    self._complete = False
                    fill, conflict = _combine_trade_evidence(self._trades[key], fill)
                    if conflict:
                        self._conflicts.add(key)
                self._trades[key] = fill
            finished = True
        finally:
            self._complete &= finished
            # A later page or parser failure must not erase this prefix.
            self._remember()

    def _remember(self):
        if self._profile is None:
            self._known = self._trades.copy()
            return
        try:
            (self._known, conflicts), blocked = _remember_trade_evidence(
                self._profile, self._ticket, self._trades.values(), self._conflicts
            )
        except TradingError:
            self._complete = False
            raise
        self._conflicts |= conflicts
        if blocked:
            self._complete = False
            for key in blocked:
                self._trades.pop(key, None)

    def verified(self, report, *, changed=False):
        self._remember()
        profile, ticket = self._profile, self._ticket
        trades = self._trades.values()
        known = self._known.values()
        qty = sum((f.qty for f in known), D(0))
        gross = sum((f.quote for f in known), D(0))
        paid = sum((f.fee for f in known), D(0)) if ticket.venue == "Biconomy" else None
        more = report.filled < qty <= ticket.qty
        higher_fee = paid is not None and (report.fee is None or paid > report.fee)
        if profile is not None and (changed or more or higher_fee):
            # Record a bound, never settle from a contradictory list. The next
            # lookup and trade list must independently agree before release.
            evidence = replace(
                report,
                filled=qty if more else report.filled,
                quote=gross if more else report.quote,
                fee=paid,
            )
            if ticket.venue == "MEXC":
                # MEXC normally retries fills from the saved final report alone.
                # Contradictory trades require a fresh order lookup as well.
                evidence = replace(evidence, terminal=False, status="Check status")
            reconcile(profile, ticket, evidence)
        if (
            self._complete
            and not self._conflicts
            and self._trades == self._known
            and not changed
            and qty == report.filled
            and (report.quote is None or gross == report.quote)
            and (paid is None or paid == report.fee)
        ):
            return tuple(trades)
        return None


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
            and 0 <= D(row["filled"]) <= ticket.qty
        ):
            raise TradingError("Inconsistent order response. Check the exchange.")
        _check_identity(db, ticket, report.order_id)
        if row["status"] == "Awaiting fee":
            raise TradingError("Confirm the outstanding fee currency on Biconomy.")
        previous_qty = D(row["filled"])
        was_closed = row["status"] == "Awaiting fills"
        regressed = report.filled < previous_qty
        changed_final = was_closed and (not report.terminal or report.filled != previous_qty)
        fee_basis = report.filled
        if changed_final or regressed:
            stronger_bound = (
                ticket.venue == "MEXC"
                and not report.terminal
                and report.status == "Check status"
                and report.filled > previous_qty
            )
            if fills is not None or (ticket.venue not in ("Biconomy", "NonKYC") and not stronger_bound):
                raise TradingError(f"{ticket.venue} changed a final order. Check the exchange.")
            # Closure is uncertain as soon as the same order reappears open,
            # even when its quantity lags. Preserve the higher quantity and
            # its gross. A smaller report can still raise the fee floor.
            if regressed:
                report = replace(
                    report,
                    filled=previous_qty,
                    quote=None,
                    terminal=was_closed and report.terminal,
                    status="Check status",
                )
        awaiting = "Awaiting fills" if report.filled > 0 and fills is None else None
        quote = report.quote
        fee = report.fee
        if fills is not None:
            if not isinstance(fills, tuple):
                raise TradingError("Unexpected trade history.")
            quote = _merge_fills(db, ticket, report, fills, row)
            if ticket.venue == "Biconomy":
                paid = sum((f.fee for f in fills), D(0))
                if fee is not None and fee != paid:
                    raise TradingError("Biconomy trades disagree with the reported fee.")
                fee = paid
                if any(f.fee and f.fee_asset == "UNKNOWN" for f in fills):
                    awaiting = "Awaiting fee"

        # Preserve the quantity a known total describes. After more fills it
        # becomes a strict lower bound until a new total or trade list arrives.
        columns = row.keys()
        if "disputed_quote" in columns and row["disputed_quote"] is not None:
            low_quote = (quote or D(0)) < D(row["disputed_quote"])
            low_fee = "disputed_fee" in columns and (fee or D(0)) < D(row["disputed_fee"] or 0)
            below_bound = low_quote or low_fee
            if (report.terminal and not report.filled) or (fills is not None and below_bound):
                raise TradingError(f"{ticket.venue} executions disagree. Check the order and trades.")
            # Biconomy and NonKYC recheck the order when reading trades. Let
            # matching terminal reports enter the normal Awaiting fills state.
            if not report.terminal or (fills is None and (ticket.venue == "MEXC" or below_bound)):
                report = replace(report, terminal=False, status="Disputed fill")
                if low_quote:
                    quote = None
                if low_fee:
                    fee = None
        if "quote" not in columns:
            db.execute("ALTER TABLE orders ADD COLUMN quote TEXT")
        if "quote_filled" not in columns:
            db.execute("ALTER TABLE orders ADD COLUMN quote_filled TEXT")
        if "fee" not in columns:
            db.execute("ALTER TABLE orders ADD COLUMN fee TEXT")
            db.execute("ALTER TABLE orders ADD COLUMN fee_filled TEXT")
        fee, fee_filled, changed_fee = _merge_fee(row, fee_basis, fee, settling=fills is not None)
        quote_filled = report.filled if quote is not None else None
        previous, previous_filled = _known_quote(row)
        stale_quote = False
        changed_quote = False
        if previous is not None:
            if quote is None:
                quote, quote_filled = previous, previous_filled
            elif report.filled == previous_filled:
                if quote != previous:
                    if (
                        fills is not None
                        or ticket.venue != "Biconomy"
                        or not (report.fee or changed_final)
                    ):
                        raise TradingError(f"{ticket.venue} changed order quote totals.")
                    # Preserve a new fee or a disputed closure even if the gross changed.
                    changed_quote = True
                    quote = previous
            elif quote <= previous:
                if fills is not None or (
                    report.filled <= previous_qty and not (report.fee or changed_final)
                ):
                    raise TradingError(f"{ticket.venue} quote total did not increase with fills.")
                # Keep the larger verified quantity and the old gross basis.
                # Commit this evidence before refusing the inconsistent report.
                stale_quote = True
                quote, quote_filled = previous, previous_filled
                report = replace(report, terminal=False, status="Check status")
        db.execute(
            """UPDATE orders SET order_id=?, filled=?, status=?, terminal=?, quote=?, quote_filled=?,
               fee=?, fee_filled=? WHERE client_id=?""",
            (
                report.order_id,
                str(report.filled),
                awaiting if awaiting and report.terminal else report.status,
                int(report.terminal and not awaiting),
                str(quote) if quote is not None else None,
                str(quote_filled) if quote_filled is not None else None,
                str(fee) if fee is not None else None,
                str(fee_filled) if fee_filled is not None else None,
                ticket.client_id,
            ),
        )
    if regressed:
        raise TradingError("Inconsistent order response. Check the exchange.")
    if changed_final:
        raise TradingError(f"{ticket.venue} changed a final order. Check the exchange.")
    if changed_fee:
        raise TradingError("Biconomy changed the cumulative fee. Check trade history.")
    if changed_quote:
        raise TradingError(f"{ticket.venue} changed order quote totals.")
    if stale_quote:
        raise TradingError(f"{ticket.venue} quote total did not increase with fills.")


def _unverified_fee(db, ticket):
    if ticket.venue != "Biconomy" or not _has_table(db, "biconomy_fills"):
        return None
    row = db.execute("SELECT * FROM orders WHERE client_id=?", (ticket.client_id,)).fetchone()
    if not row or row["terminal"] or row["status"] != "Awaiting fee" or _ticket(row) != ticket:
        return None
    fills = _fills(db, Ledger(ticket.venue), ticket)
    qty, _, _ = _fill_totals(row, fills)
    if qty != D(row["filled"]):
        return None  # An earlier partial snapshot cannot settle the final order.
    return sum(f.fee for f in fills.values() if f.fee_asset == "UNKNOWN") or None


@accounting_precision
def pending_fee(profile, ticket):
    with _journal(profile) as db:
        return _unverified_fee(db, ticket) if db is not None else None


@accounting_precision
def confirm_fee(profile, key, ticket, asset):
    """V3 reports fee amounts without a currency. Only the operator can confirm it."""
    if asset not in ("FIRO", "USDT"):
        raise TradingError("Verify the fee currency on Biconomy.")
    with _journal(profile) as db:
        if db is None:
            raise TradingError("Missing real order journal.")
        db.execute("BEGIN IMMEDIATE")
        if not _unverified_fee(db, ticket) or any(
            row["key_hash"] != _fingerprint(key) or row["status"] not in _SETTLING
            for row in _unresolved(db)
        ):
            raise TradingError("Verify the original key, cancel open orders and check fills first.")
        db.execute(
            "UPDATE biconomy_fills SET fee_asset=? WHERE client_id=? AND fee_asset='UNKNOWN'",
            (asset, ticket.client_id),
        )
        db.execute(
            "UPDATE orders SET status='Fee verified', terminal=1 WHERE client_id=?",
            (ticket.client_id,),
        )


@accounting_precision
def verify_settled(profile, key, ticket, confirmation, *, server_ms=None, sampled_at=None):
    """Manual recovery for an order the exchange closed whose trade list never verifies."""
    if confirmation != "SETTLED " + ticket.client_id or ticket not in outstanding(profile):
        raise TradingError(
            "Verify the fills at the exchange and enter SETTLED followed by the client ID."
        )
    with _journal(profile) as db:
        if db is None:
            raise TradingError("Missing real order journal.")
        # Wait for readers before checking freshness, as for a manual closure.
        db.execute("BEGIN EXCLUSIVE")
        row = db.execute(
            "SELECT * FROM orders WHERE client_id=? AND terminal=0", (ticket.client_id,)
        ).fetchone()
        if not row or _ticket(row) != ticket:
            raise TradingError("Order changed. Check the exchange.")
        # Only the exchange's own final report with a fill qualifies. An order that may
        # still be live needs Check status, and a Biconomy fee has its own confirmation.
        if (
            row["status"] != "Awaiting fills"
            or not _valid_id(row["order_id"])
            or not 0 < D(row["filled"]) <= ticket.qty
        ):
            raise TradingError(
                f"Only a closed {ticket.venue} order that awaits its fills can be settled manually."
            )
        _check_identity(db, ticket, row["order_id"])
        _check_bound(row, key)
        # This can be a later UTC day than the order's own, before any session of that day.
        day = _closure_day(server_ms, sampled_at)
        ledger = Ledger(ticket.venue)
        _ensure_days(db, ledger)
        _check_day(db, ledger, day)
        db.execute(
            f"""INSERT INTO {ledger.days}(day,stopped) VALUES(?,2)
               ON CONFLICT(day) DO UPDATE SET stopped=2""",
            (day,),
        )
        columns = row.keys()
        if "closed_day" not in columns:
            db.execute("ALTER TABLE orders ADD COLUMN closed_day INTEGER")
        if (
            db.execute(
                """UPDATE orders SET status=?, terminal=1, closed_day=?
               WHERE client_id=? AND key_hash=? AND terminal=0""",
                (OPERATOR_SETTLED, day, ticket.client_id, _fingerprint(key)),
            ).rowcount
            != 1
        ):
            raise TradingError("Order changed. Check the exchange.")
        # Read the row as every later reader will. If its recorded trades contradict it,
        # nothing is kept and the order stays unresolved.
        saved = db.execute("SELECT * FROM orders WHERE client_id=?", (ticket.client_id,)).fetchone()
        _fill_totals(saved, _fills(db, ledger, ticket) if _has_table(db, ledger.fills) else {})
        # Roll back every write if the UTC day became ambiguous during recovery.
        _closure_day(server_ms, sampled_at)


def _has_table(db, name):
    return (
        db is not None
        and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        is not None
    )


def _has_column(db, table, name):
    return any(row["name"] == name for row in db.execute(f"PRAGMA table_info({table})"))


def _consistent_total(qty, total, recorded, *, allow_flat=False):
    """A larger execution quantity increases gross, but its fees can stay flat."""
    prior, basis = recorded
    if prior is None:
        return True
    if qty == basis:
        return total == prior
    if total == prior:
        return allow_flat
    return (qty > basis) == (total > prior)


def _legacy_closure(row):
    # Early MEXC and NonKYC closures had only a quantity. Their settlement
    # columns are absent or still NULL after an upgrade.
    columns = row.keys()
    return row["venue"] in ("MEXC", "NonKYC") and all(
        row[key] is None for key in _SETTLEMENT_COLUMNS if key in columns
    )


def _fill_totals(row, fills):
    fees = {}
    qty = quote = D(0)
    for fill in fills.values():
        _check_fill_time(row, fill)
        qty += fill.qty
        quote += fill.quote
        fees[fill.fee_asset] = fees.get(fill.fee_asset, D(0)) + fill.fee
    filled = D(row["filled"])
    # The operator vouched for the trades of a hand-settled order that the journal lacks.
    settled = row["status"] == OPERATOR_SETTLED and qty < filled
    if row["terminal"] and qty != filled and not settled and (fills or not _legacy_closure(row)):
        raise TradingError("Incomplete settled order. Check the real order journal.")
    # A pending list may precede a later status report. Compare cumulative
    # amounts at their own quantity basis, never as if both reports were final.
    if (
        qty > filled
        or not _consistent_total(qty, quote, _known_quote(row))
        or not _consistent_total(qty, sum(fees.values(), D(0)), _known_fee(row), allow_flat=True)
        or (row["venue"] == "Biconomy" and row["terminal"] and fees.get("UNKNOWN"))
    ):
        raise TradingError("Recorded fills contradict order totals. Check the exchange.")
    return qty, quote, tuple(sorted(fees.items()))


@accounting_precision
def _settlement(db, row):
    ledger = Ledger(row["venue"])
    try:
        fills = _fills(db, ledger, _ticket(row)) if _has_table(db, ledger.fills) else {}
        qty, quote, fees = _fill_totals(row, fills)
    except (ValueError, ArithmeticError, TypeError):
        # A damaged receipt must not hide the controls for a live cancellation.
        return "\n    Inconsistent fill history. Verify trades at the exchange."
    if not fills:
        return ""
    if qty < D(row["filled"]):
        if row["status"] == OPERATOR_SETTLED:
            # Nothing is left to verify here. The operator checked the fills on the exchange.
            return f"\n    Trade records cover {qty:f} of {row['filled']} FIRO."
        return (
            f"\n    Partial records cover {qty:f} of {row['filled']} FIRO. Verify the remaining fills."
        )
    paid = ", ".join(f"{value:f} {asset}" for asset, value in fees)
    count = "1 fill" if len(fills) == 1 else f"{len(fills)} fills"
    average = f"{quote / qty:.12f}".rstrip("0").rstrip(".")
    return f"\n    {count}, average {average}, {quote:f} USDT gross, fees {paid}"


@dataclass(frozen=True)
class OrderRow:
    """Journal state for display only. Terminal means reconciliation is complete."""

    rowid: int
    venue: str
    side: str
    price: D
    qty: D
    filled: D | None
    status: str
    terminal: bool
    client_id: str
    order_id: str
    fees: tuple[tuple[str, D], ...]
    gross: D | None
    conflicting: bool = False

    @property
    def awaiting_settlement(self):
        return self.status in _SETTLING

    @property
    def possibly_live(self):
        return not self.terminal and not self.awaiting_settlement


@dataclass(frozen=True)
class OrderRecord:
    created: int
    order: OrderRow
    fills: tuple[Fill, ...]


def order_cursor(profile) -> int:
    """Capture a session boundary in the append-only order list."""
    with _journal(profile) as db:
        if db is None:
            return 0
        return db.execute("SELECT COALESCE(MAX(rowid),0) FROM orders").fetchone()[0]


def _checked_ticket(row):
    ticket = _ticket(row)
    status, terminal, filled = row["status"], row["terminal"], D(row["filled"])
    if (
        terminal not in (0, 1)
        or not filled.is_finite()
        or not 0 <= filled <= ticket.qty
        or (status in _SETTLING and (terminal or not filled))
    ):
        raise TradingError("Invalid real order state. Check the exchange.")
    return ticket


def _orders_without_fills(db, ledger):
    """Include missing settlements even if the entire venue's fill table is absent."""
    query = "SELECT * FROM orders WHERE venue=? AND terminal=1 AND filled <> '0'"
    if _has_table(db, ledger.fills):
        query += f" AND NOT EXISTS (SELECT 1 FROM {ledger.fills} f WHERE f.client_id=orders.client_id)"
    return db.execute(query, (ledger.venue,))


def _activity_fills(db, ledger, since, after):
    """Validate entire orders, including fills on the other side of the UTC boundary."""
    if db is None:
        return
    # Missing fills have no timestamp to filter on. Check the order side first,
    # even if the balances happen to net to the original amounts.
    for order in _orders_without_fills(db, ledger):
        _checked_ticket(order)
        _fill_totals(order, {})
    if not _has_table(db, ledger.fills):
        return
    # Keep only one order in memory. An orphaned fill must block assessment.
    rows = db.execute(
        f"""SELECT o.*, f.seq, {_FILL_FIELDS}
            FROM {ledger.fills} f LEFT JOIN orders o USING(client_id)
            WHERE f.client_id IN (
                SELECT client_id FROM {ledger.fills} WHERE time_ms >= ? OR seq > ?
            ) ORDER BY f.client_id, f.seq""",
        (since, after),
    )
    for _, group in groupby(rows, key=lambda row: row["client_id"]):
        items = list(group)
        order = items[0]
        if order["venue"] != ledger.venue:
            raise TradingError("Cannot match execution to its order. Check the real order journal.")
        ticket = _checked_ticket(order)
        fills = _read_fills(ticket, items)
        _fill_totals(order, fills)
        for row in items:
            fill = fills[row["trade_id"]]
            if fill.time_ms >= since or row["seq"] > after:
                yield ticket, fill, row["seq"]


@accounting_precision
def _order_record(db, ledger, row, *, strict=True) -> OrderRecord:
    ticket = _checked_ticket(row)
    status, terminal, filled = row["status"], row["terminal"], D(row["filled"])
    fees, gross = (), None
    try:
        fills = _fills(db, ledger, ticket) if ledger else {}
        qty, quote, paid = _fill_totals(row, fills)
    except (ValueError, ArithmeticError, TypeError):
        if strict:
            raise
        # Keep active orders visible during recovery. Suppress suspect totals.
        fills = {}
        filled = None
    else:
        if terminal and qty == filled and status != "Operator verified closed":
            # Older orders may have no trades. Never estimate proceeds from the limit
            # price or use a partial trade list as the final value for a receipt.
            gross = quote
            fees = tuple((asset, value) for asset, value in paid if value)
    order = _display_row(db, row, ticket, filled, fees, gross)
    return OrderRecord(row["created"], order, tuple(fills.values()))


def _conflicting_trades(db, row):
    # The journal retains a high-water mark across pages to prevent premature
    # settlement. Conflicting versions of a trade cannot establish a fill total.
    return (
        not row["terminal"]
        and _has_table(db, "trade_evidence")
        and db.execute(
            """SELECT 1 FROM trade_evidence
               WHERE client_id=? AND venue=? AND conflicted IS NOT 0 LIMIT 1""",
            (row["client_id"], row["venue"]),
        ).fetchone()
        is not None
    )


def _reported_fill(row, filled, conflicting):
    """A reserved quantity of zero is not evidence of a zero fill."""
    if conflicting or row["status"] == "Operator verified closed":
        return None
    if not row["terminal"] and not filled and row["status"] in UNVERIFIED_STATUSES:
        return None
    return filled


def _display_row(db, row, ticket, filled, fees=(), gross=None):
    conflicting = _conflicting_trades(db, row)
    return OrderRow(
        row["rowid"],
        ticket.venue,
        ticket.side,
        ticket.price,
        ticket.qty,
        _reported_fill(row, filled, conflicting),
        row["status"],
        bool(row["terminal"]),
        ticket.client_id,
        row["order_id"],
        fees,
        gross,
        conflicting,
    )


def recovery_rows(profile, venue, *, since=None) -> tuple[OrderRow, ...]:
    """Show outstanding tickets and the latest order per session side without reading fills."""
    with _journal(profile) as db:
        if db is None:
            return ()
        db.execute("BEGIN")
        rows = db.execute(
            """SELECT rowid,* FROM orders WHERE venue=? AND (
                   terminal IS NOT 1 OR rowid IN (
                       SELECT MAX(rowid) FROM orders WHERE venue=? AND rowid>? GROUP BY side
                   )) ORDER BY rowid DESC""",
            (venue, venue, since),
        )
        return tuple(_display_row(db, row, _checked_ticket(row), D(row["filled"])) for row in rows)


@accounting_precision
def dashboard_records(profile, venue, *, since=None) -> tuple[OrderRecord, ...]:
    """Show pending orders plus ten recent closures, or every order after a session cursor."""
    ledger = Ledger(venue)
    with _journal(profile) as db:
        if db is None:
            return ()
        # Keep reports and fills in the same snapshot while the trading thread reconciles.
        db.execute("BEGIN")
        has_fills = _has_table(db, ledger.fills)
        if since is None:
            rows = db.execute(
                """SELECT rowid,* FROM orders WHERE venue=? AND (
                   terminal IS NOT 1 OR rowid IN (
                     SELECT rowid FROM orders WHERE venue=? AND terminal=1 ORDER BY rowid DESC LIMIT 10
                   )) ORDER BY rowid DESC""",
                (venue, venue),
            )
        else:
            rows = db.execute(
                "SELECT rowid,* FROM orders WHERE venue=? AND rowid>? ORDER BY rowid DESC",
                (venue, since),
            )
        return tuple(
            _order_record(db, ledger if has_fills else None, row, strict=False) for row in rows
        )


@dataclass(frozen=True)
class OrderFilter:
    """Order creation times are UTC seconds, unlike exchange fill times in milliseconds."""

    venue: str | None = None
    side: str | None = None
    terminal: bool | None = None
    since: int | None = None
    until: int | None = None
    session: int | None = None


def session_membership(client_ids):
    """Checksum the exact ticket set so a damaged mapping cannot silently change a receipt."""
    return hashlib.sha256("\n".join(sorted(client_ids)).encode()).hexdigest()


def _check_session(db, session):
    error = "Incomplete session. Check individual orders in the full history."
    if not _has_column(db, "sessions", "membership") or not _has_table(db, "session_orders"):
        raise TradingError(error)
    group = db.execute("SELECT venue, membership FROM sessions WHERE id=?", (session,)).fetchone()
    if not group or not group["membership"]:
        raise TradingError(error)
    members = db.execute(
        """SELECT s.client_id, o.venue, o.terminal FROM session_orders s
           LEFT JOIN orders o USING(client_id) WHERE s.session_id=?""",
        (session,),
    )
    ids = []
    for row in members:
        if row["venue"] != group["venue"] or row["terminal"] != 1:
            raise TradingError(error)
        ids.append(row["client_id"])
    if not ids or session_membership(ids) != group["membership"]:
        raise TradingError(error)


def order_records(profile, filters: OrderFilter, *, limit=-1, offset=0):
    """Stream the selected orders and their recorded trades from one local snapshot."""
    with _journal(profile) as db:
        if db is None:
            return
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        available = {}
        for venue in TRADING_VENUES:
            if filters.venue is not None and venue != filters.venue:
                continue
            ledger = Ledger(venue)
            if not _has_table(db, ledger.fills):
                continue
            # A fill without its order has no trustworthy side, status or
            # creation date. Check the selected venues before applying those filters.
            if db.execute(
                f"""SELECT 1 FROM {ledger.fills} f WHERE NOT EXISTS (
                       SELECT 1 FROM orders o WHERE o.client_id=f.client_id AND o.venue=?
                   ) LIMIT 1""",
                (venue,),
            ).fetchone():
                raise TradingError("Cannot match execution to its order. Check the real order journal.")
            available[venue] = ledger
        scope = ""
        if filters.session is not None:
            if not _has_table(db, "sessions") and not _has_table(db, "session_orders"):
                return
            _check_session(db, filters.session)
            scope = "AND client_id IN (SELECT client_id FROM session_orders WHERE session_id=:session)"
        rows = db.execute(
            f"""SELECT rowid,*
               FROM orders
               WHERE (:venue IS NULL OR venue=:venue) AND (:side IS NULL OR side=:side)
                 AND (:terminal IS NULL OR terminal=:terminal)
                 AND (:since IS NULL OR created>=:since) AND (:until IS NULL OR created<:until)
                 {scope}
               ORDER BY rowid DESC LIMIT :limit OFFSET :offset""",
            {**vars(filters), "limit": limit, "offset": offset},
        )
        for row in rows:
            ledger = available.get(row["venue"])
            record = _order_record(db, ledger, row)
            order = record.order
            if not (
                type(row["created"]) is int
                and 0 <= row["created"] < 32503680000
                and isinstance(order.status, str)
                and re.fullmatch(r"[a-zA-Z0-9_ -]{1,45}", order.status)
                and (order.order_id == "" or _valid_id(order.order_id))
            ):
                raise TradingError("Invalid order history. Check the exchange.")
            yield record


def history(profile):
    with _journal(profile) as db:
        if db is None:
            return ""
        db.execute("BEGIN")
        lines = []
        for row in db.execute("SELECT * FROM orders ORDER BY terminal, rowid DESC LIMIT 10"):
            disputed = _conflicting_trades(db, row)
            quantity = _reported_fill(row, D(row["filled"]), disputed)
            filled = "fill unknown" if quantity is None else f"filled {row['filled']} FIRO"
            details = (
                "\n    Conflicting trade history. Verify fills on the exchange."
                if disputed
                else _settlement(db, row)
            )
            lines.append(
                f"{row['venue']} {row['side']} {row['qty']} at {row['price']}  /  "
                f"{row['status']}  /  {filled}  /  {row['client_id']}"
                + (f"  /  order {row['order_id']}" if row["order_id"] else "")
                + details
            )
        return "\n".join(lines)


def new_id():
    return "FD" + os.urandom(12).hex()
