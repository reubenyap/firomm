"""Spot market decoders, synthetic fixtures and a local FIRO/USDT replay format."""

import json
import os
import re
import sys
import time
from collections.abc import Iterable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import asdict, replace
from decimal import Decimal as D
from hashlib import file_digest
from itertools import count
from pathlib import Path
from typing import BinaryIO, TextIO

from .model import EPOCH, MAX_FEED_AGE, TRADING_VENUES, VENUES, Book, Rules, Trade

CAPABILITIES = {
    "MEXC": "Optional prices, account snapshot and separate real spot trading for authorized accounts.",
    "Biconomy": "Spot trading requires Biconomy V3 approval. Public paper data uses offline fixtures.",
    "NonKYC": "Optional prices, account snapshot and separate real spot trading. Verify key permissions.",
}
_FIXTURE = Path(__file__).with_name("fixtures") / "spot.v1.json"
FIXTURES = json.loads(_FIXTURE.read_text(encoding="utf-8"))
# Windows timestamp conversion cannot display year 9999. Leave headroom
# for pending order reports after the final input.
_END_MS = 32503680000000  # 3000-01-01 UTC
_LINE_BYTES = 64 * 1024  # Including the line terminator.


def _check_mexc_timestamp(data):
    # Recent REST responses include an optional UTC millisecond timestamp.
    if "timestamp" in data:
        stamp = data["timestamp"]
        if type(stamp) is not int or not 10**12 <= stamp < _END_MS:
            raise ValueError("Invalid MEXC response timestamp")


def mexc_rules(defaults, info) -> Rules:
    _check_mexc_timestamp(defaults)
    pairs = {item["symbol"]: item for item in info["symbols"]}
    item = pairs.get("FIROUSDT")
    if not (
        type(defaults["code"]) is int
        and defaults["code"] in (0, 200)
        and defaults.get("msg", "success") in ("success", "Success")
        and isinstance(defaults["data"], list)
        and "FIROUSDT" in defaults["data"]
        and item
        and item["status"] == "1"
        and item["isSpotTradingAllowed"] is True
    ):
        raise ValueError("FIROUSDT unavailable in defaultSymbols or exchangeInfo")
    return Rules(
        D(1).scaleb(-item["quotePrecision"]),
        D(1).scaleb(-item["baseAssetPrecision"]),
        D(item["baseSizePrecision"]),
        D(item["quoteAmountPrecision"]),
    )


def biconomy_rules(symbols) -> Rules:
    items = {item["symbol"]: item for item in symbols["data"]}
    item = items.get("FIRO_USDT")
    if symbols["code"] != 0 or not item or item["status"] != 1:
        raise ValueError("FIRO_USDT unavailable")
    return Rules(
        D(item["tickSize"]),
        D(1).scaleb(-item["quantityPrecision"]),
        max(D(item["minQuantity"]), D(item["minQuantityBase"])),
        D(item["minQuantityQuote"]),
    )


def nonkyc_rules(market) -> Rules:
    if market["symbol"] != "FIRO/USDT" or market["active"] is not True:
        raise ValueError("FIRO/USDT unavailable")
    return Rules(
        D(1).scaleb(-market["priceDecimals"]),
        D(1).scaleb(-market["quantityDecimals"]),
        D(market["minimumQuantity"]),
        D(market["minimumValue"]),
    )


_FIXTURE_RULES = {
    "MEXC": mexc_rules(FIXTURES["MEXC"]["defaultSymbols"], FIXTURES["MEXC"]["exchangeInfo"]),
    "Biconomy": biconomy_rules(FIXTURES["Biconomy"]["symbols"]),
    "NonKYC": nonkyc_rules(FIXTURES["NonKYC"]["market"]),
}
_LIVE_RULES = ContextVar("live_rules", default=None)


def use_live_rules(by_venue: Mapping[str, Rules]) -> None:
    """Replace this reader or worker's complete set of live symbol rules."""
    for venue, rules in by_venue.items():
        if (
            venue not in TRADING_VENUES
            or not isinstance(rules, Rules)
            or any(not isinstance(n, D) or not n.is_finite() or n < 0 for n in vars(rules).values())
            or not rules.tick
            or not rules.step
        ):
            raise ValueError(f"Invalid {venue} symbol rules.")
    _LIVE_RULES.set(dict(by_venue))


def live_rules(venue: str) -> Rules | None:
    return (_LIVE_RULES.get() or {}).get(venue)


class _Rules(Mapping[str, Rules]):
    def __getitem__(self, venue):
        return live_rules(venue) or _FIXTURE_RULES[venue]

    def __iter__(self):
        return iter(_FIXTURE_RULES)

    def __len__(self):
        return len(_FIXTURE_RULES)


RULES = _Rules()


def restoration(buy: str, sell: str, price: D, allowance: D, network: str = "FIRO") -> D | None:
    """Paper manual-restoration budget, including at least the network cost."""
    source = FIXTURES[buy]["networks"].get(network)
    target = FIXTURES[sell]["networks"].get(network)
    if not (
        source
        and target
        and source.get("withdraw") is True
        and target.get("deposit") is True
        and source.get("feeFIRO") is not None
        and isinstance(price, D)
        and price.is_finite()
        and price > 0
        and isinstance(allowance, D)
        and allowance.is_finite()
        and allowance >= 0
    ):
        return None
    return max(allowance, price * _number(source["feeFIRO"], zero=True))


def _number(raw, step=D("0.00000001"), zero=False) -> D:
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?", raw):
        raise ValueError("Expected an unsigned decimal string")
    value = D(raw)
    if value % step or (not zero and not value):
        raise ValueError(f"Expected a valid multiple of {step}")
    return value


def account_fee(percent: str) -> D:
    rate = _number(percent, zero=True) / 100
    if rate >= 1:
        raise ValueError("Invalid percentage")
    return rate


def _integer(raw) -> int:
    if type(raw) not in (str, int) or not re.fullmatch(r"[0-9]{1,19}", str(raw)):
        raise ValueError("Expected an unsigned sequence or UTC millisecond timestamp")
    return int(raw)


def _levels(rows, venue, previous=()):
    """Each update replaces the level's size. An explicit zero deletes it."""
    levels = dict(previous)
    seen = set()
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) != 2:
            raise ValueError("Expected a price and quantity")
        price = _number(row[0], RULES[venue].tick)
        size = _number(row[1], RULES[venue].step, zero=bool(previous))
        if price in seen:
            raise ValueError("Duplicate price level")
        seen.add(price)
        if size:
            levels[price] = size
        else:
            levels.pop(price, None)
    if not 1 <= len(levels) <= 5000:
        raise ValueError("Empty or excessive depth")
    return levels.items()


def _book(venue, bids, asks, at, seq, previous=None) -> Book:
    bid = tuple(sorted(_levels(bids, venue, previous.bids if previous else ()), reverse=True))
    ask = tuple(sorted(_levels(asks, venue, previous.asks if previous else ())))
    at = _integer(at)
    if at >= _END_MS or (previous and previous.at > at):
        raise ValueError("Invalid or regressing UTC time")
    if bid[0][0] >= ask[0][0]:
        raise ValueError("Crossed depth")
    return Book(venue, bid, ask, at, _integer(seq))


def display_depth(book: Book, requested_ms: int) -> Book:
    """Keep eight levels per side for display, charging request latency to their age."""
    return replace(
        book,
        bids=book.bids[:8],
        asks=book.asks[:8],
        at=requested_ms,
        expires_at=requested_ms + MAX_FEED_AGE,
    )


class Feed:
    """A failure invalidates only this adapter. Clock is monotonic seconds."""

    book: Book | None = None
    retry_at = 0.0
    delay = 1.0
    confirmed = pulse = float("-inf")

    def __init__(self, clock=time.monotonic):
        self.clock = clock

    def heartbeat(self):
        self.pulse = self.clock()

    def connected(self):
        return 0 <= self.clock() - self.pulse <= 10

    def fresh(self):
        return self.book is not None and 0 <= self.clock() - self.confirmed <= 2

    def reset(self):
        self.book = None
        self.pulse = float("-inf")

    def throttle(self, retry_after=0):
        self.reset()
        self.retry_at = max(self.retry_at, self.clock() + max(self.delay, retry_after))
        self.delay = min(60, self.delay * 2)

    def ingest(self, frame, at) -> Book | None:
        if self.clock() < self.retry_at:
            raise ValueError("Feed throttled")
        if isinstance(frame, dict) and frame.get("code") == 429:
            self.throttle()
            raise ValueError("Feed throttled")
        try:
            book = self._decode(frame, at)
            if book is not None and self.book and book.at < self.book.at:
                raise ValueError("Regressing timestamp")
        except (KeyError, TypeError, ValueError) as error:
            self.reset()
            raise ValueError(f"Invalid feed, resnapshot required ({error})") from error
        if book is not None:
            self.book = book
            self.pulse = self.confirmed = self.clock()
            self.delay = 1.0
        return book


class Mexc(Feed):
    """Bridge depth frames by sequence, keeping receipt times on the reader's clock."""

    def __init__(self, clock=time.monotonic, *, allow_snapshot=False):
        super().__init__(clock)
        self.allow_snapshot = allow_snapshot
        self.cache = []

    def reset(self):
        super().reset()
        self.cache.clear()

    @staticmethod
    def _apply(book, update, at, bridge=False):
        first, last, bids, asks = update
        if not (first <= book.seq + 1 <= last and (bridge or first == book.seq + 1)):
            raise ValueError("MEXC sequence gap")
        return _book("MEXC", bids, asks, at, last, book)

    def _decode(self, frame, at):
        if isinstance(frame, dict) and frame.keys() - {"timestamp"} == {"lastUpdateId", "bids", "asks"}:
            _check_mexc_timestamp(frame)
            # REST can race either side of the socket. A different sequence
            # neither confirms our current depth nor repairs a missing delta.
            if self.allow_snapshot and self.book and _integer(frame["lastUpdateId"]) != self.book.seq:
                return None
            book = _book("MEXC", frame["bids"], frame["asks"], at, frame["lastUpdateId"])
            if self.allow_snapshot and not self.cache:
                if self.book and replace(self.book, at=book.at) != book:
                    raise ValueError("MEXC snapshot disagrees with the depth stream")
                return book
            if not self.cache or book.seq < self.cache[0][0]:
                return None
            snapshot_id = book.seq
            for update in self.cache:
                if book.seq == snapshot_id and update[1] <= snapshot_id:
                    continue
                book = self._apply(book, update, at, bridge=book.seq == snapshot_id)
            self.cache.clear()
            return book

        if (
            set(frame) != {"channel", "symbol", "publicAggreDepths", "sendTime"}
            or frame["symbol"] != "FIROUSDT"
            or frame["channel"]
            not in (
                "spot@public.aggre.depth.v3.api.pb@100ms@FIROUSDT",
                "spot@public.aggre.depth.v3.api.pb@50ms@FIROUSDT",
            )
        ):
            raise ValueError("Unsupported MEXC message")
        msg = frame["publicAggreDepths"]
        first, last = _integer(msg["fromVersion"]), _integer(msg["toVersion"])
        if first > last or len(self.cache) >= 1000:
            raise ValueError("Invalid version range or cache full")
        if _integer(frame["sendTime"]) >= _END_MS:
            raise ValueError("Invalid exchange timestamp")
        bids = [(r["price"], r["quantity"]) for r in msg["bids"]]
        asks = [(r["price"], r["quantity"]) for r in msg["asks"]]
        update = first, last, bids, asks
        if self.book is None:
            self.cache.append(update)
            return None
        return self._apply(self.book, update, at)


class Biconomy(Feed):
    """Full V3 REST snapshots only. We cannot prove continuity of WS deltas."""

    def _decode(self, frame, at):
        if (
            set(frame) != {"code", "message", "data"}
            or frame["code"] != 0
            or set(frame["data"]) != {"bids", "asks"}
        ):
            raise ValueError("Expected successful Biconomy depth response")
        return _book(
            "Biconomy",
            frame["data"]["bids"],
            frame["data"]["asks"],
            at,
            self.book.seq + 1 if self.book else 1,
        )


class NonKYC(Feed):
    def _decode(self, frame, at):
        params = frame["params"]
        if (
            set(frame) != {"method", "params"}
            or params["symbol"] != "FIRO/USDT"
            or set(params) != {"symbol", "sequence", "timestamp", "bid", "ask"}
        ):
            raise ValueError("Expected only FIRO/USDT order book data")
        seq = _integer(params["sequence"])
        previous = None
        if frame["method"] == "updateOrderbook":
            previous = self.book
            if previous is None or seq != previous.seq + 1:
                raise ValueError("NonKYC sequence gap")
        elif frame["method"] != "snapshotOrderbook":
            raise ValueError("Unsupported NonKYC message")
        elif self.book and seq <= self.book.seq:
            raise ValueError("NonKYC regressing snapshot")
        bids = [(r["price"], r["size"]) for r in params["bid"]]
        asks = [(r["price"], r["size"]) for r in params["ask"]]
        return _book("NonKYC", bids, asks, params["timestamp"], seq, previous)


DEMO_PERIOD = 360  # 36 s price moves, 120 s dislocations/outages and 8 s trade pattern.


def demo(*, start=0) -> Iterator[Book | Trade]:
    """Second zero opens the books. Seconds 1 through 360 repeat with new times and sequences."""
    mexc = Mexc()
    mexc.ingest(FIXTURES["MEXC"]["decoded"], EPOCH)
    bases = (
        mexc.ingest(FIXTURES["MEXC"]["depth"], EPOCH),
        Biconomy().ingest(FIXTURES["Biconomy"]["depth"], EPOCH),
        NonKYC().ingest(FIXTURES["NonKYC"]["snapshot"], EPOCH),
    )
    for second in count(start):
        at = EPOCH + 1000 * second
        # Keep all synthetic inputs periodic except the absolute time and sequence.
        frame = 1 + (second - 1) % DEMO_PERIOD if second else 0
        phase = frame % 120
        moves = (0, 1, 3, 5, 3, 1, 0, -1, -3, -5, -3, -1)
        offsets = (moves[frame // 3 % len(moves)],) * 3
        if 20 <= phase < 26:
            offsets = (0, 49, -32)
        if 50 <= phase < 56:
            offsets = (0, -32, 49)
        connected = []
        for base, ticks in zip(bases, offsets):
            offset = D("0.0001") * ticks
            down = base.venue == "NonKYC" and 90 <= phase < 94
            if not down:
                connected.append(base.venue)
            yield Book(
                base.venue,
                tuple((p + offset, q) for p, q in base.bids),
                tuple((p + offset, q) for p, q in base.asks),
                at,
                base.seq + second,
                not down,
                "disconnect" if down else "",
            )
        if frame and frame % 2 == 0:
            sell = frame % 8 in (2, 4)
            for venue in connected:
                yield Trade(
                    venue,
                    "sell" if sell else "buy",
                    D("0.541") if sell else D("0.559"),
                    D(4 if frame % 4 else 18),
                    at,
                )


def local_path(path: str | Path) -> Path:
    """Reject URLs, UNC paths, devices and links before opening a recording."""
    raw = os.fspath(path)
    candidate = Path(raw)
    if (
        not raw
        or raw.startswith(("\\", "//"))
        or (os.name == "nt" and (":" in raw[len(candidate.drive) :] or candidate.is_reserved()))
        or (os.name != "nt" and re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:/", raw))
    ):
        raise ValueError("Choose a local file")
    full = candidate.absolute()
    # macOS places its temporary directories under these system aliases.
    if sys.platform == "darwin" and full.parts[1:2] in (("var",), ("tmp",)):
        full = Path("/private", *full.parts[1:])
    if os.name == "nt":
        from ctypes import windll

        if full.drive.startswith("\\") or windll.kernel32.GetDriveTypeW(full.anchor) not in (2, 3, 6):
            raise ValueError("Use a local drive")
    for parent in (*reversed(full.parents), full):
        try:
            status = parent.lstat()
        except FileNotFoundError:
            continue
        if parent.is_symlink() or getattr(status, "st_reparse_tag", None) == 0xA0000003:
            raise ValueError("Choose a file without links or junctions")
    if full.exists() and not full.is_file():
        raise ValueError("Choose a regular file")
    return full


def _encode_line(event: Book | Trade) -> str:
    if type(event) not in (Book, Trade):
        raise ValueError("Unsupported event type")
    try:
        row = dict(v=1, kind="book" if isinstance(event, Book) else "trade", **asdict(event))
        if isinstance(event, Book):
            if event.expires_at is not None:
                raise ValueError("Live snapshots cannot be recorded")
            del row["expires_at"]
        payload = json.dumps(row, default=str, separators=(",", ":"), allow_nan=False)
        # Text streams may translate LF into CRLF. Budget both bytes before writing.
        if _decode_line(payload.encode("utf-8") + b"\r\n") != event:
            raise ValueError("Expected a normalized recording event")
    except (KeyError, TypeError, RecursionError) as error:
        raise ValueError("Invalid recording event") from error
    return payload + "\n"


def _append_line(file, line):
    # Desk recordings use unbuffered binary handles. A failed buffered
    # write could otherwise retry its partial line when the file closes.
    mode = getattr(file, "mode", "")
    payload = line
    if isinstance(mode, str) and "b" in mode:
        payload = line.replace("\n", os.linesep).encode("utf-8")
    start = file.seek(0, os.SEEK_END)
    try:
        written = file.write(payload)
        file.flush()
        if written != len(payload):
            raise OSError("Incomplete recording write.")
    except (OSError, ValueError) as failure:
        try:
            # Roll back only our own append on this open file. Never
            # reopen a pathname that could now refer to a different file.
            if file.tell() != file.seek(0, os.SEEK_END):
                raise OSError("Recording changed during write.")
            file.truncate(start)
        except (OSError, ValueError) as error:
            raise OSError(f"{failure} Check the final recording line for damage.") from error
        raise


def write_event(file: TextIO | BinaryIO, event: Book | Trade) -> None:
    """Write one validated public event from the time-ordered engine tape."""
    _append_line(file, _encode_line(event))


def _advance(event, last, versions):
    if event.at < last:
        raise ValueError("Time moved backwards")
    if isinstance(event, Book):
        prior_at, prior_seq = versions.get(event.venue, (-1, -1))
        if event.at == prior_at:
            raise ValueError("Multiple snapshots for one venue at the same millisecond")
        if event.seq <= prior_seq:
            raise ValueError("Repeated or regressing snapshot sequence")
        versions[event.venue] = (event.at, event.seq)
    return event.at


def record(path: str | Path, events: Iterable[Book | Trade], *, permitted=False):
    if permitted is not True:
        raise PermissionError("Recording requires permission and explicit local opt-in")
    last = -1
    versions = {}
    with local_path(path).open("xb", buffering=0) as stream:
        for event in events:
            line = _encode_line(event)
            last = _advance(event, last, versions)
            _append_line(stream, line)
    if last < 0:
        raise ValueError("Empty recording")


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate recording field")
    return fields


def _event(row: dict) -> Book | Trade:
    venue = row["venue"]
    if (
        type(row["v"]) is not int
        or row["v"] != 1
        or venue not in VENUES
        or type(row["at"]) is not int
        or not 0 <= row["at"] < _END_MS
    ):
        raise ValueError("Unknown recording version, venue or timestamp")
    keys = {"v", "kind", "venue", "at"}
    if row["kind"] == "trade" and set(row) == keys | {"side", "price", "qty"}:
        if row["side"] not in ("buy", "sell"):
            raise ValueError("Invalid aggressor side")
        return Trade(
            venue,
            row["side"],
            _number(row["price"], RULES[venue].tick),
            _number(row["qty"], RULES[venue].step),
            row["at"],
        )
    if row["kind"] == "book" and set(row) == keys | {"bids", "asks", "seq", "healthy", "reason"}:
        valid = (row["healthy"] is True and row["reason"] == "") or (
            row["healthy"] is False and row["reason"] in ("disconnect", "gap", "throttled")
        )
        if not valid:
            raise ValueError("Unsupported book status")
        book = _book(venue, row["bids"], row["asks"], row["at"], row["seq"])
        return replace(book, healthy=row["healthy"], reason=row["reason"])
    raise ValueError("Unsupported recording event")


def _decode_line(line: bytes) -> Book | Trade:
    if len(line) > _LINE_BYTES:
        raise ValueError("Recording line exceeds 64 KiB")
    return _event(json.loads(line.decode("utf-8"), object_pairs_hook=_unique))


def replay(path: str | Path, *, fingerprint=None) -> Iterator[Book | Trade]:
    """Stream bounded JSON lines. Every book is a complete external snapshot."""
    last = -1
    versions = {}
    with local_path(path).open("rb") as stream:
        original = os.fstat(stream.fileno())
        if fingerprint is not None:
            # Pin the entire source on the same handle. Only time-ordered events,
            # never future prices, are exposed to the decision engine.
            file_digest(stream, lambda: fingerprint)
            stream.seek(0)
        for number in count(1):
            line = stream.readline(_LINE_BYTES + 1)
            current = os.fstat(stream.fileno())
            if (current.st_size, current.st_mtime_ns) != (original.st_size, original.st_mtime_ns):
                raise ValueError("Recording changed while replaying. Restore the original file.")
            if not line:
                break
            try:
                event = _decode_line(line)
                last = _advance(event, last, versions)
            except (ValueError, KeyError, TypeError, RecursionError) as error:
                raise ValueError(f"Invalid local recording on line {number}") from error
            yield event
    if last < 0:
        raise ValueError("Empty recording")
