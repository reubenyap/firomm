"""The only owner of decision state and SQLite. No UI calls or network event loop."""

import time
from contextlib import closing
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread

from .dashboard import export, preview, snapshot
from .engine import Engine
from .model import LIVE_VENUES, MAX_FEED_AGE, Book, Command, Config, LiveTrade, Rules, Trade, View
from .risk import check_book
from .store import Store, writer_lock
from .venues import local_path, use_live_rules, write_event


class Market:
    """One connection generation. Only the desk worker consumes its event queue."""

    def __init__(self, venue, offset, generation):
        if venue == "MEXC":
            from .mexc_feed import MarketFeed
        elif venue == "NonKYC":
            from .nonkyc_feed import MarketFeed
        else:
            raise ValueError("Unsupported public market.")

        self.venue = venue

        self.offset = offset
        self.queue = Queue(maxsize=128)
        self.overflow = Event()
        self.feed = MarketFeed(self.publish)
        self.book = self.rules = None
        self.status = "Connecting to FIRO/USDT…"
        self.generation = generation
        self.failed = False
        try:
            self.feed.start()
        except RuntimeError:
            raise ValueError(f"Could not start the {venue} reader. Try connecting again.") from None

    def publish(self, event):
        try:
            self.queue.put_nowait(event)
        except Full:
            self.overflow.set()

    def invalidate(self, engine, now, message):
        self.generation += 1
        self.book = None
        self.status = message
        if engine.config.live and engine.control != "Stopped":
            engine.live_tick(max(now, engine.now), "disconnect")

    def update(self, engine, clock):
        if self.failed:
            return
        active = engine.config.live and engine.control != "Stopped"
        # A live tick can block on a checkpoint. Recheck the clock and feed
        # before each queued event and once more before the final idle tick.
        for left in range(self.queue.qsize(), -1, -1):
            now = int(clock() * 1000) + self.offset
            failure = ""
            if not self.feed.is_alive():
                # A terminal refusal may have been dropped from a full queue.
                failure = (
                    self.feed.stop_reason or f"{self.venue} reader stopped. Disconnect and reconnect."
                )
            elif self.overflow.is_set() or (active and engine.now > now + MAX_FEED_AGE):
                failure = "Feed backlog or clock shift. Disconnect and reconnect."
            if failure:
                self.failed = True
                self.rules = None
                self.invalidate(engine, now, failure)
                self.feed.stop()
                return
            if not left:
                break
            event = self.queue.get_nowait()
            if isinstance(event, str):
                self.invalidate(engine, now, event)
                self.rules = None
                continue
            if isinstance(event, Rules):
                if self.rules and event != self.rules:
                    self.invalidate(engine, now, "FIRO rules changed. Waiting for fresh depth.")
                if active and event != engine.live_rules:
                    self.invalidate(engine, now, "FIRO rules changed. Stop and start a new simulation.")
                elif not self.book:
                    self.status = "Waiting for a matching FIRO/USDT depth update."
                self.rules = event
                continue
            if not self.rules or not isinstance(event, (Book, Trade)):
                continue
            if event.venue != self.venue:
                self.invalidate(engine, now, "Unexpected venue. Waiting for fresh depth.")
                self.rules = None
                continue
            if active and self.rules != engine.live_rules:
                continue
            at = event.at + self.offset
            # Preserve source deadlines and execution times even if the
            # simulation clock has advanced since the reader queued the event.
            expires = at + MAX_FEED_AGE
            if isinstance(event, Book):
                expires = event.valid_until + self.offset
                event = replace(event, at=at, expires_at=expires)
            elif isinstance(event, LiveTrade):
                executed = event.executed_at + self.offset
                if (
                    not 0 <= executed <= at
                    or type(event.uncertainty_ms) is not int
                    or not 0 <= event.uncertainty_ms <= at - executed
                ):
                    self.invalidate(
                        engine, now, f"Invalid {self.venue} trade time. Waiting for fresh depth."
                    )
                    continue
                expires = executed + MAX_FEED_AGE
                event = replace(event, executed_at=executed)
            if not at <= now <= expires or (active and engine.now > expires):
                self.invalidate(engine, now, f"Delayed {self.venue} data. Waiting for a fresh book.")
                continue
            if self.book and (at if isinstance(event, Book) else now) > self.book.valid_until:
                self.invalidate(engine, at, f"{self.venue} depth stale. Waiting for a fresh book.")
            if isinstance(event, Book):
                try:
                    check_book(event, now)
                except ValueError:
                    self.invalidate(engine, now, "Invalid depth. Waiting for a fresh book.")
                    continue
                self.book = event
                self.status = "Live prices   /   Virtual funds"
            if active and self.book:
                if type(event) is Trade and at < engine.now:
                    continue
                stamp = max(at, engine.now)
                deadline = min(expires, self.book.valid_until)

                def still_current(at=at, deadline=deadline):
                    return (
                        self.feed.is_alive()
                        and not self.overflow.is_set()
                        and at <= int(clock() * 1000) + self.offset <= deadline
                    )

                engine.live_tick(stamp, replace(event, at=stamp), still_current=still_current)
                if engine.control != "Stopped" and not engine.books[self.venue].healthy:
                    self.book = None
                    self.generation += 1
                    self.status = f"Book invalid. Waiting for a new {self.venue} snapshot."
        if self.book and now > self.book.valid_until:
            self.invalidate(engine, now, f"{self.venue} depth stale. Waiting for a fresh book.")
        if active and now > engine.now and (self.book or engine.config.scheduled):
            engine.live_tick(now)


class Worker(Thread):
    def __init__(self, profile: Path, clock=time.monotonic, wall=time.time):
        super().__init__(name="paper-engine")
        self.profile = profile
        self.clock = clock
        self.wall = wall
        self.commands = Queue()
        self._setup_beats = None
        self.views = Queue(maxsize=1)
        self.failed = Event()
        # Set while the paper desk has failed but this thread still holds the writer
        # lock. Only then may the window offer recovery of real orders.
        self.profile_held = Event()
        self._closing = Event()
        self.preview_digest = None
        self.request_id = 0
        self.request = None
        self.text = ""
        self.message = ""
        self.engine = None
        self.market = self.comparison = None
        self.schedule_offset = None
        self.live_generation = 0
        self.live_preview = None

    def disconnect(self):
        if self.comparison:
            self.comparison.feed.stop()
            self.comparison = None
        if self.market:
            self.market.feed.stop()
            self.market.invalidate(self.engine, self.engine.now, "Disconnected")
            self.live_generation = self.market.generation
            self.market = None
        self.preview_digest = self.live_preview = None
        self.text = ""

    def market_view(self):
        primary = self.market
        if not primary:
            return {"live_generation": self.live_generation}
        markets = (primary, self.comparison) if self.comparison else (primary,)
        now = int(self.clock() * 1000) + primary.offset
        books = {
            m.venue: m.book
            for m in markets
            if m.book and not m.overflow.is_set() and m.book.at <= now <= m.book.valid_until
        }
        if not self.comparison:
            return {
                "live_venue": primary.venue,
                "live_status": primary.status
                if not primary.book or books
                else "Waiting for fresh depth.",
                "live_ready": bool(books),
                "live_book": books.get(primary.venue),
                "live_generation": primary.generation,
            }
        return {
            "live_venue": "Compare",
            "live_status": "   /   ".join(
                f"{m.venue} live" if m.venue in books else f"{m.venue} {m.status}" for m in markets
            ),
            "live_generation": primary.generation,
            "comparison": (books, {m.venue: m.rules for m in markets}, now),
        }

    def live_book(self, *, opening=False):
        market = self.market
        if self.comparison or not market or not market.book or market.overflow.is_set():
            raise ValueError("Connect and wait for current single-venue depth.")
        now = int(self.clock() * 1000) + market.offset
        if opening and abs(int(self.wall() * 1000) - now) > 2000:
            raise ValueError("Clock changed. Disconnect and reconnect before a new simulation.")
        check_book(market.book, now)
        if (
            self.engine.config.live
            and self.engine.control != "Stopped"
            and self.engine.live_rules != market.rules
        ):
            raise ValueError(f"{market.venue} rules changed. Stop and create a new simulation.")
        return market.book

    def send(self, command: Command):
        if command.action == "close":
            self._closing.set()
        elif self.failed.is_set():
            return
        # Record arrival on the UI thread. A long recording hash can keep
        # the worker from processing an otherwise healthy heartbeat queue.
        beats = self._setup_beats
        if command.action == "heartbeat" and beats is not None:
            beats.append(self.clock())
        self.commands.put(command)

    def poll(self):
        try:
            return self.views.get_nowait()
        except Empty:
            return None

    def close(self):
        self.send(Command("close"))
        self.join()

    def publish(self, view):
        self.poll()
        self.views.put_nowait(view)

    def recording(self, path):
        e = self.engine
        if path and (self.market or e.config.live):
            raise ValueError("Recording live market data is disabled.")
        if e.tape.file:
            recording = e.tape.file
            e.tape.file = None
            recording.close()
        if path:
            if e.control not in ("Running", "Paused"):
                raise ValueError("Start a simulation before recording.")
            if not e.tape.next:
                raise ValueError("The replay has ended. Start another simulation before recording.")
            if (
                e.status not in ("Running", "Paused")
                or e.reason
                or not e.ledgers.keys() <= e.books.keys()
            ):
                raise ValueError("Wait for healthy opening books before recording.")
            for book in e.books.values():
                check_book(book, e.now)
            target = local_path(path)
            if target.suffix.lower() != ".jsonl":
                raise ValueError("Use a new .jsonl file.")
            recording = target.open("xb", buffering=0)
            try:
                for b in sorted(e.books.values(), key=lambda b: b.at):
                    write_event(recording, b)
            except Exception:
                recording.close()
                raise
            e.tape.file = recording
            self.message = "Recording normalized events locally."

    def handle(self, cmd):
        e = self.engine
        self.message = ""
        if cmd.action == "connect":
            if self.market or (not e.config.live and e.status not in ("Ready", "Stopped")):
                raise ValueError("Stop the current simulation before connecting.")
            venue = cmd.path or "MEXC"
            if venue not in (*LIVE_VENUES, "Compare"):
                raise ValueError("Unknown live data source.")
            if e.config.live and e.control != "Stopped" and venue != e.config.venue:
                raise ValueError(f"Reconnect to {e.config.venue} or stop the current simulation.")
            self.disconnect()
            # Preserve the active schedule's time base across reconnects.
            if e.config.live and e.config.scheduled and e.control != "Stopped":
                offset = self.schedule_offset
            else:
                offset = int(self.wall() * 1000) - int(self.clock() * 1000)
            if venue == "Compare":
                self.market = Market("MEXC", offset, self.live_generation)
                try:
                    self.comparison = Market("NonKYC", offset, self.live_generation)
                except Exception:
                    self.disconnect()
                    raise
            else:
                self.market = Market(venue, offset, self.live_generation)
        elif cmd.action == "disconnect":
            self.disconnect()
        elif cmd.action == "preview":
            self.request_id = cmd.request_id
            self.request = cmd.config
            self.preview_digest = self.live_preview = None
            try:
                if e.status not in ("Ready", "Stopped") or e.account.latch:
                    raise ValueError("Stop, resolve orders and review any loss stop first.")
                if (
                    cmd.config.live != bool(self.market)
                    or self.comparison
                    or (self.market and cmd.config.venue != self.market.venue)
                ):
                    raise ValueError("Select the current data source and preview again.")
                if cmd.config.live:
                    book = self.live_book(opening=True)
                    use_live_rules({self.market.venue: self.market.rules})
                    candidate = Engine(cmd.config, events=[book], session=e.session + 1)
                    self.live_preview = (candidate.config, self.clock() + 30, self.market.generation)
                else:
                    use_live_rules({})
                    candidate = Engine(cmd.config, session=e.session + 1)
                with closing(candidate.tape):
                    self.text = preview(candidate)
                self.preview_digest = candidate.tape.preview_digest
            except (ValueError, OSError, ArithmeticError) as exc:
                self.text = str(exc)
                self.live_preview = None
            finally:
                use_live_rules({e.config.venue: e.live_rules} if e.live_rules else {})
        elif cmd.action == "start":
            if (
                self.preview_digest is None
                or cmd.request_id != self.request_id
                or cmd.config != self.request
                or e.status not in ("Ready", "Stopped")
                or e.account.latch
                or cmd.config.live != bool(self.market)
                or self.comparison
                or (self.market and cmd.config.venue != self.market.venue)
            ):
                raise ValueError("Preview the current settings before starting.")
            self.recording("")
            candidate = None
            try:
                if cmd.config.live:
                    book = self.live_book(opening=True)
                    config, deadline, generation = self.live_preview
                    if self.clock() >= deadline or generation != self.market.generation:
                        raise ValueError("Live preview expired. Preview the latest book.")
                    use_live_rules({self.market.venue: self.market.rules})
                    candidate = Engine(config, self.store, events=[book], session=e.session + 1)
                    # Paper orders cannot arrive before the operator presses Start.
                    candidate.now = int(self.clock() * 1000) + self.market.offset
                    check_book(book, candidate.now)
                else:
                    use_live_rules({})
                    candidate = Engine(cmd.config, self.store, session=e.session + 1)
                    if (
                        preview(candidate) != self.text
                        or candidate.tape.preview_digest != self.preview_digest
                    ):
                        raise ValueError("Opening data changed. Preview again.")
                candidate.start()
            except Exception:
                if candidate:
                    candidate.tape.close()
                use_live_rules({e.config.venue: e.live_rules} if e.live_rules else {})
                raise
            self.engine = candidate
            self.schedule_offset = (
                self.market.offset if self.market and candidate.config.scheduled else None
            )
            self.preview_digest = self.request = self.live_preview = None
            self.text = ""
            e.tape.close()
        elif cmd.action == "export":
            export(e, cmd.path)
            self.message = "Saved fills without identifiers or profile data."
        elif cmd.action == "record":
            self.recording(cmd.path)
        else:
            if e.config.live and cmd.action in ("resume", "exit"):
                self.live_book()
            if e.control == "Ready":
                e.store = self.store
            e.command(cmd.action, cmd.config)
            if cmd.action in ("stop", "emergency"):
                # Even a failed recording flush must leave the stop committed.
                self.preview_digest = self.request = self.live_preview = None
                self.text = ""
                self.recording("")
                if cmd.action == "emergency":
                    self.disconnect()

    def run(self):
        try:
            with closing(writer_lock(self.profile)) as lock:
                try:
                    self._run_desk(lock)
                except Exception as exc:  # noqa: BLE001 - stop trading before releasing the profile
                    # The paper desk is unusable, but the order journal and the key vault
                    # do not depend on it. Say that the profile is still ours before the
                    # Error view is published.
                    self.profile_held.set()
                    try:
                        self._fail(exc)
                        # Qt may still be handling an order or editing its key. Keep
                        # the writer lock until the window has finished closing.
                        self._closing.wait()
                    finally:
                        self.profile_held.clear()
        except Exception as exc:  # noqa: BLE001 - profile busy or unwritable, or close failure
            self._fail(exc)

    def _run_desk(self, lock):
        with closing(Store(self.profile, lock)) as store:
            self.store = store
            state = store.read()
            self.engine = Engine.recover(store, state) if state else Engine(Config(), session=0)
            self._run_session()

    def _run_session(self):
        try:
            self.loop()
        finally:
            if self.comparison:
                self.comparison.feed.stop()
            if self.market:
                self.market.feed.stop()
            self.engine.tape.close()

    def _fail(self, exc):
        self.failed.set()
        config = self.engine.config if self.engine else Config()
        message = f"Engine halted. {exc}"
        if self.engine:
            pending = [order.id for order in self.engine.broker.active]
            if pending:
                message += " Unresolved orders " + ", ".join(pending) + "."
            message += " Restart to reconcile the last saved state."
        self.publish(
            View("REPLAY" if config.replay else "PAPER", "Error", False, config, (), (), message)
        )

    def loop(self):
        now = last = heartbeat = self.clock()
        start_ready = last
        then = wall = self.wall()
        # After a restart use UTC once to account for downtime. Never let a
        # subsequent wall-clock correction finish or freeze a running schedule.
        e = self.engine
        if e.config.live and e.config.scheduled and self.schedule_offset is None:
            self.schedule_offset = max(e.now, int(wall * 1000)) - int(now * 1000)
        dirty = True
        while True:
            e = self.engine
            if (
                e.config.live
                and e.config.scheduled
                and e.control != "Stopped"
                and (not self.market or self.market.failed)
            ):
                at = min(int(now * 1000) + self.schedule_offset, e.schedule_end)
                if at > e.now:
                    e.live_tick(at)
                    dirty = True
            if dirty:
                self.publish(
                    snapshot(
                        self.engine,
                        preview=self.text,
                        valid=self.preview_digest is not None,
                        request_id=self.request_id,
                        preview_config=self.request,
                        message=self.message,
                        **self.market_view(),
                    )
                )
                dirty = False
            try:
                cmd = self.commands.get(timeout=0.10)
            except Empty:
                cmd = None
            now = self.clock()
            wall = self.wall()
            elapsed = now - last
            jump = elapsed > 2 or elapsed < 0 or abs(wall - then - elapsed) > 2
            if jump or (heartbeat is not None and now - heartbeat > 3):
                heartbeat = None
                if e.control in ("Running", "Paused") or any(not o.cancel_at for o in e.broker.active):
                    e.interrupt(
                        "Clock jump, sleep or lost UI heartbeat. Check the desk before resuming."
                    )
                    self.message = "Clock or UI interrupted. Review and resume manually."
                    dirty = True
                if jump:
                    last, then = now, wall
                    if self.market:
                        self.disconnect()
                        self.message = "Clock changed. Reconnect manually."
                        dirty = True
            if cmd and cmd.action == "close":
                if e.control != "Ready":
                    if e.control == "Running":
                        e.command("pause")
                    e.save()
                return
            if self.market and (not cmd or cmd.action not in ("stop", "emergency", "disconnect")):
                self.market.update(e, self.clock)
                if self.comparison:
                    self.comparison.update(e, self.clock)
                if self.live_preview:
                    _, deadline, generation = self.live_preview
                    if now >= deadline or generation != self.market.generation or not self.market.book:
                        self.live_preview = self.preview_digest = None
                        self.text = "Live preview expired. Go back and preview fresh prices."
                        dirty = True
                dirty |= now - last >= 0.20
            if cmd and cmd.action == "heartbeat":
                if not jump:
                    if heartbeat is None:
                        # Ready desks have no advancing tape on which to warm up.
                        start_ready = now + 5
                        if e.control == "Paused" and not e.deferred_warmup and not e.hedge_waiting:
                            e.warm_until = max(e.warm_until, e.now + 5000)
                    heartbeat = now
            elif cmd:
                if (
                    cmd.action in ("preview", "start")
                    and cmd.config
                    and cmd.config.replay
                    and not self.market
                    and e.status in ("Ready", "Stopped")
                ):
                    self._setup_beats = []
                try:
                    if cmd.action in ("start", "resume", "exit") and (
                        heartbeat is None or (cmd.action != "resume" and now < start_ready)
                    ):
                        raise ValueError(
                            "Clock or UI interrupted. Wait for a fresh heartbeat and warm-up."
                        )
                    self.handle(cmd)
                except (ValueError, ArithmeticError, OSError) as exc:
                    self.message = str(exc)
                finally:
                    beats, self._setup_beats = self._setup_beats, None
                dirty = True
                if beats is not None and heartbeat is not None:
                    # Exclude verified preparation time from the replay clock.
                    # Keep normal interlocks on sleep, clock skew or a stalled UI.
                    finished, after = self.clock(), self.wall()
                    samples = [now, *beats, finished]
                    if (
                        samples[1] - heartbeat <= 3
                        and all(0 <= b - a <= 2 for a, b in pairwise(samples))
                        and abs(after - wall - (finished - now)) <= 2
                    ):
                        if beats:
                            heartbeat = beats[-1]
                        last, then = finished, after
                        continue
                if self.engine is not e:
                    last, then = now, wall
                    continue
            if now - last >= 0.20:
                if (
                    not e.config.live
                    and e.control != "Ready"
                    and (
                        e.status != "Stopped"
                        or (e.account.latch and not e.config.replay and not e.config.scheduled)
                    )
                ):
                    recording = e.tape.file is not None
                    e.advance(e.now + round((now - last) * 1000), wait_for_hedge=True)
                    if recording and e.tape.file is None:
                        self.message = (
                            "Recording stopped after a write failure. Check Activity for details."
                        )
                    elif recording and e.status == "Stopped":
                        try:
                            self.recording("")
                        except OSError:
                            self.message = "Could not finish the local recording. Check the file."
                    dirty = True
                last, then = now, wall
