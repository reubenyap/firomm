"""Single-writer paper engine. Event time drives the simulator, never wall time."""

from contextlib import suppress
from dataclasses import replace
from decimal import Decimal as D
from hashlib import sha256

from . import venues
from .account import Account
from .broker import Broker, Latency
from .model import VENUES, Book, Config, Quote
from .risk import check_book, depth, down, up
from .store import dumps
from .strategy import Shock, range_plan, reference, scan


class Tape:
    """One scheduling lookahead. Verify the recording and consumed prefix separately."""

    def __init__(self, config, events=None):
        source = sha256() if config.replay and events is None else None
        if events is None:
            events = (
                venues.replay(config.replay, fingerprint=source) if config.replay else venues.demo()
            )
        self.stream = iter(events)
        self.count = 0
        self.digest = sha256()
        self.next = next(self.stream, None)
        self.recording_hash = source.hexdigest() if source is not None else None
        self.file = None
        self.error = ""
        self.record_error = ""

    @property
    def preview_digest(self):
        return self.recording_hash, self.digest.digest()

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
                # A failed export must not drop or repeat the input. Never
                # append to a potentially incomplete final line.
                failed, self.file = self.file, None
                with suppress(OSError):
                    failed.close()
                self.record_error = f"Recording stopped. {exc}"
        self.digest.update(dumps(event).encode())
        self.count += 1
        try:
            self.next = next(self.stream, None)
        except (OSError, ValueError, ArithmeticError) as exc:
            self.error = f"Replay halted. {exc}"
            self.next = None
        if self.next and self.next.at < event.at:
            self.error = "Replay halted. Out-of-order event."
            self.next = None
        return event


class Engine:
    def __init__(self, config, store=None, *, events=None, latency=None, session=1):
        self.config = config
        self.store = store
        self.session = session
        self.broker = Broker(latency or Latency(), self.log)
        self.tape = Tape(config, events)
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
        self.last_ref = D(0)
        self.pair = []
        self.residual = D(0)
        self.unmatched_at = 0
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
        while self.tape.next:
            self.now = self.tape.next.at
            self._consume()
            need = 3 if config.cross else 1 if config.single else 2
            available = {v for v, b in self.books.items() if b.healthy and 0 <= self.now - b.at <= 2000}
            if config.venue in available and len(available) >= need:
                break
            if self.tape.count > 10000:
                raise ValueError("Missing opening snapshots in the first 10,000 events.")
        else:
            if len(self.books) == 1 and not config.single:
                raise ValueError("Only one book found. Single-book paper mode requires opt-in.")
            raise ValueError("No opening book for the selected venues.")
        for v in self.shocks:
            check_book(self.books[v], self.now)
        if config.replay and not self.tape.next:
            raise ValueError(self.tape.error or "Recording ends at the opening snapshots.")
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
        self.log("opening", self.account.ledgers)
        self._evaluate(True)
        if self.reason:
            raise ValueError(self.reason)

    @property
    def ledgers(self):
        return self.account.ledgers

    @property
    def status(self):
        if self.control == "Stopped":
            return "Stopping" if self.broker.active else "Stopped"
        if self.account.latch:
            return "Hard stop"
        if self.control == "Running" and self.reason:
            return "Suspended"
        return self.control

    def log(self, kind, data):
        # Freeze at event time, before another transition changes the lock.
        if self.store:
            from .store import loads

            self.pending.append((self.now, kind, loads(dumps(data))))
        if kind in ("configuration", "opening", "input", "plan", "checkpoint"):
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
        if not self.store:
            return
        data = {
            k: getattr(self, k)
            for k in (
                "session",
                "config",
                "account",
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
                "activity",
            )
        }
        data.update(
            serial=self.broker.serial,
            orders=self.broker.orders,
            executions=self.broker.executions,
            consumed=self.broker.consumed,
            latency=self.broker.latency,
            count=self.tape.count,
            digest=self.tape.digest.hexdigest(),
            recording_hash=self.tape.recording_hash,
        )
        self.store.commit(data, self.pending)
        self.pending.clear()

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
        self.broker = Broker(Latency(**state["latency"]), self.log)
        self.broker.restore(state)
        if self.control == "Stopped" and not self.broker.active and self.config.replay:
            self.tape = Tape(self.config, events=())
        else:
            self.tape = Tape(self.config)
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
            if self.tape.digest.hexdigest() != state["digest"]:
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
        self.account = Account.restore(state["account"])
        locked = {k for l in self.ledgers.values() for k in l.reserves}
        if locked != {o.id for o in self.broker.orders.values() if o.active}:
            raise ValueError("Checkpoint reservation mismatch. Restore the profile backup.")
        if self.control != "Stopped":
            self.control = "Paused"
            self.warm_until = max(self.now + 5000, self.warm_until)
        self.broker.cancel(self.now)
        self.log("recovery", "Reconciling local orders. Resume manually after warm-up.")
        self._evaluate(False)
        store.confirm_recovery()
        self.save()
        return self

    def start(self):
        if self.control != "Ready":
            raise ValueError("Start requires a fresh preview.")
        self.control = "Running"
        self.log("start", self.config.template)
        self._evaluate(False)
        self.save()

    def command(self, action, config=None):
        if action in ("pause", "stop", "emergency"):
            if self.control != "Stopped":
                self.control = "Paused" if action == "pause" else "Stopped"
            self.broker.cancel(self.now)
        elif action == "resume":
            if self.control not in ("Paused", "Running") or self.broker.active or self.account.latch:
                raise ValueError("Resolve orders and review any latched loss before resuming.")
            if self.residual or not self.tape.next:
                raise ValueError("Route frozen or recording ended. Stop before a new simulation.")
            self.control = "Running"
            self.reprice = 0
        elif action == "review":
            if self.broker.active or self.control == "Running":
                raise ValueError("Pause and reconcile first.")
            if (
                self.control == "Stopped"
                and self.config.replay
                and self.tape.next is None
                and self.account.latch
                and (self.account.missing or self.account.stale)
            ):
                # No later mark can arrive. Archive the operator's acknowledgement
                # without rebasing losses or unlocking this stopped portfolio.
                self.log(
                    "loss acknowledgement",
                    f"{self.account.latch} Acknowledged at unpriced replay end. New simulation only.",
                )
                self.account.latch = ""
            else:
                self.account.review()
                for ledger in self.ledgers.values():
                    ledger.buy_hold = False
        elif action == "exit":
            self._exit(config)
        else:
            raise ValueError("Unsupported command.")
        self.log(action, self.control)
        self._evaluate(False)
        self.save()

    def interrupt(self, reason):
        if self.control == "Running":
            self.control = "Paused"
        self.warm_until = self.now + 5000
        self.reason = "Warming up after an interruption"
        self.broker.cancel(self.now)
        self.log("interlock", reason)
        self.save()

    def _exit(self, request):
        if (
            self.control != "Paused"
            or self.broker.active
            or self.account.latch
            or self.reason
            or not self.tape.next
        ):
            raise ValueError("Pause, reconcile and resolve all safety holds first.")
        c = replace(self.config, **{k: v for k, v in vars(request).items() if k.startswith("exit_")})
        if (
            not c.exit_confirmed
            or c.template == "Observe"
            or not all(n.is_finite() and n > 0 for n in (c.exit_price, c.exit_loss, c.exit_qty))
        ):
            raise ValueError("A separate simulation requires positive bounds and confirmation.")
        v = c.venue
        if c.cross:
            if self.residual <= 0 or self.now + self.broker.latency.submit > self.unmatched_at + 5000:
                raise ValueError("Only a long residual can be hedged within 5 seconds.")
            v = self.broker.orders[self.pair[0]].q.venue
        rules = venues.RULES[v]
        qty = min(c.exit_qty - self.ledgers[v].exit_used, self.residual if c.cross else c.exit_qty)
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
        )
        if c.cross and orders:
            self.pair.append(orders[0].id)

    def _consume(self):
        while self.tape.next and self.tape.next.at == self.now:
            event = self.tape.pop()
            if self.tape.record_error:
                self.log("recording error", self.tape.record_error)
                self.tape.record_error = ""
            self.log(
                "input",
                event
                if not self.config.replay
                else {
                    "venue": event.venue,
                    "index": self.tape.count,
                    "digest": self.tape.digest.hexdigest(),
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

    def _safety(self, material, remaining):
        self._reconcile_pair()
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
        if not material and any(shock.until for shock in self.shocks.values()):
            return self.reason or "Shock cooldown", None
        if alerts:
            return "Shock · " + " / ".join(alerts), None
        if failure:
            return failure, None
        if self.now < self.warm_until:
            return "Warming up after an interruption", None
        return "", trusted

    def _evaluate(self, material):
        previous = self.reason
        caution = self.caution
        # Price holdings and new orders against liquidity left after fills.
        # The reference, shock history and holding benchmark use the original tape.
        remaining = {v: self.broker.remaining(book) for v, book in self.books.items()}
        self.reason, trusted = self._safety(material, remaining)
        if previous != self.reason:
            self.log("safety", self.reason or "Healthy again")
        if self.reason:
            self.broker.cancel(self.now)
            self.candidates = ()
            self.skipped = (self.reason,)
            self.routes = ()
            return
        mid, single = trusted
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
        if c.cross or self.config.template == "Observe":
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
            budget = c.order_value / (2 if self.caution else 1)
            if single:
                budget /= 2
            i = 0 if o.q.side == "buy" else 1
            limit = min(depth(remaining[o.q.venue])[i], typical[i]) / 10
            if o.q.qty - o.done > limit or (o.q.qty - o.done) * o.q.price > budget:
                self.broker.cancel(self.now, [o])
        if self.caution and not caution:
            self.broker.cancel(self.now)
            self.reprice = 0
        if c.template == "Two-sided range" and ledger.buy_hold:
            self.broker.cancel(self.now, [o for o in active if o.q.side == "buy"])
        if self.now < self.reprice:
            return
        if active:
            if (
                self.last_ref
                and abs(mid / self.last_ref - 1) < D(".002")
                and all(self.now - o.created < 90000 for o in active)
            ):
                self.reprice = self.now + 15000
                return
            self.broker.cancel(self.now)
            return
        for quote in self.candidates:
            self.broker.submit([quote], c, self.ledgers, self.books, self.now, typical)
        self.last_ref = mid
        self.reprice = self.now + 15000

    def advance(self, until):
        """Visit every input and broker deadline in chronological order."""
        if until < self.now:
            raise ValueError("Event time moved backwards.")
        while self.now < until:
            if self.config.replay and not self.tape.next and not self.broker.active:
                # Preserve the last executable mark for review. Outstanding cancels
                # still run to completion before the replay clock can stop.
                return
            deadlines = [t for t in self.broker.deadlines(self.now) if t > self.now]
            deadlines.extend(t for t in (self.reprice, self.warm_until) if t > self.now)
            if self.tape.next:
                deadlines.append(self.tape.next.at)
            # Evaluate staleness even during silence.
            deadlines.extend(b.at + 2001 for b in self.books.values() if b.at + 2001 > self.now)
            self.now = min(until, *deadlines) if deadlines else until
            if self.now not in deadlines:
                break
            material = bool(self.tape.next and self.tape.next.at == self.now)
            if material:
                self._consume()
            self.broker.settle(self.now, self.books, self.ledgers, self.config.local())
            if not self.tape.next and self.control == "Running":
                self.control = "Paused"
                self.broker.cancel(self.now)
                self.log("end", self.tape.error or "End of recording")
            self._evaluate(material)
            self.save()
