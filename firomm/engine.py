"""Single-writer paper engine. Event time drives the simulator, never wall time."""

from contextlib import suppress
from dataclasses import replace
from decimal import Decimal as D
from functools import partial
from hashlib import sha256
from itertools import islice

from . import venues
from .account import Account
from .broker import TERMINAL, Broker, Latency
from .model import EPOCH, MAX_FEED_AGE, VENUES, Book, Config, LiveTrade, Quote, Rules
from .risk import Fee, check_book, depth, down, exit_room, positive, up
from .store import HISTORY_LIMIT, dumps
from .strategy import Shock, range_plan, reference, scan, scheduled_plan, spread_shortfall

_EVENT_LIMIT = 10_000


def _bounded_replay(events, saved_count):
    """Check each timestamp before exposing any of its trades to the broker."""
    batch = []
    try:
        # Recovery hashes the saved prefix without trading it again. Older
        # versions could checkpoint groups larger than the current limit.
        yield from islice(events, saved_count)
        while True:
            try:
                event = next(events, None)
            except (OSError, ValueError, ArithmeticError):
                # Keep the valid prefix when a later line fails to decode.
                yield from batch
                raise
            if event is None:
                yield from batch
                return
            if batch and event.at != batch[0].at:
                yield from batch
                batch.clear()
            if len(batch) >= _EVENT_LIMIT:
                raise ValueError(f"More than {_EVENT_LIMIT:,} events in one millisecond.")
            batch.append(event)
    finally:
        if hasattr(events, "close"):
            events.close()


class Tape:
    """One scheduling lookahead. Verify the recording and consumed prefix separately."""

    def __init__(self, config, events=None, *, saved_count=0):
        if config.live and events is None:
            raise ValueError(f"Live paper requires a fresh {config.venue} opening snapshot.")
        self.demo = events is None and not config.replay
        self.demo_cycle = 0
        source = sha256() if config.replay and events is None else None
        if events is None:
            events = (
                venues.replay(config.replay, fingerprint=source) if config.replay else venues.demo()
            )
        self.stream = iter(events)
        if not self.demo and not config.live:
            self.stream = _bounded_replay(self.stream, saved_count)
        self.count = 0
        self._digest = sha256()
        self._archived_digest = None
        self.next = next(self.stream, None)
        self.recording_hash = source.hexdigest() if source is not None else None
        self.file = None
        self.error = ""
        self.outcome = ""
        self.record_error = ""

    @property
    def prefix_digest(self):
        if self.demo_cycle:
            digest = self._digest.copy()
            digest.update(str(self.count).encode())
            return digest.hexdigest()
        return self._archived_digest or self._digest.hexdigest()

    def seek_demo(self, state):
        """Verify the opening and one whole cycle, then jump directly to the final cycle."""
        now = state["now"]
        while self.next.at <= now and not self.demo_cycle:
            self.pop()
        if self.demo_cycle:
            periods = (now - EPOCH) // (1000 * venues.DEMO_PERIOD) - 1
            if periods:
                self.stream.close()
                self.stream = venues.demo(start=(periods + 1) * venues.DEMO_PERIOD + 1)
                self.next = next(self.stream)
                self.count += periods * self.demo_cycle
            while self.next.at <= now:
                self.pop()
        if self.count != state["count"] or state.get("demo_cycle", self.demo_cycle) != self.demo_cycle:
            raise ValueError("Demo cursor changed. Restore the original checkpoint.")
        expected = self.prefix_digest
        if self.demo_cycle and "demo_cycle" not in state:
            expected = self._legacy_demo_digest()
        if expected != state["digest"]:
            raise ValueError("Demo inputs changed. Restore the original simulation.")

    def _legacy_demo_digest(self):
        """Check every byte of the previous SHA-256 once, before migrating the cursor."""
        events = venues.demo()
        digest = sha256()
        for event in islice(events, len(VENUES)):
            digest.update(dumps(event).encode())
        # Only two integers vary across cycles. Reuse the canonical JSON of
        # one cycle instead of reconstructing and serializing each order book.
        templates = []
        for event in islice(events, self.demo_cycle):
            row = dumps(event).encode().replace(b"%", b"%%")
            row = row.replace(f'"at":{event.at}'.encode(), b'"at":%d')
            seq = None
            if isinstance(event, Book):
                seq = event.seq
                row = row.replace(f'"seq":{seq}'.encode(), b'"seq":%d')
            templates.append((row, event.at, seq))
        for index in range(len(VENUES), self.count, self.demo_cycle):
            seconds = (index - len(VENUES)) // self.demo_cycle * venues.DEMO_PERIOD
            ms = seconds * 1000
            digest.update(
                b"".join(
                    row % (at + ms) if seq is None else row % (at + ms, seq + seconds)
                    for row, at, seq in templates[: self.count - index]
                )
            )
        return digest.hexdigest()

    @classmethod
    def stopped(cls, config, state, outcome):
        # A terminal cursor never consumes another event. Keep its original
        # fingerprints without reopening a file the operator may have moved.
        tape = cls(config, events=())
        tape.count = state["count"]
        tape.recording_hash = state.get("recording_hash")
        tape._archived_digest = state["digest"]
        tape.outcome = outcome or "Replay stopped."
        if tape.outcome.startswith("Replay halted"):
            tape.error = tape.outcome
        return tape

    def retire(self):
        if self.next is not None:
            self.next = None
            self.outcome = "Replay stopped before the end."
            if hasattr(self.stream, "close"):
                self.stream.close()

    @property
    def preview_digest(self):
        return self.recording_hash, self.prefix_digest

    def close(self):
        if self.file:
            self.file.close()
            self.file = None
        if hasattr(self.stream, "close"):
            self.stream.close()

    def pop(self):
        event = self.next
        if self.file:
            try:
                venues.write_event(self.file, event)
            except (OSError, ValueError) as exc:
                # Even if rolling back the line failed, stop only the output.
                # The simulator must consume the source event exactly once.
                failed, self.file = self.file, None
                with suppress(OSError, ValueError):
                    failed.close()
                self.record_error = f"Recording stopped. {exc}"
        if not self.demo_cycle:
            self._digest.update(dumps(event).encode())
        self.count += 1
        try:
            self.next = next(self.stream, None)
        except (OSError, ValueError, ArithmeticError) as exc:
            self.error = f"Replay halted. {exc}"
            self.next = None
        if self.next and self.next.at < event.at:
            self.error = "Replay halted. Out-of-order event."
            self.next = None
        if self.next is None:
            self.outcome = self.error or "End of recording"
        elif self.demo and not self.demo_cycle and self.next.at > EPOCH + 1000 * venues.DEMO_PERIOD:
            self.demo_cycle = self.count - len(VENUES)
            self._digest.update(dumps(venues.FIXTURES).encode())
        return event


def retained(orders, plan, now, step):
    """Pair resting orders with planned quotes so the pairs keep their queue position.

    Exact prices come first, then the smallest drift. An unchanged price can
    rest indefinitely. Up to 20 bp of drift is tolerated for 90 seconds. One
    step absorbs size rounding. Returns the plan index kept by each order ID.
    """
    options = []
    for o in orders:
        if o.cancel_at:
            continue
        tolerance = D(".002") if now - o.created < 90000 else 0
        same = [(abs(q.price / o.q.price - 1), n, q) for n, q in enumerate(plan) if q.side == o.q.side]
        # An order resting at a planned price belongs to that level alone. If
        # it is oversized there, replace it. Never move it to a nearby level.
        if any(not drift for drift, _, _ in same):
            same = [row for row in same if not row[0]]
        options += [
            (drift, o.id, n)
            for drift, n, q in same
            if o.q.qty - o.done <= q.qty + step and (not drift or drift < tolerance)
        ]
    kept = {}
    for _, order_id, n in sorted(options):
        if order_id not in kept and n not in kept.values():
            kept[order_id] = n
    return kept


class Engine:
    def __init__(self, config, store=None, *, events=None, latency=None, session=1):
        config.validate_source()
        self.config = config
        self.live_rules = venues.live_rules(config.venue) if config.live else None
        self.min_live_seq = 0
        if config.live and not self.live_rules:
            raise ValueError(f"Live paper requires current {config.venue} symbol rules.")
        self.store = store
        self.session = session
        self.broker = Broker(latency or Latency(), self.log, live=config.live)
        self.tape = Tape(config, events)
        self.demo = self.tape.demo
        self.books = {}
        self.last_trade = {}
        self.shocks = {v: Shock() for v in (VENUES if config.cross else [config.venue])}
        self.activity = []
        self.pending = []
        self.control = "Ready"
        self.reason = ""
        self.warm_until = 0
        self.caution = False
        self.reprice = 0
        # ponytail: unused since per-order requoting. Kept so older builds can read checkpoints.
        self.last_ref = D(0)
        self.pair = []
        self.residual = D(0)
        self.unmatched_at = 0
        self.hold_residual = False
        self.deferred_warmup = False
        self.routes = ()
        self.candidates = ()
        self.skipped = ()
        self.now = 0
        self.last_plan = None
        try:
            self._open(config)
        except Exception:
            self.tape.close()
            raise

    def _open(self, config):
        self.log("configuration", config)
        if self.demo:
            self.log("demo", {"generator": 1, "fixtures": 1})
        if config.live:
            opening = self.tape.next
            if not isinstance(opening, Book) or not self._valid_live(opening.at, opening):
                raise ValueError(f"Live paper requires a fresh {config.venue} opening snapshot.")
            self.books[self.config.venue] = self.tape.pop()
            if self.tape.next or self.tape.error:
                raise ValueError(f"Supply only the opening {config.venue} snapshot for live paper.")
            self.now = opening.at
        else:
            self._read_opening(config)
        for v in self.shocks:
            check_book(self.books[v], self.now)
        local_mid = self.books[config.venue].mid
        if config.lower is None or config.upper is None:
            initial, _ = reference(replace(config, lower=D(0), upper=D("1e12")), self.books, self.now)
            self.config = config = replace(
                config,
                lower=initial * D(".90") if config.lower is None else config.lower,
                upper=initial * D("1.10") if config.upper is None else config.upper,
            )
            self.log("opening limits", config)
        config.validate(local_mid)
        price, _ = reference(config, self.books, self.now)
        if config.max_qty is None:
            config = self.config = replace(config, max_qty=config.derive(price).max_qty)
            self.log("derived limits", config)
        config.validate(price)
        self.account = Account.setup(config, self.books, self.now)
        self.schedule_start = self.now
        self.log("opening", self.account.ledgers)
        self._evaluate(True)
        if self.reason:
            raise ValueError(self.reason)

    def _read_opening(self, config):
        while self.tape.next:
            self.now = self.tape.next.at
            self._consume(opening=True)
            need = 3 if config.cross else 1 if config.single else 2
            available = {v for v, b in self.books.items() if b.healthy and 0 <= self.now - b.at <= 2000}
            if config.venue in available and len(available) >= need:
                break
        else:
            if len(self.books) == 1 and not config.single:
                raise ValueError("Only one book found. Single-book paper mode requires opt-in.")
            raise ValueError("No opening book for the selected venues.")
        if config.replay and not self.tape.next:
            raise ValueError(self.tape.error or "Recording ends at the opening snapshots.")

    @property
    def ledgers(self):
        return self.account.ledgers

    @property
    def schedule_end(self):
        return self.schedule_start + int(self.config.duration_min) * 60_000

    @property
    def _schedule_minute(self):
        return 1 + (self.now - self.schedule_start) // 60_000

    @property
    def schedule_done(self):
        # Scheduled sessions are one-sided and prohibit manual loss exits.
        ledger = self.ledgers[self.config.venue]
        if self.config.template == "Buyback":
            return ledger.spent
        return self.config.inventory - ledger.firo

    @property
    def hedge_remaining_ms(self):
        return self.unmatched_at + 5000 - self.now - self.broker.latency.submit

    @property
    def hedge_waiting(self):
        return (
            self.config.cross
            and self.residual > 0
            and self.control == "Paused"
            and not self.hold_residual
            and not self.reason
            and not self.account.latch
            and not self.broker.active
            and self.tape.next is not None
            and self.hedge_remaining_ms >= 0
        )

    def _defer_warmup(self):
        # A mismatch is only known after both legs settle. Starting warm-up
        # between legs could consume the entire five-second hedge window.
        return self.hedge_waiting or bool(self.pair and self.broker.active)

    @property
    def status(self):
        if self.control == "Stopped" or (
            self.config.live and self.config.scheduled and self.now >= self.schedule_end
        ):
            return "Stopping" if self.broker.active else "Stopped"
        if self.account.latch:
            return "Hard stop"
        if self.control == "Running" and self.reason:
            return "Suspended"
        return self.control

    def log(self, kind, data):
        # A rejection can identify a terminal order or a failed risk check.
        # Identify the order before redacting live diagnostics.
        closed = self.broker.orders.get(data) if kind in TERMINAL else None
        if self.config.live:
            # Market-derived diagnostics can contain individual prices or sizes.
            # Retain simulated orders and fills, never the feed or transport text.
            if kind in ("input", "plan"):
                return
            if kind in ("interlock", "reason", "risk", "rejected"):
                data = "Live paper safety check"
            elif kind == "safety" and self.reason:
                data = "Live paper safety hold"
        # Freeze at event time, before another transition changes the lock.
        if self.store:
            from .store import loads

            if closed:
                self.pending.append((self.now, "closed", replace(closed, ahead=D(0))))
            else:
                self.pending.append((self.now, kind, loads(dumps(data))))
        if kind in ("configuration", "demo", "opening", "input", "plan", "checkpoint"):
            return
        if kind == "intent":
            q = data["reservation"].quote
            msg = f"{data['id']} {q.venue} {q.kind} {q.side} {q.qty} FIRO at {q.price}"
        elif kind == "fill":
            msg = f"{data['id']} {data['side']} {data['qty']} at {data['price']}"
        else:
            msg = str(data)
        self.activity = ([[self.now, kind, msg]] + self.activity)[:100]

    def save(self):
        if self.config.replay and self.status == "Stopped":
            self.tape.retire()
        if not self.store:
            return
        data = {
            k: getattr(self, k)
            for k in (
                "session",
                "config",
                "books",
                "shocks",
                "last_trade",
                "now",
                "control",
                "reason",
                "caution",
                "warm_until",
                "reprice",
                "last_ref",
                "pair",
                "residual",
                "unmatched_at",
                "hold_residual",
                "activity",
            )
        }
        # Only open orders and the legs of an unresolved pair are needed
        # for settlement. Completed orders and fills live in the journal.
        orders = {k: o for k, o in self.broker.orders.items() if o.active or k in self.pair}
        balances = {v: replace(l, order_ids={}, fills={}) for v, l in self.ledgers.items()}
        data.update(
            account=replace(self.account, ledgers=balances),
            serial=self.broker.serial,
            orders=orders,
            consumed=self.broker.consumed,
            latency=self.broker.latency,
            count=self.tape.count,
            digest=self.tape.prefix_digest,
            recording_hash=self.tape.recording_hash,
        )
        if self.config.replay:
            data["replay_outcome"] = self.tape.outcome
        if self.tape.demo_cycle:
            data["demo_cycle"] = self.tape.demo_cycle
        if self.config.scheduled:
            data["schedule_start"] = self.schedule_start
        if self.config.live:
            shock = self.shocks[self.config.venue]
            data.update(
                live_rules=self.live_rules,
                min_live_seq=self.min_live_seq,
                books={},
                last_trade={},
                last_ref=D(0),
                reason="",
                shocks={
                    self.config.venue: Shock(
                        until=shock.until, reason="Cooldown" if shock.until else ""
                    )
                },
                orders={k: replace(o, ahead=D(0)) for k, o in orders.items()},
                count=0,
                digest="",
            )
        identifiers = (
            (self.session, venue, kind, identifier)
            for venue, ledger in self.ledgers.items()
            for kind, keys in (("order", ledger.order_ids), ("fill", ledger.fills))
            for identifier in keys
        )
        self.store.commit(data, self.pending, identifiers=identifiers)
        self.pending.clear()
        for venue, ledger in self.ledgers.items():
            ledger.archived = partial(self.store.seen, self.session, venue)
            ledger.order_ids.clear()
            ledger.fills.clear()
        del self.broker.executions[:-HISTORY_LIMIT]
        if len(self.broker.orders) > HISTORY_LIMIT:
            closed = [k for k in self.broker.orders if k not in orders]
            for key in closed[:-HISTORY_LIMIT]:
                del self.broker.orders[key]

    @classmethod
    def recover(cls, store, state):
        self = cls.__new__(cls)
        self.store = store
        self.pending = []
        self.last_plan = None
        self.candidates = self.skipped = self.routes = ()
        for key in (
            "session",
            "last_trade",
            "now",
            "control",
            "reason",
            "caution",
            "warm_until",
            "reprice",
            "last_ref",
            "pair",
            "residual",
            "unmatched_at",
            "activity",
        ):
            setattr(self, key, state[key])
        self.config = Config(**{**state["config"], "widths": tuple(state["config"]["widths"])})
        self.config.validate_source()
        self.schedule_start = state["schedule_start"] if self.config.scheduled else self.now
        if type(self.schedule_start) is not int or self.schedule_start > self.now:
            raise ValueError("Invalid start time in the schedule checkpoint.")
        self.hold_residual = state.get("hold_residual", False)
        self.deferred_warmup = False
        self.demo = not self.config.live and not self.config.replay
        self.live_rules = Rules(**state["live_rules"]) if self.config.live else None
        self.broker = Broker(Latency(**state["latency"]), self.log, live=self.config.live)
        self.broker.restore(state)
        if state.get("legacy_orders"):
            for order in self.broker.orders.values():
                if not order.active:
                    self.pending.append((order.created, "closed", replace(order, ahead=D(0))))
        self.account = Account.restore(state["account"])
        self.min_live_seq = state.get("min_live_seq", 0)
        # Older live checkpoints discarded taker deductions. A prior exit
        # or ordinary limit fill may have used the first book we see.
        if (
            self.config.live
            and "min_live_seq" not in state
            and not self.broker.consumed
            and (
                self.ledgers[self.config.venue].exit_used
                or (self.config.ordinary and self.broker.executions)
            )
        ):
            self.min_live_seq = None
        locked = {k for l in self.ledgers.values() for k in l.reserves}
        if locked != {o.id for o in self.broker.orders.values() if o.active}:
            raise ValueError("Checkpoint reservation mismatch. Restore the profile backup.")
        if (
            self.config.replay
            and self.control == "Paused"
            and not locked
            and store.replay_outcome(state) == "End of recording"
        ):
            # Older releases paused at EOF. Only a matching clean end in
            # this session's journal can establish completion without input.
            self.control = "Stopped"
        if self.config.live:
            self.tape = Tape(self.config, events=())
        elif self.demo:
            self.tape = Tape(self.config)
            self.tape.seek_demo(state)
        elif self.config.replay and self.status == "Stopped":
            outcome = state.get("replay_outcome") or store.replay_outcome(state)
            self.tape = Tape.stopped(self.config, state, outcome)
        else:
            self.tape = Tape(self.config, saved_count=state["count"])
            if self.config.replay:
                previous = state.get("recording_hash")
                if previous is None and self.broker.active:
                    self.tape.close()
                    raise ValueError(
                        "Older checkpoint cannot verify the remaining recording for pending orders. "
                        "Preserve this profile and use a new one."
                    )
                if previous is not None and self.tape.recording_hash != previous:
                    self.tape.close()
                    raise ValueError("Recording changed. Restore the original local recording.")
            for _ in range(state["count"]):
                if not self.tape.next:
                    self.tape.close()
                    raise ValueError("Recording truncated. Restore the original local recording.")
                self.tape.pop()
            if self.tape.prefix_digest != state["digest"]:
                self.tape.close()
                raise ValueError("Recording changed. Restore the original local recording.")
            if self.tape.next and self.tape.next.at <= self.now:
                self.tape.close()
                raise ValueError("Recording would rewind the checkpoint clock. Restore the original.")
        self.books = {
            v: Book(**{**b, "bids": tuple(map(tuple, b["bids"])), "asks": tuple(map(tuple, b["asks"]))})
            for v, b in state["books"].items()
        }
        self.shocks = {v: Shock.from_dict(d) for v, d in state["shocks"].items()}
        self._stop_completed_replay()
        if self.control != "Stopped":
            self.control = "Paused"
            if self._defer_warmup() and (self.demo or state.get("recording_hash")):
                self.deferred_warmup = True
            else:
                self.warm_until = max(self.now + 5000, self.warm_until)
        if self.config.live:
            venues.use_live_rules({self.config.venue: self.live_rules})
            self._disconnect()
        else:
            self.broker.cancel(self.now)
        if self.config.replay and self.status == "Stopped":
            self.log("recovery", "Stopped replay restored.")
        else:
            self.log("recovery", "Reconciling local orders. Resume manually after warm-up.")
        self._evaluate(False)
        store.confirm_recovery()
        self.save()
        return self

    def start(self):
        if self.control != "Ready":
            raise ValueError("Start requires a fresh preview.")
        self._require_live_ready()
        self.schedule_start = self.now
        self.control = "Running"
        self.log("start", self.config.template)
        self._evaluate(False)
        self.save()

    def _require_live_ready(self):
        if self.config.live:
            check_book(self.books[self.config.venue], self.now)
            if (
                self.reason
                or self.now < self.warm_until
                or venues.live_rules(self.config.venue) != self.live_rules
            ):
                raise ValueError(
                    f"Wait for current {self.config.venue} rules, fresh depth and a complete warm-up."
                )

    @property
    def archive_loss(self) -> bool:
        return (
            self.control == "Stopped"
            and (self.config.scheduled or self.config.replay or self.config.live)
            and bool(self.account.latch)
            and bool(self.account.missing or self.account.stale)
        )

    def command(self, action, config=None):
        if action in ("pause", "stop", "emergency"):
            if self.control != "Stopped":
                self.control = "Paused" if action == "pause" else "Stopped"
            if self.config.live and self.control == "Stopped":
                self._disconnect()
            else:
                self.broker.cancel(self.now)
        elif action == "resume":
            if self.control not in ("Paused", "Running") or self.broker.active or self.account.latch:
                raise ValueError("Resolve orders and review any latched loss before resuming.")
            self._require_live_ready()
            if self.residual or (not self.config.live and not self.tape.next):
                raise ValueError("Route frozen or recording ended. Stop before a new simulation.")
            self.control = "Running"
            if not self.config.scheduled:
                self.reprice = 0
        elif action == "review":
            if self.broker.active or self.control == "Running":
                raise ValueError("Pause and reconcile first.")
            if self.archive_loss:
                # No later mark can arrive. Archive the operator's acknowledgement
                # without rebasing losses or unlocking this stopped portfolio.
                source = (
                    "live paper" if self.config.live else "replay" if self.config.replay else "schedule"
                )
                self.log(
                    "loss acknowledgement",
                    f"{self.account.latch} Acknowledged at unpriced {source} end. New simulation only.",
                )
                self.account.latch = ""
            else:
                self.account.review()
                for ledger in self.ledgers.values():
                    ledger.buy_hold = False
        elif action == "hold":
            if not self.hedge_waiting:
                raise ValueError("No pending hedge decision.")
            self.hold_residual = True
        elif action == "exit":
            try:
                self._exit(config)
            except ValueError as exc:
                self.log("rejected", str(exc))
                self.save()
                raise ValueError(f"Loss exit rejected. {exc}") from exc
        else:
            raise ValueError("Unsupported command.")
        self.log(action, self.control)
        self._evaluate(False)
        self.save()

    def interrupt(self, reason):
        if self.config.live:
            self.live_tick(self.now, reason)
            return
        if self.control == "Running":
            self.control = "Paused"
        if self._defer_warmup():
            self.deferred_warmup = True
        else:
            self.warm_until = self.now + 5000
            self.reason = "Warming up after an interruption"
        self.broker.cancel(self.now)
        self.log("interlock", reason)
        self.save()

    def _exit(self, request):
        if self.config.scheduled:
            raise ValueError("Scheduled strategies cannot use the loss exit lab.")
        if self.control != "Paused" or self.broker.active:
            raise ValueError("Pause and wait for all paper orders to settle first.")
        if self.account.latch or self.reason:
            raise ValueError(self.account.latch or self.reason)
        if not self.config.live and not self.tape.next:
            raise ValueError("The recording has ended.")
        self._require_live_ready()
        if request is None:
            raise ValueError("Confirm the exit quantity, minimum price and maximum loss first.")
        c = replace(self.config, **{k: v for k, v in vars(request).items() if k.startswith("exit_")})
        if (
            c.exit_confirmed is not True
            or c.template == "Observe"
            or not all(positive(n) for n in (c.exit_price, c.exit_loss, c.exit_qty))
        ):
            raise ValueError("A separate simulation requires positive bounds and confirmation.")
        v = c.venue
        if c.cross:
            if self.residual <= 0:
                raise ValueError("Only a positive unmatched FIRO balance can be hedged.")
            if self.hold_residual:
                raise ValueError("You chose to hold the unmatched balance.")
            if self.hedge_remaining_ms < 0:
                raise ValueError("The hedge must arrive within 5 seconds of the mismatch.")
            v = self.broker.orders[self.pair[0]].q.venue
        rules = venues.RULES[v]
        qty, allowance = exit_room(c, self.ledgers.values())
        if qty < rules.step:
            raise ValueError(f"Less than {rules.step} FIRO remains under the session exit cap.")
        if allowance < 0:
            raise ValueError("The loss cap is below the session's already committed exit losses.")
        if c.cross:
            if self.residual < rules.step:
                raise ValueError(
                    f"Unmatched {self.residual} FIRO is below the {v} step of {rules.step}."
                )
            qty = min(qty, self.residual)
        q = Quote(
            v,
            "sell",
            up(c.exit_price, rules.tick),
            down(qty, rules.step),
            "ioc",
            "hedge" if c.cross else "exit",
        )
        self.log("bounded simulation", {"qty": qty, "loss": c.exit_loss, "price": c.exit_price})
        orders = self.broker.submit(
            [q],
            c.local(),
            self.ledgers,
            self.books,
            self.now,
            hedge_order_id=self.pair[0] if c.cross else None,
            raise_on_rejection=True,
        )
        if c.cross and orders:
            self.pair.append(orders[0].id)

    def _consume(self, *, opening=False):
        while self.tape.next and self.tape.next.at == self.now:
            if opening and self.tape.count >= _EVENT_LIMIT:
                raise ValueError(f"Opening must fit in the first {_EVENT_LIMIT:,} events.")
            event = self.tape.pop()
            if self.tape.record_error:
                self.log("recording error", self.tape.record_error)
                self.tape.record_error = ""
            if not self.demo:
                self.log(
                    "input",
                    event
                    if not self.config.replay
                    else {
                        "venue": event.venue,
                        "index": self.tape.count,
                        "digest": self.tape.prefix_digest,
                    },
                )
            if isinstance(event, Book):
                self.books[event.venue] = event
            else:
                self.last_trade[event.venue] = event.at
                if hasattr(self, "account"):
                    self.broker.trade(event, self.ledgers)

    def _reconcile_pair(self):
        if not self.pair:
            return
        orders = [self.broker.orders[k] for k in self.pair]
        if any(o.active for o in orders):
            return
        amount = sum((o.done if o.q.side == "buy" else -o.done for o in orders), D(0))
        if amount and amount != self.residual:
            if not self.residual:
                self.unmatched_at = self.now
            self.control = "Paused" if self.control != "Stopped" else self.control
            self.log("mismatch", f"Hold {amount:+} FIRO. Route frozen.")
        self.residual = amount
        if not amount:
            self.pair = []
            self.unmatched_at = 0
            self.hold_residual = False

    def _safety(self, material, remaining):
        self._reconcile_pair()
        # A verified offline decision is frozen in simulation time. Spend the
        # restart cooldown only after the decision and any pending hedge settle.
        if self.deferred_warmup and not self.broker.active and not self.hedge_waiting:
            if self.control != "Stopped":
                self.warm_until = max(self.now + 5000, self.warm_until)
            self.deferred_warmup = False
        marked = self.account.mark(self.books, self.config, self.now, remaining)
        failure = ""
        trusted = None
        try:
            trusted = reference(self.config, self.books, self.now)
        except ValueError as exc:
            failure = str(exc)
        alerts = []
        if material:
            self.caution = False
            for v, shock in self.shocks.items():
                book = self.books[v]
                caution, block = shock.update(book, self.now, failure)
                self.caution |= caution
                if block:
                    alerts.append(f"{v} {block}")
        elif failure and any(b.valid_until + 1 == self.now for b in self.books.values()):
            # Expiry can change reference agreement without a price observation.
            # As for a market event, only a valid local book can latch a shock.
            for v, shock in self.shocks.items():
                with suppress(ValueError):
                    check_book(self.books[v], self.now)
                    shock.trip(self.now, failure)
                    alerts.append(f"{v} {failure}")
        if not marked:
            self.warm_until = self.now + 5000
            for shock in self.shocks.values():
                shock.healthy_since = None
            return f"Stale or insufficient depth. {self.account.missing} FIRO unpriced.", None
        if self.account.latch:
            if self.control == "Running":
                self.control = "Paused"
            return self.account.latch, None
        if any(o.state == "unknown" for o in self.broker.active):
            self.warm_until = self.now + 5000
            return "Unknown order. Keeping its reservation until reconciliation.", None
        if alerts:
            return "Shock · " + " / ".join(alerts), None
        if not material and any(shock.until for shock in self.shocks.values()):
            return self.reason or "Shock cooldown", None
        if failure:
            return failure, None
        if self.now < self.warm_until:
            return "Warming up after an interruption", None
        return "", trusted

    def _schedule(self, ledger, remaining, typical):
        c = self.config
        if self.control == "Stopped":
            return (), ("Schedule stopped.",)
        if self.now + self.broker.latency.cancel >= self.schedule_end:
            self.broker.cancel(self.now)
            return (), ("Finishing the schedule.",)
        if self.broker.active:
            if self.now + self.broker.latency.cancel >= self.reprice:
                self.broker.cancel(self.now)
            return (), ("Waiting for the scheduled order to settle.",)
        if self.now < self.reprice:
            return (), ("Waiting for the next scheduled minute.",)
        # Each minute unlocks another share. Only fills count against it.
        released = c.schedule_amount * self._schedule_minute / c.duration_min
        return scheduled_plan(
            c,
            ledger,
            self.books,
            self.now,
            self.caution,
            typical,
            min(c.schedule_amount, released) - self.schedule_done,
            remaining=remaining,
        )

    def _evaluate(self, material):
        previous = self.reason
        caution = self.caution
        # Price holdings and new orders against liquidity left after fills.
        # The reference, shock history and holding benchmark use the original tape.
        remaining = {v: self.broker.remaining(book) for v, book in self.books.items()}
        self.reason, trusted = self._safety(material, remaining)
        if previous != self.reason:
            self.log("safety", self.reason or "Healthy again")
        if (
            self.config.scheduled
            and self.control != "Stopped"
            and (self.now >= self.schedule_end or self.schedule_done >= self.config.schedule_amount)
        ):
            self.broker.cancel(self.now)
            self.candidates = self.routes = ()
            if self.config.live and self.broker.active:
                self.skipped = ("Waiting for final trade reports.",)
                return
            self.control = "Stopped"
            if self.config.live:
                self._disconnect()
                self.account.mark(self.books, self.config, self.now)
            self.skipped = ("Schedule finished.",)
            self.log("schedule finished", {"executed": self.schedule_done})
            return
        if self.reason:
            self.broker.cancel(self.now)
            self.candidates = ()
            self.skipped = (self.reason,)
            self.routes = ()
            return
        _, single = trusted
        c = self.config.local()
        ledger = self.ledgers[c.venue]
        typical = self.shocks[c.venue].typical or depth(self.books[c.venue])
        for venue, account in self.ledgers.items():
            book = remaining[venue]
            if book.bids and book.asks:
                breaches = account.exposure_breaches(c, book)
            else:
                breaches = dict.fromkeys(("buy", "sell"), f"{venue} snapshot liquidity exhausted")
            for order in self.broker.active:
                if order.q.venue == venue and order.q.side in breaches and not order.cancel_at:
                    self.log("risk", breaches[order.q.side])
                    self.broker.cancel(self.now, [order])
        if not c.live and (c.cross or self.config.template == "Observe"):
            self.routes = scan(c, self.ledgers, self.books, self.now, remaining=remaining)
        if c.cross:
            if self.caution:
                self.candidates = ()
                self.skipped = ("Caution. Fixed-size probes suspended.",)
                self.broker.cancel(self.now)
                return
            best = max((r for r in self.routes if not r.reason), key=lambda r: r.surplus, default=None)
            self.candidates = (best.buy, best.sell) if best else ()
            self.skipped = tuple(r.reason for r in self.routes if r.reason)
        elif c.scheduled:
            self.candidates, self.skipped = self._schedule(ledger, remaining, typical)
        else:
            # Price a replacement against balances after bot cancels. Manual locks remain.
            shadow = replace(
                ledger,
                reserves={k: r for k, r in ledger.reserves.items() if r.quote.strategy == "manual"},
            )
            self.candidates, self.skipped = range_plan(
                c, shadow, self.books, self.now, self.caution, typical, remaining=remaining
            )
        plan = (self.candidates, self.skipped)
        if plan != self.last_plan:
            self.log("plan", {"approved": self.candidates, "skipped": self.skipped})
            self.last_plan = plan
        if self.control != "Running" or c.template == "Observe":
            return
        if c.cross:
            if self.candidates and not self.pair and self.now >= self.reprice:
                orders = self.broker.submit(self.candidates, c, self.ledgers, self.books, self.now)
                self.pair = [o.id for o in orders]
                self.reprice = self.now + 15000
            return
        active = self.broker.active
        # Enforce current liquidity and one-book limits even between refreshes.
        # Never wait for a replacement timer to remove an oversized order.
        for o in active:
            if o.state in ("cancel pending", "unknown"):
                continue
            budget = c.order_cap(single=single, caution=self.caution)
            i = 0 if o.q.side == "buy" else 1
            share = c.participation if c.scheduled else D(".10")
            limit = min(depth(remaining[o.q.venue])[i], typical[i]) * share
            value = (o.q.qty - o.done) * o.q.price
            if c.scheduled and o.q.side == "buy":
                value *= 1 + c.fee
            if o.q.qty - o.done > limit or value > budget:
                self.broker.cancel(self.now, [o])
        if c.scheduled:
            if self.candidates:
                self.broker.submit(self.candidates, c, self.ledgers, self.books, self.now, typical)
                self.reprice = self.now + 60_000
            return
        if self.caution and not caution:
            self.broker.cancel(self.now)
            self.reprice = 0
        if c.template == "Two-sided range" and ledger.buy_hold:
            self.broker.cancel(self.now, [o for o in active if o.q.side == "buy"])
        if self.now < self.reprice:
            return
        step = venues.RULES[c.venue].step
        kept = retained(active, self.candidates, self.now, step)
        missing = [q for n, q in enumerate(self.candidates) if n not in kept.values()]
        stale = [o for o in active if o.id not in kept]
        # The plan checks each bid against its own ask. A refill must also clear
        # fees and edge against an older order kept on the other side.
        for o in active:
            for q in missing if o.id in kept else ():
                if q.side == o.q.side:
                    continue
                bid, ask = (q.price, o.q.price) if q.side == "buy" else (o.q.price, q.price)
                shortfall = spread_shortfall(c, min(q.qty, o.q.qty - o.done), bid, ask, step)
                if shortfall:
                    self.log("risk", f"{o.id} against the new {q.side} at {q.price}. {shortfall}")
                    stale.append(o)
                    break
        if stale:
            self.broker.cancel(self.now, stale)
            return
        # The plan assumed no bot orders. Size a missing ask to the lots the kept
        # orders leave free. If a refill still cannot be reserved beside them,
        # release its side first or the opposite side if that is all we kept.
        trial = replace(ledger, reserves=dict(ledger.reserves), order_ids=dict(ledger.order_ids))
        for n, q in enumerate(missing):
            if q.side == "sell":
                free = sum(
                    a for floor, _, a in trial.floors(c, Fee(c.fee), c.venue) if floor <= q.price
                )
                q = replace(q, qty=down(min(q.qty, free), step))
            try:
                trial.reserve(f"refill/{n}", q, c, remaining[c.venue], self.now, typical=typical)
                missing[n] = q
            except ValueError:
                same_side = [o for o in active if o.q.side == q.side]
                self.broker.cancel(self.now, same_side or active)
                return
        for quote in missing:
            self.broker.submit([quote], c, self.ledgers, self.books, self.now, typical)
        self.reprice = self.now + 15000

    def _valid_live(self, now, event):
        if (
            not isinstance(event, (Book, LiveTrade))
            or event.venue != self.config.venue
            or type(event.at) is not int
            or event.at < 0
            or event.at != now
        ):
            return False
        try:
            if isinstance(event, Book):
                check_book(event, now)
                if type(event.seq) is not int or event.seq < 0:
                    return False
                # Even after a reconnect, refuse to rewind past demand or
                # supply already consumed by a simulated taker.
                used = self.broker.consumed.get(self.config.venue)
                if self.min_live_seq is None:
                    self.min_live_seq = event.seq + 1
                if event.seq < self.min_live_seq or (used and event.seq < used["seq"]):
                    return False
                previous = self.books.get(self.config.venue)
                if (
                    previous
                    and previous.healthy
                    and (
                        event.seq < previous.seq
                        or event.seq == previous.seq
                        and event != replace(previous, at=now, expires_at=event.expires_at)
                    )
                ):
                    return False
                levels = event.bids + event.asks
            else:
                if (
                    event.side not in ("buy", "sell")
                    or type(event.executed_at) is not int
                    or not 0 <= event.executed_at <= event.at
                    or type(event.uncertainty_ms) is not int
                    or not 0 <= event.uncertainty_ms <= event.at - event.executed_at
                    or now - event.executed_at > MAX_FEED_AGE
                    # Never rewrite a fill or queue position already reported
                    # to the operator. Interrupt on a cross-frame time reversal.
                    or event.executed_at < self.last_trade.get(self.config.venue, 0)
                    or not positive(event.price)
                    or not positive(event.qty)
                ):
                    return False
                levels = ((event.price, event.qty),)
            return all(not (p % self.live_rules.tick or q % self.live_rules.step) for p, q in levels)
        except (ValueError, TypeError, ArithmeticError):
            return False

    def _disconnect(self):
        if self.control != "Stopped":
            self.control = "Paused"
        # Only simulated orders exist. Invalidate them before accepting a new
        # snapshot, even if a pending arrival or cancel was due in the gap.
        self.broker.cancel(self.now)
        for order in self.broker.active:
            self.broker._finish(order, self.ledgers[self.config.venue], "canceled")
        self.books[self.config.venue] = Book(
            self.config.venue, (), (), self.now, healthy=False, reason="Disconnected"
        )
        self.shocks[self.config.venue].healthy_since = None
        self.last_trade.clear()
        if not self.config.scheduled:
            self.reprice = 0

    def _interrupt_live(self, now):
        self.now = now
        self._disconnect()
        self._evaluate(False)
        self.log("interlock", "Live feed interrupted")
        self.save()

    def live_tick(self, now: int, event: Book | LiveTrade | str | None = None, *, still_current=None):
        """Accept one public increment or age the book using the worker's UTC clock."""
        if not self.config.live:
            raise ValueError("Live ticks require a live paper session.")
        if type(now) is not int or now < self.now:
            self.live_tick(self.now, "clock")
            raise ValueError("Live UTC time must be monotonic integer milliseconds.")
        if self.control == "Stopped":
            return
        if venues.live_rules(self.config.venue) != self.live_rules or (
            event is not None and not self._valid_live(now, event)
        ):
            self._interrupt_live(now)
            return
        self._advance(now, event, still_current=still_current)

    def advance(self, until, *, wait_for_hedge=False):
        if self.config.live:
            return self.live_tick(until)
        self._advance(until, wait_for_hedge=wait_for_hedge)

    def _stop_completed_replay(self):
        if (
            self.config.replay
            and self.tape.next is None
            and not self.tape.error
            and not any(o.active for o in self.broker.orders.values())
            and not any(ledger.reserves for ledger in self.ledgers.values())
        ):
            self.control = "Stopped"

    def _advance(self, until, event=None, *, wait_for_hedge=False, still_current=None):
        """Visit every input and broker deadline in chronological order."""
        if until < self.now:
            raise ValueError("Event time moved backwards.")
        while self.now < until or event is not None:
            if self.config.scheduled and self.control == "Stopped" and not self.broker.active:
                return
            # Inspect the book at a reconciled mismatch without looking
            # ahead or spending the operator's simulated hedge deadline.
            if wait_for_hedge and self.hedge_waiting:
                return
            if self.config.replay and not self.tape.next and not self.broker.active:
                # Preserve the last executable mark for review. Outstanding cancels
                # still run to completion before the replay clock can stop.
                return
            if self.config.live and not self.books[self.config.venue].healthy:
                # A closed session has no broker work and no usable depth.
                # Do not replay warm-up timers across an hours-long gap.
                self.now = until
                if self.config.scheduled and self.now >= self.schedule_end:
                    self._evaluate(False)
                    self.save()
                    return
                if not isinstance(event, Book):
                    return
                self.warm_until = self.now + 5000
            deadlines = [t for t in self.broker.deadlines(self.now) if t > self.now]
            deadlines.extend(t for t in (self.reprice, self.warm_until) if t > self.now)
            if self.config.scheduled:
                cancel = self.broker.latency.cancel
                # Allocation advances even if the preceding slice was skipped.
                # A submitted order still has its own full-minute reprice delay.
                release = self.schedule_start + self._schedule_minute * 60_000
                if release < self.schedule_end:
                    deadlines.append(release)
                deadlines.extend(
                    t
                    for t in (self.reprice - cancel, self.schedule_end - cancel, self.schedule_end)
                    if t > self.now
                )
            if self.tape.next:
                deadlines.append(self.tape.next.at)
            # Evaluate staleness even during silence.
            deadlines.extend(
                b.valid_until + 1 for b in self.books.values() if b.valid_until >= self.now
            )
            self.now = min(until, *deadlines) if deadlines else until
            if self.now not in deadlines and event is None:
                break
            material = bool(self.tape.next and self.tape.next.at == self.now)
            if material:
                self._consume()
            if self.config.live:
                book = self.books[self.config.venue]
                if book.healthy and self.now > book.valid_until:
                    self._disconnect()
                    self.warm_until = self.now + 5000
                if event is not None and self.now == until:
                    if isinstance(event, Book):
                        self.books[self.config.venue] = event
                        material = True
                    elif self.books[self.config.venue].healthy:
                        self.last_trade[self.config.venue] = event.executed_at
                        fills = len(self.broker.executions)
                        self.broker.trade(event, self.ledgers)
                        # A print without a fill changes only volatile queue
                        # position. Do not write a checkpoint per market print.
                        if self.now not in deadlines and len(self.broker.executions) == fills:
                            return
                    event = None
            self.broker.settle(self.now, self.books, self.ledgers, self.config.local())
            if not self.config.live and self.tape.next is None:
                if self.control == "Running" or (self.config.replay and material):
                    if self.control == "Running":
                        self.control = "Paused"
                    self.broker.cancel(self.now)
                    self.log("end", self.tape.error or "End of recording")
                self._stop_completed_replay()
            self._evaluate(material)
            self.save()
            # An earlier broker deadline can block on SQLite while this
            # public event is still waiting to be applied.
            if event is not None and still_current is not None and not still_current():
                self._interrupt_live(until)
                return
