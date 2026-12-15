"""Public NonKYC FIRO/USDT subscriptions. Only current trades reach the simulator."""

import json
import re
import time
from dataclasses import replace
from datetime import datetime
from decimal import Decimal as D
from threading import Event, Lock, Thread

from websockets.exceptions import InvalidStatus, WebSocketException
from websockets.sync.client import connect

from . import offline, venues
from .model import MAX_FEED_AGE, LiveTrade, Rules
from .nonkyc_http import NonKycError, defer_reads, public_get
from .reads import _retry_after, wait_retry

_HOST = "ws.nonkyc.io"
_SYMBOL = "FIRO/USDT"
_LIMIT = 100
_MAX_FRAME = 256 * 1024


def _ms():
    return int(time.monotonic() * 1000)


def _rules(row, server):
    if (
        row["symbol"] != _SYMBOL
        or row["primaryTicker"] != "FIRO"
        or row["isActive"] is not True
        or any(row[k] is not False for k in ("isPaused", "pauseBuys", "pauseSells"))
        or venues._integer(row.get("tradingStartsAt", 0)) > server
        or any(row.get(k, "") not in ("", "0") for k in ("minAllowedPrice", "maxAllowedPrice"))
        or any(
            type(row[k]) is not int or not 0 <= row[k] <= 12
            for k in ("priceDecimals", "quantityDecimals")
        )
        or type(row["isMinQuoteActive"]) is not bool
        or row.get("minQuoteActive", row["isMinQuoteActive"]) is not row["isMinQuoteActive"]
    ):
        raise ValueError("Unsupported or paused NonKYC market.")

    def minimum(value):
        if (
            type(value) not in (D, int)
            or not D(value).is_finite()
            or not 0 <= value < 10**12
            or D(value).as_tuple().exponent < -12
        ):
            raise ValueError("Invalid market minimum.")
        return D(value)

    return Rules(
        D(1).scaleb(-row["priceDecimals"]),
        D(1).scaleb(-row["quantityDecimals"]),
        minimum(row["minimumQuantity"]),
        minimum(row["minQuote"]) if row["isMinQuoteActive"] else D(0),
    )


def _timestamp(raw):
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", raw):
        raise ValueError("Expected an ISO UTC millisecond timestamp.")
    stamp = datetime.fromisoformat(raw)
    return int(stamp.timestamp()) * 1000 + stamp.microsecond // 1000


def _levels(rows):
    if not isinstance(rows, list) or len(rows) > 1000:
        raise ValueError("Invalid order book levels.")
    for row in rows:
        qty = row["quantity"]
        yield row["price"], "0" if type(qty) is int and qty == 0 else qty


class _Stream:
    """One pair of subscriptions. Reconnects discard all book and sequence state."""

    def __init__(self, rules, clock, seen):
        self.rules, self.seen = rules, seen
        self.offset, self.uncertainty = clock
        self.opened = _ms()
        self.book = self.trade_seq = self.cutoff = None
        self.bid_floor = self.ask_ceiling = None
        self.first_update = True
        self.confirm_due = None

    def check(self, at):
        if (self.cutoff is None and at - self.opened > 5000) or (
            self.book and at > self.book.valid_until
        ):
            raise TimeoutError("Unconfirmed NonKYC market.")

    def _depth(self, data, at, sent, previous=None):
        if data["symbol"] != _SYMBOL or not -250 <= at + self.offset - sent <= MAX_FEED_AGE:
            raise ValueError("Delayed or unexpected NonKYC depth.")
        book = venues._book(
            "NonKYC", _levels(data["bids"]), _levels(data["asks"]), at, data["sequence"], previous
        )
        return replace(book, expires_at=min(at, sent - self.offset) + MAX_FEED_AGE)

    def _update(self, data, at, seq):
        if not self.book or not (data["bids"] or data["asks"]):
            raise ValueError("Expected a snapshot before depth changes.")
        # The exchange allows an initial jump after the snapshot, then +1 only.
        if self.first_update and seq <= self.book.seq:
            return
        if not self.first_update and seq != self.book.seq + 1:
            raise ValueError("NonKYC depth sequence gap.")
        book = self._depth(data, at, _timestamp(data["timestamp"]), self.book)
        # A deletion at the edge of a truncated snapshot doesn't reveal
        # the next level. Never fill that gap with isolated deep updates.
        bids = tuple(r for r in book.bids if self.bid_floor is None or r[0] >= self.bid_floor)
        asks = tuple(r for r in book.asks if self.ask_ceiling is None or r[0] <= self.ask_ceiling)
        if not bids or not asks:
            raise ValueError("Snapshot depth exhausted.")
        self.book = replace(book, bids=bids[:_LIMIT], asks=asks[:_LIMIT])
        self.first_update = False

    def confirm(self, data, requested, at):
        """Only an identical REST prefix at the same sequence can renew a quiet book."""
        self.check(at)
        current = self._depth(data, at, venues._integer(data["timestamp"]))
        previous = self.book
        self.confirm_due = requested + 1000
        if current.seq != previous.seq:
            # A change may already be queued on the socket. It must still
            # arrive in sequence before the last verified depth expires.
            return None
        if any(
            new[: len(old)] != old
            for new, old in ((current.bids, previous.bids), (current.asks, previous.asks))
        ):
            raise ValueError("NonKYC depth disagrees with REST.")
        expires = min(requested + MAX_FEED_AGE, current.valid_until)
        self.book = replace(previous, at=at, expires_at=expires)
        # Start early when clock uncertainty has already used part of the two
        # seconds, while reserving the rest of the read budget for account reads.
        self.confirm_due = max(requested + 600, min(self.confirm_due, expires - 750))
        return self.book

    def _trade(self, row, at):
        ident, sent = row["id"], venues._integer(row["timestampms"])
        if (
            not isinstance(ident, str)
            or not 0 < len(ident) <= 128
            or row["side"] not in ("buy", "sell")
            or sent != _timestamp(row["timestamp"])
            or not 0 < sent <= at + self.offset + 250
        ):
            raise ValueError("Invalid NonKYC trade.")
        price = venues._number(row["price"], self.rules.tick)
        qty = venues._number(row["quantity"], self.rules.step)
        trade = (sent, row["side"], price, qty)
        while self.seen:
            oldest = next(iter(self.seen))
            if at - self.seen[oldest][0] <= 2 * MAX_FEED_AGE:
                break
            del self.seen[oldest]
        if ident in self.seen:
            if self.seen[ident][1] != trade:
                raise ValueError("Conflicting NonKYC trade ID.")
            return None
        if len(self.seen) >= 8192:
            raise ValueError("Excessive NonKYC trade volume.")
        self.seen[ident] = (at, trade)
        earliest = min(at, sent - self.offset)
        if self.cutoff is None or sent <= self.cutoff or at - earliest > MAX_FEED_AGE:
            return None
        return LiveTrade(
            "NonKYC", row["side"], price, qty, at, earliest, min(self.uncertainty, at - earliest)
        )

    def receive(self, raw, at):
        self.check(at)
        if not isinstance(raw, str) or len(raw) > _MAX_FRAME:
            raise ValueError("Expected a NonKYC JSON frame.")
        frame = json.loads(raw, object_pairs_hook=venues._unique)
        if "error" in frame:
            code = venues._integer(frame["error"]["code"])
            if code == 429:
                defer_reads(60)
            raise NonKycError("NonKYC subscription refused.", status=code)
        method, data = frame["method"], frame["params"]
        if frame["jsonrpc"] != "2.0" or data["symbol"] != _SYMBOL:
            raise ValueError("Unexpected NonKYC market.")
        if "id" in frame and type(frame["id"]) is not int:
            raise ValueError("Invalid NonKYC subscription ID.")
        seq = venues._integer(data["sequence"])
        if method == "snapshotOrderbook" and not self.book and frame["id"] == 1:
            self.book = self._depth(data, at, venues._integer(frame["timestamp"]))
        elif method == "updateOrderbook" and "id" not in frame:
            previous = self.book
            self._update(data, at, seq)
            if self.book is previous:
                return None
        elif method == "snapshotTrades" and self.trade_seq is None and frame["id"] == 2:
            if not isinstance(data["data"], list) or len(data["data"]) > 1000:
                raise ValueError("Invalid NonKYC trade history.")
            self.trade_seq = seq
            for row in data["data"]:
                self._trade(row, at)
        elif method == "updateTrades" and self.trade_seq is not None and "id" not in frame:
            (row,) = data["data"]
            trade = self._trade(row, at)
            if trade and seq <= self.trade_seq:
                raise ValueError("Regressing NonKYC trade sequence.")
            self.trade_seq = max(seq, self.trade_seq)
            return trade
        else:
            raise ValueError("Unexpected NonKYC subscription response.")
        if self.book:
            if len(self.book.bids) >= _LIMIT:
                self.bid_floor = self.book.bids[_LIMIT - 1][0]
            if len(self.book.asks) >= _LIMIT:
                self.ask_ceiling = self.book.asks[_LIMIT - 1][0]
            if self.trade_seq is not None:
                if self.cutoff is None:
                    self.cutoff = at + self.offset
                self.confirm_due = min(self.book.at + 1000, self.book.valid_until - 750)
                return self.book
        return None


def _clock(data, before, received):
    # Charge the entire request time to the earliest possible execution.
    server = data["serverTime"]
    elapsed = received - before
    if type(server) is not int or not 0 < server < 32503680000000 or not 0 <= elapsed <= 1000:
        raise ValueError("Invalid NonKYC clock sample.")
    return server - before, elapsed


class _Refresh(Thread):
    """A single request owned by one subscription. Never publish from this thread."""

    def __init__(self, read, route, requested, book):
        super().__init__(name="nonkyc-refresh", daemon=True)
        self.read, self.route = read, route
        self.requested, self.book = requested, book

    def run(self):
        try:
            with offline.nonkyc_network():
                self.reply = self.read(self.route)
                self.received = _ms()
        except NonKycError as exc:
            self.reply = NonKycError(
                "NonKYC refresh failed.", status=exc.status, retry_after=exc.retry_after
            )
        except Exception:  # noqa: BLE001 - never print a transport traceback from a daemon
            self.reply = NonKycError("NonKYC refresh failed.")


class MarketFeed(Thread):
    def __init__(self, publish):
        super().__init__(name="nonkyc-public", daemon=True)
        self.publish = publish
        self.cancelled = Event()
        self.read_lock = Lock()
        self.seen = {}

    def stop(self):
        self.cancelled.set()

    def _read(self, name):
        # A canceled subscription can still have one bounded read finishing
        # while a new connection starts. Never overlap the two requests.
        with self.read_lock:
            if self.cancelled.is_set():
                raise InterruptedError
            return public_get(name)

    def _listen(self, ws, rules, clock):
        stream = _Stream(rules, clock, self.seen)
        clock_due = stream.opened + 60000
        rules_due = stream.opened + 30000
        pending = None
        for ident, method in enumerate(("subscribeOrderbook", "subscribeTrades"), 1):
            params = {"symbol": _SYMBOL}
            if method == "subscribeOrderbook":
                params["limit"] = _LIMIT
            ws.send(json.dumps({"method": method, "params": params, "id": ident}))
        while not self.cancelled.is_set():
            now = _ms()
            stream.check(now)
            if pending and not pending.is_alive():
                job, pending = pending, None
                if ws.close_code is not None:
                    raise OSError("Disconnected during refresh.")
                if isinstance(job.reply, NonKycError):
                    # A newer book no longer needs this confirmation. Always
                    # honor access refusals and cooldowns, even for old depth.
                    if (
                        job.route == "depth"
                        and stream.book is not job.book
                        and job.reply.status in (500, 502, 503, 504)
                        and not job.reply.retry_after
                    ):
                        continue
                    raise job.reply
                if job.route == "depth":
                    # Any accepted WebSocket change supersedes the request,
                    # even if REST raced ahead to the new sequence number.
                    if stream.book is job.book:
                        event = stream.confirm(job.reply, job.requested, now)
                        if event and not self.cancelled.is_set():
                            self.publish(event)
                elif job.route == "time":
                    offset, uncertainty = _clock(job.reply, job.requested, job.received)
                    if abs(offset - stream.offset) > 1000:
                        raise ValueError("NonKYC clock changed.")
                    stream.offset, stream.uncertainty = offset, uncertainty
                elif rules != _rules(job.reply, job.requested + stream.offset):
                    raise ValueError("NonKYC market rules changed.")
                continue
            if not pending:
                if stream.confirm_due is not None and now >= stream.confirm_due:
                    pending = _Refresh(self._read, "depth", now, stream.book)
                elif now >= clock_due:
                    pending = _Refresh(self._read, "time", now, stream.book)
                    clock_due = now + 60000
                elif now >= rules_due:
                    pending = _Refresh(self._read, "market", now, stream.book)
                    rules_due = now + 60000
                if pending:
                    pending.start()
            try:
                raw = ws.recv(timeout=0.1)
            except TimeoutError:
                continue
            event = stream.receive(raw, _ms())
            if event and not self.cancelled.is_set():
                self.publish(event)

    def run(self):
        delay = 1
        with offline.nonkyc_network():
            while not self.cancelled.is_set():
                started = _ms()
                status = retry = 0
                try:
                    market = self._read("market")
                    before = _ms()
                    sample = self._read("time")
                    clock = _clock(sample, before, _ms())
                    rules = _rules(market, sample["serverTime"])
                    if self.cancelled.is_set():
                        return
                    venues.use_live_rules({"NonKYC": rules})
                    self.publish(rules)
                    tls = offline.client_tls()
                    with (
                        offline.nonkyc_socket(_HOST, timeout=5) as sock,
                        connect(
                            "wss://ws.nonkyc.io",
                            sock=sock,
                            ssl=tls,
                            server_hostname=_HOST,
                            proxy=None,
                            compression=None,
                            user_agent_header=None,
                            open_timeout=5,
                            close_timeout=1,
                            ping_interval=5,
                            ping_timeout=5,
                            max_size=_MAX_FRAME,
                            max_queue=16,
                        ) as ws,
                    ):
                        ws.socket.settimeout(12)
                        if self.cancelled.is_set():
                            return
                        self._listen(ws, rules, clock)
                except NonKycError as exc:
                    status, retry = exc.status, exc.retry_after
                except InvalidStatus as exc:
                    status = exc.response.status_code
                    for value in exc.response.headers.get_all("Retry-After"):
                        retry = max(retry, _retry_after(value))
                    if status in (418, 429) or retry:
                        defer_reads(retry or 60)
                except (
                    WebSocketException,
                    OSError,
                    ValueError,
                    TypeError,
                    KeyError,
                    ArithmeticError,
                    RecursionError,
                ):
                    pass
                finally:
                    venues.use_live_rules({})
                if self.cancelled.is_set():
                    return
                if status == 429:
                    self.publish("NonKYC rate limit. Market data paused.")
                    retry = retry or 60
                elif status in (401, 403, 451) or 300 <= status < 400:
                    self.publish("NonKYC access refused. Market data stopped.")
                    self.stop()
                else:
                    self.publish("NonKYC data unavailable or out of sync. Reconnecting.")
                if _ms() - started > 30000:
                    delay = 1
                wait_retry(self.cancelled, max(delay, retry))
                delay = min(60, delay * 2)
