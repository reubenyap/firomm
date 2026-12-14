"""The only owner of decision state and SQLite. No UI calls or network event loop."""

import time
from contextlib import closing
from pathlib import Path
from queue import Empty, Queue
from threading import Thread

from .dashboard import export, preview, snapshot
from .engine import Engine
from .model import Command, Config, View
from .risk import check_book
from .store import Store
from .venues import local_path, write_event


class Worker(Thread):
    def __init__(self, profile: Path, clock=time.monotonic, wall=time.time):
        super().__init__(name="paper-engine")
        self.profile = profile
        self.clock = clock
        self.wall = wall
        self.commands = Queue()
        self.views = Queue(maxsize=1)
        self.preview_digest = None
        self.request_id = 0
        self.request = None
        self.text = ""
        self.message = ""
        self.engine = None

    def send(self, command: Command):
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
            recording = target.open("x", encoding="utf8")
            try:
                for b in sorted(e.books.values(), key=lambda b: b.at):
                    write_event(recording, b)
                recording.flush()
            except Exception:
                recording.close()
                raise
            e.tape.file = recording
            self.message = "Recording normalized events locally."

    def handle(self, cmd):
        e = self.engine
        self.message = ""
        if cmd.action == "preview":
            self.request_id = cmd.request_id
            self.request = cmd.config
            self.preview_digest = None
            try:
                if e.status not in ("Ready", "Stopped") or e.account.latch:
                    raise ValueError("Stop, resolve orders and review any loss stop first.")
                candidate = Engine(cmd.config, session=e.session + 1)
                with closing(candidate.tape):
                    self.text = preview(candidate)
                self.preview_digest = candidate.tape.preview_digest
            except (ValueError, OSError, ArithmeticError) as exc:
                self.text = str(exc)
        elif cmd.action == "start":
            if (
                self.preview_digest is None
                or cmd.request_id != self.request_id
                or cmd.config != self.request
                or e.status not in ("Ready", "Stopped")
            ):
                raise ValueError("Preview the current settings before starting.")
            self.recording("")
            candidate = Engine(cmd.config, self.store, session=e.session + 1)
            try:
                if (
                    preview(candidate) != self.text
                    or candidate.tape.preview_digest != self.preview_digest
                ):
                    raise ValueError("Opening data changed. Preview again.")
                candidate.start()
            except Exception:
                candidate.tape.close()
                raise
            self.engine = candidate
            self.preview_digest = self.request = None
            self.text = ""
            e.tape.close()
        elif cmd.action == "export":
            export(e, cmd.path)
            self.message = "Saved fills without identifiers or profile data."
        elif cmd.action == "record":
            self.recording(cmd.path)
        else:
            if e.control == "Ready":
                e.store = self.store
            e.command(cmd.action, cmd.config)
            if cmd.action in ("stop", "emergency"):
                # Even a failed recording flush must leave the stop committed.
                self.preview_digest = self.request = None
                self.text = ""
                self.recording("")

    def run(self):
        try:
            with closing(Store(self.profile)) as store:
                self.store = store
                state = store.read()
                self.engine = Engine.recover(store, state) if state else Engine(Config(), session=0)
                try:
                    self.loop()
                finally:
                    self.engine.tape.close()
        except Exception as exc:  # noqa: BLE001 - all worker failures must surface on the desk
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
        last = heartbeat = self.clock()
        start_ready = last
        then = self.wall()
        dirty = True
        while True:
            if dirty:
                self.publish(
                    snapshot(
                        self.engine,
                        preview=self.text,
                        valid=self.preview_digest is not None,
                        request_id=self.request_id,
                        preview_config=self.request,
                        message=self.message,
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
            e = self.engine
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
            if cmd and cmd.action == "close":
                if e.control != "Ready":
                    if e.control == "Running":
                        e.command("pause")
                    e.save()
                return
            if cmd and cmd.action == "heartbeat":
                if not jump:
                    if heartbeat is None:
                        # Ready desks have no advancing tape on which to warm up.
                        start_ready = now + 5
                        if e.control == "Paused":
                            e.warm_until = max(e.warm_until, e.now + 5000)
                    heartbeat = now
            elif cmd:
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
                dirty = True
                if self.engine is not e:
                    last, then = now, wall
                    continue
            if now - last >= 0.20:
                if e.control != "Ready" and (e.status != "Stopped" or e.account.latch):
                    recording = e.tape.file is not None
                    e.advance(e.now + round((now - last) * 1000))
                    if recording and e.tape.file is None:
                        self.message = (
                            "Recording stopped after a write failure. Check Activity for details."
                        )
                    dirty = True
                last, then = now, wall
