"""Real FIRO/USDT order invariants and crash recovery, separate from the simulator."""

import hashlib
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal as D

from .model import TRADING_VENUES, Rules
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


_SETTLING = ("Awaiting fills", "Awaiting fee")


def pending(profile):
    """Give a potentially live order priority over a closed one missing trades."""
    with _journal(profile) as db:
        rows = _unresolved(db) if db is not None else ()
        return _ticket(min(rows, key=lambda row: row["status"] in _SETTLING)) if rows else None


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
        return report


def can_verify(profile, ticket):
    """A known execution cannot be replaced by a manual closure attestation."""
    with _journal(profile) as db:
        row = (
            db
            and db.execute(
                "SELECT filled,order_id FROM orders WHERE client_id=? AND terminal=0",
                (ticket.client_id,),
            ).fetchone()
        )
        return bool(
            row and D(row["filled"]) == 0 and not (ticket.venue == "Biconomy" and row["order_id"])
        )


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


def _fills(db, ledger, client_id):
    return {
        row[0]: Fill(row[0], row[1], D(row[2]), D(row[3]), D(row[4]), D(row[5]), row[6], bool(row[7]))
        for row in db.execute(
            f"""SELECT trade_id,time_ms,price,qty,quote,fee,fee_asset,maker FROM {ledger.fills}
               WHERE client_id=? ORDER BY time_ms,trade_id""",
            (client_id,),
        )
    }


def _merge_fills(db, ticket, report, fills):
    """Match a complete per-order trade snapshot. Never infer a price from the limit."""
    ledger = Ledger(ticket.venue)
    _ensure_fills(db, ledger)
    prior = _fills(db, ledger, ticket.client_id)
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
            raise TradingError(f"Invalid {ticket.venue} execution. Verify trades at the exchange.")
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
    return quote


# V3 validation failures for limit price, amount or available balance only.
BICONOMY_CREATE_REFUSALS = frozenset(
    {400004, 400005, 400100, 400101, 400108, 400109, 400110, 400111, 400112}
)
DAY_MS = 86_400_000


def exchange_day(server_ms):
    if type(server_ms) is not int or not 0 < server_ms < 32503680000000:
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
    if confirmation != "CLOSED " + ticket.client_id or ticket not in outstanding(profile, key):
        raise TradingError("Verify closure at the exchange and enter CLOSED followed by the client ID.")
    with _journal(profile) as db:
        if db is None:
            raise TradingError("Missing real order journal.")
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM orders WHERE client_id=?", (ticket.client_id,)).fetchone()
        if row is None or _ticket(row) != ticket or D(row["filled"]) != 0:
            raise TradingError(f"Known {ticket.venue} fills require Check status before closing.")
        if ticket.venue == "Biconomy" and row["order_id"]:
            raise TradingError("Look up the known Biconomy order before closing.")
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
               WHERE client_id=? AND key_hash=? AND terminal=0""",
                (day, ticket.client_id, _fingerprint(key)),
            ).rowcount
            != 1
        ):
            raise TradingError("Order changed. Check the exchange.")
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
            and rows[0]["status"] not in ("Unknown", *_SETTLING)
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
    _close_unacknowledged(profile, ticket, "Not sent")


def mark_rejected(profile, ticket, code):
    """Record a definitive creation refusal without fabricating an exchange ID."""
    if ticket.venue != "Biconomy" or type(code) is not int or code not in BICONOMY_CREATE_REFUSALS:
        raise TradingError("Unconfirmed order rejection.")
    _close_unacknowledged(profile, ticket, f"Rejected {code}")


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


def record_identity(profile, ticket, order_id):
    """Keep a verified exchange POST identity even if the status request fails."""
    if not _valid_id(order_id):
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
        _check_identity(db, ticket, order_id)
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


def check_trade_totals(profile, ticket, report, trades, *, changed=False):
    """Keep stronger evidence from distinct, validated trades before refusing a mismatch."""
    qty = sum((f.qty for f in trades), D(0))
    gross = sum((f.quote for f in trades), D(0))
    paid = sum((f.fee for f in trades), D(0)) if ticket.venue == "Biconomy" else None
    more = report.filled < qty <= ticket.qty
    if profile is not None and (changed or more or (paid is not None and paid > report.fee)):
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
    return (
        qty == report.filled
        and (report.quote is None or gross == report.quote)
        and (paid is None or paid == report.fee)
    )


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
            quote = _merge_fills(db, ticket, report, fills)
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
    fills = _fills(db, Ledger(ticket.venue), ticket.client_id)
    if sum(f.qty for f in fills.values()) != D(row["filled"]):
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


def _has_table(db, name):
    return (
        db is not None
        and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        is not None
    )


def _fill_totals(fills):
    fees = {}
    qty = quote = D(0)
    for fill in fills.values():
        qty += fill.qty
        quote += fill.quote
        fees[fill.fee_asset] = fees.get(fill.fee_asset, D(0)) + fill.fee
    return qty, quote, tuple(sorted(fees.items()))


@accounting_precision
def _settlement(db, row):
    ledger = Ledger(row["venue"])
    if not _has_table(db, ledger.fills):
        return ""
    fills = _fills(db, ledger, row["client_id"])
    if not fills:
        return ""
    qty, quote, fees = _fill_totals(fills)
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

    @property
    def awaiting_settlement(self):
        return self.status in _SETTLING

    @property
    def possibly_live(self):
        return not self.terminal and not self.awaiting_settlement


def order_cursor(profile) -> int:
    """Capture a session boundary in the append-only order list."""
    with _journal(profile) as db:
        if db is None:
            return 0
        return db.execute("SELECT COALESCE(MAX(rowid),0) FROM orders").fetchone()[0]


def _dashboard_row(db, ledger, row):
    ticket = _ticket(row)
    status, terminal, filled = row["status"], row["terminal"], D(row["filled"])
    if (
        terminal not in (0, 1)
        or not filled.is_finite()
        or not 0 <= filled <= ticket.qty
        or (status in _SETTLING and (terminal or not filled))
    ):
        raise TradingError("Invalid real order state. Check the exchange.")
    fees, gross = (), None
    if status == "Operator verified closed":
        filled = None
    elif terminal and not filled:
        gross = D(0)
    elif terminal and ledger is not None:
        # Older orders may have no trades. Never estimate proceeds from the limit
        # price or use a partial trade list as the final value for a receipt.
        fills = _fills(db, ledger, ticket.client_id)
        if fills:
            qty, quote, paid = _fill_totals(fills)
            if qty == filled:
                gross = quote
                fees = tuple((asset, value) for asset, value in paid if value)
    return OrderRow(
        row["rowid"],
        ticket.venue,
        ticket.side,
        ticket.price,
        ticket.qty,
        filled,
        status,
        bool(terminal),
        ticket.client_id,
        row["order_id"],
        fees,
        gross,
    )


@accounting_precision
def dashboard_orders(profile, venue, *, since=None) -> tuple[OrderRow, ...]:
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
        return tuple(_dashboard_row(db, ledger if has_fills else None, row) for row in rows)


def history(profile):
    with _journal(profile) as db:
        if db is None:
            return ""
        return "\n".join(
            f"{row['venue']} {row['side']} {row['qty']} at {row['price']}  /  "
            f"{row['status']}  /  "
            + (
                "fill unknown"
                if row["status"] == "Operator verified closed"
                else f"filled {row['filled']} FIRO"
            )
            + f"  /  {row['client_id']}"
            + (f"  /  order {row['order_id']}" if row["order_id"] else "")
            + _settlement(db, row)
            for row in db.execute("SELECT * FROM orders ORDER BY terminal, rowid DESC LIMIT 10")
        )


def new_id():
    return "FD" + os.urandom(12).hex()
