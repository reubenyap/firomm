"""One public FIRO/USDT subscription. No account or order access."""

import json
import time
from dataclasses import replace
from decimal import Decimal
from threading import Event, Lock, Thread

from websockets.exceptions import InvalidStatus, WebSocketException
from websockets.sync.client import connect

from . import offline, venues
from .mexc_http import MexcError, defer_reads, public_get
from .mexc_wire import DEALS, DEPTH, MAX_FRAME, decode, depth_frame
from .model import MAX_FEED_AGE, LiveTrade
from .reads import _retry_after, wait_retry
from .refresh import Refresh, clock_sample, close_stream, public_read, report_failure

_HOST = "wbs-api.mexc.com"
_CLOCK_INTERVAL = 60_000


def _ms():
    return int(time.monotonic() * 1000)


def _rules(defaults, info):
    # The REST request is scoped to a single pair. Reject missing, ambiguous,
    # one-sided or unsupported markets before interpreting any depth.
    (row,) = info["symbols"]
    if (
        not isinstance(defaults["data"], list)
        or row["baseAsset"] != "FIRO"
        or row["quoteAsset"] != "USDT"
        or str(row["tradeSideType"]) != "1"
        or not isinstance(row["permissions"], list)
        or "SPOT" not in row["permissions"]
        or not isinstance(row["orderTypes"], list)
        or not {"LIMIT", "LIMIT_MAKER"} <= set(row["orderTypes"])
        or any(
            type(p) is not int or not 0 <= p <= 12
            for p in (row["quotePrecision"], row["baseAssetPrecision"])
        )
    ):
        raise ValueError("Unsupported FIROUSDT rules")
    for key in ("baseSizePrecision", "quoteAmountPrecision"):
        venues._number(row[key], Decimal("1e-12"))
    return venues.mexc_rules(defaults, info)


def _control(raw):
    if len(raw) > 1024:
        raise ValueError("Oversized control message")
    data = json.loads(raw, object_pairs_hook=venues._unique)
    code = data["code"]
    if type(code) is int and code in (418, 429):
        defer_reads(60)
    if type(code) is not int or code != 0:
        raise MexcError("Subscription rejected", status=code if type(code) is int else 0)
    return data["msg"]


class _Stream:
    """All state except recent print IDs is discarded on every reconnect."""

    def __init__(self, rules, offset, seen, uncertainty=0):
        self.rules, self.offset, self.seen = rules, offset, seen
        self.uncertainty = uncertainty
        self.depth = venues.Mexc(allow_snapshot=True)
        self.pending = {DEPTH, DEALS}
        self.opened = _ms()
        self.next_ping = self.opened + 15000
        self.pong_due = self.cutoff = self.bridge = self.expires_at = None
        self.snapshot_due = self.opened + 200

    def check(self, at):
        if (
            (self.pong_due is not None and at > self.pong_due)
            or (not self.depth.book and at - self.opened > 5000)
            or (self.depth.book and at > self.depth.book.valid_until)
            or (self.depth.book and self.expires_at is not None and at > self.expires_at)
        ):
            raise TimeoutError("Unconfirmed stream")

    def confirmed(self, at):
        self.check(at)
        book = self.depth.book
        # A quiet REST snapshot is only a baseline. Until a delta spans the
        # next sequence, there is no proof the subscription follows that book.
        if not book or book.seq == self.bridge:
            return None
        if self.cutoff is None:
            self.cutoff = at + self.offset
        return replace(book, expires_at=self.expires_at)

    def snapshot(self, data, at, *, requested_at=None):
        self.check(at)
        if not isinstance(data, dict) or set(data) != {"lastUpdateId", "bids", "asks"}:
            raise ValueError("Invalid depth snapshot")
        self.snapshot_due = (at if requested_at is None else requested_at) + 1000
        book = self.depth.ingest(data, at)
        if not book:
            return None
        baseline = venues._integer(data["lastUpdateId"])
        if self.bridge is None:
            self.bridge = baseline
        if book.seq == baseline:
            # REST confirmed this exact version. Otherwise ingest applied
            # buffered deltas whose original freshness deadline still applies.
            # REST supplies no source timestamp. Charge the request's full
            # round trip to the age of this confirmation.
            self.expires_at = (at if requested_at is None else requested_at) + MAX_FEED_AGE
        return self.confirmed(at)

    def receive(self, raw, at):
        self.check(at)
        if isinstance(raw, str):
            msg = _control(raw)
            if msg == "PONG" and self.pong_due is not None:
                self.pong_due = None
            else:
                self.pending.remove(msg)
            return ()

        push = decode(raw)
        server_now = at + self.offset
        if not -250 <= server_now - push.sendTime <= MAX_FEED_AGE:
            raise ValueError("Delayed market data")
        if push.channel == DEALS:
            if self.cutoff is None:
                return ()
            return self._prints(push.publicAggreDeals.deals, at, push.sendTime)

        frame = depth_frame(push)
        if len(self.depth.cache) >= 32:
            raise ValueError("Too many buffered updates")
        if self.depth.book and self.depth.book.seq == self.bridge:
            # The WebSocket reader also buffers while REST is in flight. Only
            # the first update spanning the snapshot boundary may overlap it.
            delta = frame["publicAggreDepths"]
            first, last = (venues._integer(delta[k]) for k in ("fromVersion", "toVersion"))
            if first > last:
                raise ValueError("Invalid update range")
            if last <= self.bridge:
                return ()
            if first <= self.bridge:
                delta["fromVersion"] = str(self.bridge + 1)
        book = self.depth.ingest(frame, at)
        self.expires_at = min(at, push.sendTime - self.offset) + MAX_FEED_AGE
        if book:
            self.snapshot_due = at + 1000
            return (self.confirmed(at),)
        return ()

    def _prints(self, rows, at, sent):
        if not 0 < len(rows) <= 1000:
            raise ValueError("Invalid trade count")
        while self.seen:
            oldest = next(iter(self.seen))
            if at - self.seen[oldest][0] <= 2 * MAX_FEED_AGE:
                break
            del self.seen[oldest]
        batch = {}
        for row in rows:
            if (
                row.tradeType not in (1, 2)
                or not 0 < len(row.tradeId) <= 128
                or not 0 < row.time <= sent
            ):
                raise ValueError("Invalid trade")
            trade = (
                row.time,
                "buy" if row.tradeType == 1 else "sell",
                venues._number(row.price, self.rules.tick),
                venues._number(row.quantity, self.rules.step),
            )
            previous = self.seen.get(row.tradeId) or batch.get(row.tradeId)
            if previous:
                if previous[1] != trade:
                    raise ValueError("Conflicting trade ID")
                continue
            batch[row.tradeId] = (at, trade)
        if len(self.seen) + len(batch) > 8192:
            raise ValueError("Too many trades")
        self.seen.update(batch)
        trades = []
        for _, (timestamp, side, price, qty) in sorted(batch.values(), key=lambda entry: entry[1][0]):
            if timestamp <= self.cutoff or at + self.offset - timestamp > MAX_FEED_AGE:
                continue
            earliest = min(at, timestamp - self.offset)
            uncertainty = min(self.uncertainty, at - earliest)
            trades.append(LiveTrade("MEXC", side, price, qty, at, earliest, uncertainty))
        return trades


class MarketFeed(Thread):
    def __init__(self, publish):
        super().__init__(name="mexc-public", daemon=True)
        self.publish = publish
        self.cancelled = Event()
        self.stop_reason = ""
        self.seen = {}
        self.read_lock = Lock()

    def stop(self):
        self.cancelled.set()

    def _read(self, name):
        with public_read(self), offline.mexc_network():
            if name == "market":
                defaults = public_get("defaultSymbols")
                if self.cancelled.is_set():
                    raise InterruptedError
                return _rules(defaults, public_get("exchangeInfo"))
            return public_get(name)

    def _listen(self, ws, rules, clock):
        offset, uncertainty = clock
        stream = _Stream(rules, offset, self.seen, uncertainty)
        clock_due = stream.opened + _CLOCK_INTERVAL
        rules_due = stream.opened + 30000
        refresh = None
        for channel in (DEPTH, DEALS):
            ws.send(json.dumps({"method": "SUBSCRIPTION", "params": [channel]}))
        while not self.cancelled.is_set():
            now = _ms()
            job = None
            if refresh and not refresh.is_alive():
                job, refresh = refresh, None
                if not job.applicable(ws, stream.depth.book):
                    job = None
            stream.check(now)
            if now >= stream.next_ping:
                ws.send('{"method":"PING"}')
                stream.next_ping, stream.pong_due = now + 15000, now + 5000
            opening = stream.cutoff is None
            due = not stream.pending and now >= stream.snapshot_due
            if job:
                if job.route == "time":
                    stream.offset, stream.uncertainty = clock_sample(
                        job.reply, job.requested, job.received, stream.offset
                    )
                    continue
                if job.route == "market":
                    if rules != job.reply:
                        raise ValueError("MEXC market rules changed.")
                    continue
                book = stream.snapshot(job.reply, now, requested_at=job.requested)
                events = (book,) if book else ()
            elif due and not stream.depth.book:
                # Only the first baseline blocks. Its queued socket updates
                # must be checked together before exposing a tradable book.
                data = self._read("depth")
                at = _ms()
                if self.cancelled.is_set():
                    return
                if ws.close_code is not None or at - now > MAX_FEED_AGE:
                    raise TimeoutError("Delayed confirmation")
                book = stream.snapshot(data, at, requested_at=now)
                events = (book,) if book else ()
            else:
                if not refresh and stream.depth.book:
                    if now >= clock_due:
                        refresh = Refresh(self._read, "time", now, stream.depth.book, _ms)
                        clock_due = now + _CLOCK_INTERVAL
                    elif due:
                        refresh = Refresh(self._read, "depth", now, stream.depth.book, _ms)
                    elif now >= rules_due:
                        refresh = Refresh(self._read, "market", now, stream.depth.book, _ms)
                        rules_due = now + 60000
                    if refresh:
                        refresh.start()
                        continue
                try:
                    raw = ws.recv(timeout=0.1)
                except TimeoutError:
                    continue
                events = stream.receive(raw, _ms())
            if opening and stream.depth.book:
                # Check queued updates before exposing a tradable book. Drop
                # prints during synchronization, including any after a bridge.
                for _ in range(32):
                    try:
                        pending = ws.recv(timeout=0)
                    except TimeoutError:
                        break
                    stream.receive(pending, _ms())
                else:
                    raise ValueError("Depth backlog during synchronization")
                book = stream.confirmed(_ms())
                events = (book,) if book else ()
            for event in events:
                if self.cancelled.is_set():
                    return
                self.publish(event)

    def run(self):
        delay = 1
        with offline.mexc_network():
            while not self.cancelled.is_set():
                ws = sock = None
                started = _ms()
                status = retry = 0
                try:
                    rules = self._read("market")
                    before = _ms()
                    clock = clock_sample(self._read("time"), before, _ms())
                    if self.cancelled.is_set():
                        return
                    venues.use_live_rules({"MEXC": rules})
                    self.publish(rules)
                    tls = offline.client_tls()
                    sock = offline.mexc_socket(_HOST, timeout=5)
                    ws = connect(
                        "wss://wbs-api.mexc.com/ws",
                        sock=sock,
                        ssl=tls,
                        server_hostname=_HOST,
                        proxy=None,
                        compression=None,
                        user_agent_header=None,
                        open_timeout=5,
                        close_timeout=1,
                        ping_interval=None,
                        max_size=MAX_FRAME,
                        max_queue=16,
                    )
                    ws.socket.settimeout(22)
                    if self.cancelled.is_set():
                        return
                    self._listen(ws, rules, clock)
                except MexcError as exc:
                    status, retry = exc.status, exc.retry_after
                except InvalidStatus as exc:
                    status = exc.response.status_code
                    for header in exc.response.headers.get_all("Retry-After"):
                        retry = max(retry, _retry_after(header))
                    if status in (418, 429) or retry:
                        defer_reads(retry or 60)
                except (
                    WebSocketException,
                    OSError,
                    ValueError,
                    TypeError,
                    KeyError,
                    ArithmeticError,
                    RuntimeError,
                ):
                    pass
                finally:
                    venues.use_live_rules({})
                    retry = report_failure(self, "MEXC", status, retry)
                    close_stream(ws, sock)
                if _ms() - started > 30000:
                    delay = 1
                wait_retry(self.cancelled, max(delay, retry))
                delay = min(60, delay * 2)
