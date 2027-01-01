"""End-to-end decision and recovery tests using only virtual time and local fixtures."""

import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from firomm.broker import Latency, Order
from firomm.dashboard import preview, snapshot
from firomm.engine import Engine, retained
from firomm.model import EPOCH, TEMPLATES, Quote, Trade, preset
from firomm.store import Store, dumps, loads
from firomm.strategy import spread_shortfall
from firomm.venues import demo, record, replay, write_event

PROTECTED = preset("Protected range")
CROSS = preset("Cross-venue lab")


def opening():
    return list(islice(demo(), 3))


def move(book, at, delta):
    def shift(levels):
        return tuple((p + D(delta), q) for p, q in levels)

    return replace(book, at=at, bids=shift(book.bids), asks=shift(book.asks), seq=book.seq + 1)


class ExecutionLiquidityTests(unittest.TestCase):
    def sell_best_bid(self, inventory, deeper):
        first = replace(opening()[0], bids=((D(".5499"), D(100)), *deeper))
        following = replace(first, bids=deeper or first.bids, at=EPOCH + 1000, seq=first.seq + 1)
        cfg = replace(PROTECTED, inventory=D(inventory), low=D(0), single=True, order_value=D(10))
        e = Engine(cfg, events=[first, following])
        initial = e.account.equity
        e.start()
        e.command("pause")
        e.advance(EPOCH + 500)
        e.command(
            "exit",
            replace(cfg, exit_confirmed=True, exit_qty=D(100), exit_price=D(".54"), exit_loss=D(2)),
        )
        e.advance(EPOCH + 700)
        self.assertEqual(e.ledgers["MEXC"].firo, inventory - 100)
        self.assertEqual(e.account.equity, initial)
        self.assertEqual(e.account.benchmark, initial)
        self.assertEqual(e.books["MEXC"], first)
        return e

    def test_consumed_liquidity_cannot_inflate_the_peak(self):
        e = self.sell_best_bid(180, ((D(".10"), D(200)),))
        self.assertEqual(e.account.peak, e.account.opening)
        e.advance(EPOCH + 1000)
        self.assertFalse(e.account.latch)
        self.assertEqual(e.account.drawdown, 0)

    def test_depleted_snapshot_blocks_quotes_without_moving_reference(self):
        e = self.sell_best_bid(100, ())
        self.assertFalse(e.candidates)
        self.assertIn("exhausted", e.skipped[0])
        e = self.sell_best_bid(250, ((D(".5495"), D(30)), (D(".5430"), D(200))))
        bid = next(q for q in e.candidates if q.side == "buy")
        self.assertEqual(bid.qty, D(3))  # 10% of the 30 FIRO still within 1%
        self.assertEqual(bid.price, D(".5445"))  # external midpoint remains 0.55

    def test_scanner_cannot_reuse_both_executed_levels(self):
        a, b, c = opening()
        a = replace(a, bids=((D(".5459"), D(500)),), asks=((D(".5461"), D(50)), (D(".55"), D(450))))
        b = replace(b, bids=((D(".5539"), D(50)), (D(".55"), D(450))), asks=((D(".5541"), D(500)),))
        e = Engine(CROSS, events=[a, b, c, replace(c, at=EPOCH + 1000)])
        e.start()
        e.advance(EPOCH + 300)
        self.assertEqual(len(e.broker.executions), 2)
        route = next(
            r
            for r in e.routes
            if r.buy.venue == a.venue and r.sell.venue == b.venue and r.buy.qty == 50
        )
        self.assertEqual((route.buy_vwap, route.sell_vwap), (D(".55"), D(".55")))
        self.assertLess(route.surplus, 0)
        self.assertTrue(route.reason)


class RequoteTests(unittest.TestCase):
    """A refresh replaces only the orders that no longer match the plan."""

    def run_desk(self, trades=(), shift="0", book=None, **changes):
        book = book or opening()[0]
        later = [
            replace(move(book, EPOCH + 1000 * n, shift if n >= 3 else "0"), seq=book.seq + n)
            for n in range(1, 181)
        ]
        events = sorted([book, *later, *trades], key=lambda event: event.at)
        with TemporaryDirectory() as folder:  # only tapes the replay validator accepts
            record(Path(folder) / "tape.jsonl", events, permitted=True)
            events = list(replay(Path(folder) / "tape.jsonl"))
        self.config = replace(PROTECTED, single=True, **changes)
        e = Engine(self.config, events=events)
        e.start()
        e.advance(EPOCH + 1000)
        return e, {o.q.price: o.id for o in e.broker.active}

    def resting(self, e):
        return {o.q.price: o.id for o in e.broker.active if o.state == "acknowledged"}

    def test_unchanged_prices_keep_their_queue_position(self):
        book = opening()[0]
        book = replace(
            book,
            bids=tuple(sorted((*book.bids, (D(".5445"), D(50))), reverse=True)),
            asks=tuple(sorted((*book.asks, (D(".5555"), D(50))))),
        )
        print_ahead = Trade("MEXC", "sell", D(".5445"), D(20), EPOCH + 2500)
        e, first = self.run_desk([print_ahead], book=book)
        self.assertEqual(set(first), {D(".5445"), D(".5555")})
        e.advance(EPOCH + 100000)  # past the 90 second mark, 80 seconds before the tape ends
        self.assertEqual(self.resting(e), first)
        self.assertEqual({o.q.side: o.ahead for o in e.broker.active}, {"buy": 30, "sell": 50})
        self.assertFalse(e.broker.executions)

    def test_filled_bid_returns_while_the_ask_rests(self):
        e, first = self.run_desk([Trade("MEXC", "sell", D(".5445"), D(100), EPOCH + 2500)])
        e.advance(EPOCH + 20000)
        now = self.resting(e)
        self.assertEqual(e.broker.orders[first[D(".5445")]].state, "filled")
        self.assertEqual(now[D(".5555")], first[D(".5555")])
        self.assertNotEqual(now[D(".5445")], first[D(".5445")])

    def test_price_move_replaces_only_the_drifted_side(self):
        # A 0.556 basis pins the ask at its protected floor, above the planned width.
        e, first = self.run_desk(shift="-0.0017", basis=D(".556"))
        e.advance(EPOCH + 20000)
        now = self.resting(e)
        self.assertEqual(now[D(".5599")], first[D(".5599")])
        self.assertEqual(set(now), {D(".5428"), D(".5599")})

    def test_close_levels_match_their_own_price_first(self):
        # 100 and 110 bp bids sit 11 bp apart, inside the 20 bp drift tolerance.
        fill_inner = Trade("MEXC", "sell", D(".5445"), D("4.59"), EPOCH + 2500)
        e, first = self.run_desk([fill_inner], widths=(D(100), D(110)))
        self.assertEqual(len(first), 4)
        e.advance(EPOCH + 20000)
        now = self.resting(e)
        self.assertEqual(e.broker.orders[first[D(".5445")]].state, "filled")
        self.assertNotEqual(now[D(".5445")], first[D(".5445")])
        self.assertEqual(now[D(".5439")], first[D(".5439")])
        self.assertEqual(e.broker.serial, 5)  # four openers and one refill, no duplicate

    def test_refill_clears_costs_against_the_retained_side(self):
        tight = {
            "basis": D(".50"),
            "widths": (D(20),),
            "edge_bp": D(5),
            "adverse_bp": D(0),
            "latency_bp": D(0),
        }
        for side, price, shift, pair in (
            ("sell", ".5487", "0.0008", {D(".5495"), D(".5521")}),
            ("buy", ".5513", "-0.0008", {D(".5479"), D(".5505")}),
        ):
            with self.subTest(aggressor=side):
                e, first = self.run_desk(
                    [Trade("MEXC", side, D(price), D(100), EPOCH + 2500)], shift, **tight
                )
                self.assertEqual(set(first), {D(".5487"), D(".5513")})
                for t in range(2500, 20001, 250):
                    e.advance(EPOCH + t)
                    bids = [o.q.price for o in e.broker.active if o.q.side == "buy"]
                    asks = [o.q.price for o in e.broker.active if o.q.side == "sell"]
                    if bids and asks:
                        problem = spread_shortfall(self.config, D(1), max(bids), min(asks), D(".01"))
                        self.assertFalse(problem, f"{max(bids)} / {min(asks)} at {t} ms")
                self.assertEqual(len(e.broker.executions), 1)
                self.assertEqual(set(self.resting(e)), pair)
                self.assertFalse(set(self.resting(e).values()) & set(first.values()))

    def rejections(self, e):
        return [row for row in e.activity if row[1] == "rejected"]

    def test_opposite_bid_replans_when_it_blocks_the_refill_under_the_open_value_cap(self):
        book = replace(opening()[0], bids=((D(".5399"), D(1000)),), asks=((D(".5401"), D(1000)),))
        e, first = self.run_desk(
            [Trade("MEXC", "buy", D(".5454"), D(10), EPOCH + 2500)],
            "-.0009",
            book,
            inventory=D(95),
            budget=D("499.75"),
            basis=D(".5"),
            order_value=D(10),
        )
        e.advance(EPOCH + 15000)
        # The retained bid and new ask would exceed the 9.995 USDT open cap.
        bid = e.broker.orders[first[D(".5346")]]
        self.assertEqual(bid.state, "cancel pending")
        self.assertIn(bid.id, e.ledgers["MEXC"].reserves)
        e.advance(EPOCH + 16000)
        self.assertEqual(set(self.resting(e)), {D(".5337"), D(".5445")})
        self.assertFalse(self.rejections(e))

    def test_oversized_order_is_replaced_at_its_own_level(self):
        # The fill lifts the FIRO weight past the deadband, so each bid target shrinks.
        e, _ = self.run_desk(
            [Trade("NonKYC", "sell", D(".54450"), D(5), EPOCH + 2500)],
            "-0.00055",
            opening()[2],
            venue="NonKYC",
            inventory=D("214.28"),
            widths=(D(100), D(110)),
        )
        e.advance(EPOCH + 20000)
        bids = {o.q.price: o.q.qty for o in e.broker.active if o.q.side == "buy"}
        self.assertEqual(bids, {D(".54395"): D("4.5936"), D(".54340"): D("4.5983")})
        self.assertFalse(self.rejections(e))

    def test_refill_ask_fits_the_lots_a_kept_ask_leaves_free(self):
        # The 0.5599 ask keeps 1 cheap FIRO locked. A later buy adds 2 FIRO, then
        # 1 FIRO, of cheap lots. The plan assumes all of them are free at 0.5555.
        for bought, why in ((2, "resized to the free lots"), (1, "too small, so replanned")):
            with self.subTest(why):
                prints = [
                    Trade("MEXC", "sell", D(".5445"), D(1), EPOCH + 2500),
                    Trade("MEXC", "buy", D(".5599"), D(5), EPOCH + 3500),
                    Trade("MEXC", "sell", D(".5445"), D(bought), EPOCH + 16500),
                    Trade("MEXC", "buy", D(".5555"), D(2), EPOCH + 32000),
                ]
                e, _ = self.run_desk(prints, basis=D(".556"), widths=(D(100), D(180)))
                e.advance(EPOCH + 40000)
                self.assertFalse(self.rejections(e))
                last = e.broker.executions[-1]
                self.assertEqual((last["side"], last["price"], last["qty"]), ("sell", D(".5555"), 2))

    def test_size_tolerance_is_one_step_at_any_price(self):
        def kept(resting_price, planned_price, planned_qty):
            order = Order("P1", Quote("NonKYC", "buy", D(resting_price), D(4)), 0, 150)
            plan = (Quote("NonKYC", "buy", D(planned_price), D(planned_qty)),)
            return bool(retained([order], plan, 15000, D(".0001")))

        for planned in (".54370", ".54530"):  # 14.69 bp either side of the resting price
            with self.subTest(planned=planned):
                self.assertTrue(kept(".54450", planned, "4"))
                self.assertTrue(kept(".54450", planned, "3.9999"))
                self.assertFalse(kept(".54450", planned, "3.9998"))
                self.assertTrue(kept(".54450", planned, "4.0083"))


class EngineTests(unittest.TestCase):
    def test_oldest_protected_lot_includes_unknown_starting_basis(self):
        e = Engine(replace(PROTECTED, basis=None))
        e.start()
        self.assertEqual(dict(snapshot(e).metrics)["Oldest protected lot"], "0 s")
        e.advance(EPOCH + 9000)
        self.assertGreater(len(e.ledgers["MEXC"].lots), 1)
        metrics = dict(snapshot(e).metrics)
        self.assertEqual(metrics["Oldest protected lot"], "9 s")
        self.assertEqual(metrics["Open P&L"], "Unknown")

    def test_observe_separates_price_opportunity_from_execution(self):
        e = Engine(preset("Observe"))
        e.start()
        e.advance(EPOCH + 20_000)
        tables = {t.name: t.rows for t in snapshot(e).tables}
        route = next(r for r in tables["Scanner"] if r[:3] == ("NonKYC", "Biconomy", "50"))
        self.assertIn("Meets price and cost thresholds", route[-1])
        self.assertIn("Observe only", route[-1])
        self.assertTrue(any(r[-1] == "Estimated" for r in tables["Candidates"]))
        self.assertFalse(e.broker.orders or e.broker.executions)

    def test_delay_and_invalid_successor(self):
        for args in ({"submit": 0}, {"second_leg": -1}, {"cancel": 0}):
            with self.assertRaisesRegex(ValueError, "positive"):
                Latency(**args)
        first = opening()
        last = replace(first[0], at=EPOCH + 200, seq=100)
        e = Engine(PROTECTED, events=first + [last, replace(last, at=EPOCH + 100)])
        e.start()
        e.advance(EPOCH + 250)
        self.assertEqual(e.books["MEXC"], last)
        self.assertIsNone(e.tape.next)
        self.assertIn("Out-of-order", snapshot(e).message)
        self.assertEqual(e.status, "Paused")
        e.advance(EPOCH + 1000)
        self.assertEqual(e.now, EPOCH + 1000)

    def test_benchmark_shortfall_does_not_hide_loss(self):
        e = Engine(PROTECTED)
        l = e.ledgers["MEXC"]
        q = Quote("MEXC", "sell", D(".56"), D(10))
        l.reserve("sale", q, PROTECTED, e.books["MEXC"], EPOCH)
        l.fill("sale", "execution", q.qty, q.price, EPOCH)
        e.books["MEXC"] = replace(e.books["MEXC"], bids=((D(".45"), D(175)),))
        e.account.mark(e.books, PROTECTED, EPOCH)
        self.assertTrue(e.account.latch)
        self.assertEqual(e.account.missing, 0)
        self.assertGreater(e.account.benchmark_missing, 0)

    def test_sparse_polling_preserves_deadlines(self):
        first = opening()
        events = [replace(b, at=EPOCH + t) for t in range(0, 40000, 2000) for b in first]
        states = []
        for step in (100, 30000):
            e = Engine(PROTECTED, events=events)
            e.start()
            for t in range(step, 30001, step):
                e.advance(EPOCH + t)
            states.append(dumps(snapshot(e)))
        self.assertEqual(*states)

    def test_unpriced_depth_crash_keeps_shock_cooldown(self):
        first = opening()
        events = first + [replace(b, at=EPOCH + 1000, bids=b.bids[:1]) for b in first]
        events.extend(replace(b, at=EPOCH + t) for t in range(2000, 15000, 1000) for b in first)
        e = Engine(PROTECTED, events=events)
        e.start()
        e.advance(EPOCH + 10000)
        self.assertEqual(e.status, "Suspended")
        self.assertIn("Cooldown", e.reason)

    def test_every_template_is_deterministic(self):
        for name in TEMPLATES:
            states = []
            for _ in range(2):
                e = Engine(preset(name))
                self.assertIn("30%", preview(e))
                e.start()
                e.advance(EPOCH + 65000)
                self.assertEqual(bool(e.broker.executions), name != "Observe")
                self.assertTrue(all(l.free_cash >= 0 and l.free_firo >= 0 for l in e.ledgers.values()))
                states.append(dumps(snapshot(e)))
            self.assertEqual(*states)

    def test_config_validation_and_single_book(self):
        for changes in (
            {"fee": D("NaN")},
            {"max_qty": D("Infinity")},
            {"lower": D(".56")},
            {"deadband": D(0)},
            {"order_value": D(0)},
            {"basis": D(0)},
        ):
            with self.assertRaises(ValueError):
                Engine(replace(PROTECTED, **changes))
        with self.assertRaisesRegex(ValueError, "opt-in"):
            Engine(PROTECTED, events=opening()[:1])
        e = Engine(replace(PROTECTED, single=True), events=opening()[:1])
        for q in e.candidates:
            self.assertLessEqual(q.price * q.qty, D("2.50"))

    def test_loss_of_credible_references_cancels_full_size(self):
        first = opening()
        thin = [
            replace(b, at=EPOCH + 500, seq=b.seq + 1, bids=((b.bids[0][0], D(1)),)) for b in first[1:]
        ]
        e = Engine(
            replace(PROTECTED, single=True), events=first + thin + [move(first[0], EPOCH + 1000, 0)]
        )
        e.start()
        self.assertEqual(len(e.broker.active), 2)
        e.advance(EPOCH + 500)
        self.assertTrue(all(o.state == "cancel pending" for o in e.broker.active))
        self.assertEqual(len(e.candidates), 2)
        self.assertTrue(all(q.price * q.qty <= D("2.50") for q in e.candidates))
        e.advance(EPOCH + 850)
        self.assertFalse(e.broker.active)

    def test_pending_cancel_timeout_never_green_and_late_fill(self):
        e = Engine(PROTECTED, latency=Latency(cancel=5500, lost_ack=True))
        e.start()
        e.advance(EPOCH + 160)
        self.assertEqual(e.status, "Suspended")
        e.command("emergency")
        e.advance(EPOCH + 2300)
        l = e.ledgers["MEXC"]
        self.assertEqual(e.status, "Stopping")
        self.assertTrue(all(o.state == "unknown" for o in e.broker.active))
        self.assertEqual(e.broker.active[0].done, 4)
        self.assertGreater(l.cash - l.free_cash, 0)
        self.assertIn("P00000001", snapshot(e).message)
        with self.assertRaises(ValueError):
            e.command("resume")
        e.advance(EPOCH + 5800)
        self.assertEqual(e.status, "Stopped")
        self.assertEqual(len(e.broker.orders), 2)
        self.assertFalse(l.reserves)
        self.assertGreater(l.cash, 0)
        self.assertGreater(l.firo, PROTECTED.inventory)

    def test_queue_touch_and_partial(self):
        e = Engine(PROTECTED)
        e.start()
        o = e.broker.active[0]
        old = e.books["MEXC"]
        e.books["MEXC"] = replace(old, bids=old.bids + ((o.q.price, D(6)),))
        e.advance(EPOCH + 200)
        self.assertEqual(o.ahead, 6)
        e.books["MEXC"] = old
        e.advance(EPOCH + 500)
        self.assertEqual(o.done, 0)
        t = Trade("MEXC", "sell", o.q.price, D(4), e.now)
        e.broker.trade(t, e.ledgers)
        self.assertEqual(o.ahead, 2)
        self.assertEqual(o.done, 0)
        e.broker.trade(t, e.ledgers)
        self.assertEqual(o.done, 2)
        self.assertEqual(o.state, "partially filled")

    def test_arrival_maker_rejection_and_ordinary_limit(self):
        for ordinary in (False, True):
            e = Engine(replace(PROTECTED, ordinary=ordinary))
            e.start()
            o = e.broker.active[0]
            e.books["MEXC"] = move(e.books["MEXC"], EPOCH + 100, "-.006")
            e.broker.settle(EPOCH + 150, e.books, e.ledgers)
            self.assertEqual(o.state, "filled" if ordinary else "rejected")
            if ordinary:
                self.assertLess(e.broker.executions[0]["price"], o.q.price)
                self.assertGreater(e.broker.executions[0]["fee"], 0)
            else:
                self.assertFalse(e.broker.executions)

    def test_pair_partial_at_arrival_and_fok(self):
        for kind, net in (("ioc", 4), ("fok", 10)):
            e = Engine(replace(CROSS, route_kind=kind))
            e.start()
            buy = Quote("MEXC", "buy", D(".5501"), D(10), kind, "cross")
            sell = Quote("Biconomy", "sell", D(".5548"), D(10), kind, "cross")
            e.books["Biconomy"] = move(e.books["Biconomy"], EPOCH, ".0049")
            pair = e.broker.submit([buy, sell], CROSS.local(), e.ledgers, e.books, e.now)
            self.assertEqual(len(pair), 2)
            e.pair = [o.id for o in pair]
            b = e.books["Biconomy"]
            e.books["Biconomy"] = replace(b, bids=((sell.price, D(6)),) + b.bids[1:])
            e.advance(EPOCH + 300)
            self.assertEqual(e.residual, net)
            self.assertEqual(e.status, "Paused")
            self.assertFalse(e.broker.active)
            self.assertFalse(any(l.reserves for l in e.ledgers.values()))
            with self.assertRaises(ValueError):
                e.command("resume")
            e.advance(EPOCH + 6500)
            with self.assertRaisesRegex(ValueError, "5 seconds"):
                e.command(
                    "exit",
                    replace(
                        CROSS, exit_confirmed=True, exit_price=D(".54"), exit_loss=D(1), exit_qty=D(10)
                    ),
                )

    def test_both_reserved_before_dispatch_and_failed_pair_rollback(self):
        e = Engine(CROSS, latency=Latency(reject_second=True))
        e.start()
        e.advance(EPOCH + 20000)
        self.assertEqual(len(e.pair), 2)
        self.assertEqual(sum(len(l.reserves) for l in e.ledgers.values()), 2)
        e.advance(EPOCH + 20500)
        self.assertEqual(e.residual, 50)
        self.assertEqual(e.control, "Paused")
        request = replace(
            CROSS, exit_confirmed=True, exit_price=D(".54"), exit_loss=D(2), exit_qty=D(50)
        )
        e.command("exit", request)
        e.advance(EPOCH + 20700)
        self.assertFalse(e.residual)
        self.assertEqual(e.control, "Paused")
        e = Engine(CROSS)
        buy = Quote("MEXC", "buy", D(".5501"), D(10), "ioc", "cross")
        sell = replace(buy, side="sell", venue="NonKYC", qty=D(0))
        self.assertFalse(e.broker.submit([buy, sell], CROSS.local(), e.ledgers, e.books, e.now))
        self.assertFalse(any(l.reserves for l in e.ledgers.values()))

    def test_manual_lock_survives_stop(self):
        e = Engine(PROTECTED)
        manual = Quote("MEXC", "buy", D(".54"), D(5), "maker", "manual")
        [o] = e.broker.submit([manual], PROTECTED, e.ledgers, e.books, e.now)
        e.start()
        e.command("stop")
        e.advance(EPOCH + 1000)
        self.assertEqual(e.status, "Stopped")
        self.assertFalse(o.cancel_at)
        self.assertIn(o.id, e.ledgers["MEXC"].reserves)

    def test_unpriced_and_quiet_tape(self):
        first = opening()
        events = (
            first
            + [replace(b, at=EPOCH + 1000, bids=b.bids[:1]) for b in first]
            + [replace(b, at=EPOCH + 5000) for b in first]
        )
        e = Engine(PROTECTED, events=events)
        e.start()
        e.advance(EPOCH + 1500)
        self.assertEqual(e.status, "Suspended")
        self.assertGreater(e.account.missing, 0)
        self.assertFalse(e.broker.active)
        e.advance(EPOCH + 3100)
        self.assertIn("MEXC", e.account.stale)
        e.command("pause")
        e.advance(EPOCH + 5000)
        self.assertEqual(e.control, "Paused")

    def test_user_pause_and_warmup(self):
        e = Engine(PROTECTED)
        e.start()
        e.interrupt("sleep")
        e.advance(EPOCH + 1000)
        self.assertFalse(e.broker.active)
        e.command("resume")
        self.assertEqual(e.status, "Suspended")
        e.advance(EPOCH + 5500)
        self.assertEqual(e.status, "Running")
        e.command("pause")
        e.advance(EPOCH + 65000)
        self.assertEqual(e.status, "Paused")

    def test_midnight_deposit_and_loss_latch(self):
        e = Engine(PROTECTED)
        a = e.account
        start = a.equity
        a.credit("MEXC", D(10), D(1), None, "manual", e.books, e.config, e.now)
        self.assertEqual(a.equity, a.peak)
        self.assertEqual(a.equity, a.benchmark)
        self.assertGreater(a.equity, start + 10)
        tomorrow = EPOCH + 86400000
        later = {"MEXC": move(e.books["MEXC"], tomorrow, "-.001")}
        previous_close = a.equity
        a.mark(later, e.config, tomorrow)
        self.assertEqual(a.opening, previous_close)
        self.assertGreater(a.daily, 0)
        self.assertGreater(a.drawdown, 0)
        crash = {"MEXC": move(later["MEXC"], tomorrow + 1000, "-.20")}
        a.mark(crash, e.config, tomorrow + 1000)
        self.assertGreater(a.drawdown, e.config.drawdown)
        self.assertTrue(a.latch)
        a.mark(later, e.config, tomorrow + 1500)
        self.assertTrue(a.latch)
        a.review()
        self.assertFalse(a.latch)


class RecoveryTests(unittest.TestCase):
    def test_replay_recovers_inflight_cancel_and_late_fill(self):
        path = self.path / "test.jsonl"
        record(path, islice(demo(), 25), permitted=True)
        s = Store(self.path)
        self.addCleanup(s.close)
        e = Engine(replace(PROTECTED, replay=str(path)), s)
        e.start()
        e.advance(EPOCH + 1900)
        e.command("stop")
        e.tape.close()
        e = Engine.recover(s, s.read())
        self.addCleanup(e.tape.close)
        self.assertEqual(e.status, "Stopping")
        e.advance(EPOCH + 2400)
        self.assertEqual(e.status, "Stopped")
        self.assertEqual(e.ledgers["MEXC"].firo, PROTECTED.inventory + 4)

    def test_replay_explicit_ceiling_and_empty_tail(self):
        path = self.path / "short.jsonl"
        record(path, opening(), permitted=True)
        with self.assertRaisesRegex(ValueError, "ends"):
            Engine(replace(PROTECTED, replay=str(path)))
        path = self.path / "different.jsonl"
        record(path, (move(b, b.at, "-.15") for b in islice(demo(), 6)), permitted=True)
        cfg = replace(PROTECTED, lower=D(".36"), upper=D(".44"), inventory=D(300), replay=str(path))
        with self.assertRaisesRegex(ValueError, "ceiling"):
            Engine(cfg)
        e = Engine(replace(cfg, max_qty=None, lower=None, upper=None))
        self.addCleanup(e.tape.close)
        self.assertEqual(e.config.max_qty, 375)
        self.assertEqual((e.config.lower, e.config.upper), (D(".36"), D(".44")))

    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory()))

    def test_writer_lock_backup_and_version_guard(self):
        s = Store(self.path)
        try:
            with self.assertRaisesRegex(RuntimeError, "busy"):
                Store(self.path)
            e = Engine(PROTECTED, s)
            e.start()
        finally:
            s.close()
        s = Store(self.path)
        Engine.recover(s, s.read())
        self.assertTrue((self.path / "backup-v2.sqlite").exists())
        s.db.execute("PRAGMA user_version=3")
        s.close()
        with self.assertRaisesRegex(RuntimeError, "newer"):
            Store(self.path)

    def test_bad_state_preserves_last_working_backup(self):
        with closing(Store(self.path)) as store:
            Engine(PROTECTED, store).start()
        backup = self.path / "backup-v2.sqlite"
        with closing(Store(self.path)) as store:
            Engine.recover(store, store.read())
            previous = backup.read_bytes()
            with store.db:
                store.db.execute("UPDATE checkpoint SET data='invalid'")
        with closing(Store(self.path)) as store, self.assertRaises(ValueError):
            store.read()
        self.assertEqual(backup.read_bytes(), previous)

    def test_lost_desk_data_never_starts_fresh_over_a_backup(self):
        with closing(Store(self.path)) as store:
            Engine(PROTECTED, store).start()
        with closing(Store(self.path)) as store:
            Engine.recover(store, store.read())
        desk, backup = self.path / "desk.sqlite", self.path / "backup-v2.sqlite"
        previous = backup.read_bytes()
        for lose in (lambda: desk.write_bytes(b""), desk.unlink, lambda: None):
            # Empty file, deleted file, then the blank schema those left behind.
            lose()
            with (
                closing(Store(self.path)) as store,
                self.assertRaisesRegex(RuntimeError, "backup-v2.sqlite remains"),
            ):
                store.read()
            self.assertEqual(backup.read_bytes(), previous)
        backup.rename(self.path / "kept.sqlite")
        with closing(Store(self.path)) as store:
            self.assertIsNone(store.read())

    def test_older_checkpoint_reconstructs_recent_taker_depth(self):
        with closing(Store(self.path)) as store:
            e = Engine(CROSS, store)
            e.start()
            e.advance(EPOCH + 20160)
            state = store.read()
            consumed = state.pop("consumed")
            self.assertTrue(consumed)
            store.commit(state, [])
            self.assertEqual(store.read()["consumed"], consumed)
            recovered = Engine.recover(store, store.read())
            self.assertEqual(recovered.status, "Paused")
            self.assertEqual(recovered.broker.consumed, consumed)

    def test_recording_failure_preserves_consumed_prefix(self):
        with closing(Store(self.path)) as store:
            e = Engine(PROTECTED, store)
            e.start()
            recording = e.tape.file = Mock()
            recording.write.side_effect = OSError("disk full")
            e.advance(EPOCH + 1000)
            recording.close.assert_called_once()
            self.assertIsNone(e.tape.file)
            recovered = Engine.recover(store, store.read())
            self.assertEqual(recovered.books, e.books)
            self.assertEqual(recovered.tape.count, 6)
            self.assertTrue(any("disk full" in s for _, _, s in recovered.activity))

    def test_partial_recording_write_leaves_only_complete_lines(self):
        for failure in ("exception", "short write", "flush"):
            path = self.path / f"{failure}.jsonl"
            engine = Engine(PROTECTED)
            engine.start()
            with self.subTest(failure=failure), path.open("xb", buffering=0) as output:
                for book in opening():
                    write_event(output, book)
                engine.tape.file = output

                def partial(line, write=output.write, fault=failure):
                    size = write(line[:15])
                    if fault == "exception":
                        raise OSError("disk full")
                    return size

                fault = (
                    patch.object(output, "flush", side_effect=OSError("disk full"))
                    if failure == "flush"
                    else patch.object(output, "write", side_effect=partial)
                )
                with fault:
                    engine.advance(EPOCH + 1000)
                self.assertIsNone(engine.tape.file)
                self.assertEqual(engine.tape.count, 6)
                self.assertTrue(any(k == "recording error" for _, k, _ in engine.activity))
            self.assertEqual(list(replay(path)), opening())

    def test_recovery_at_each_transition(self):
        for time in (0, 151, 2100, 4200, 8000):
            with self.subTest(time=time):
                path = self.path / str(time)
                s = Store(path)
                e = Engine(PROTECTED, s)
                e.start()
                e.advance(EPOCH + time)
                before = len(e.broker.executions)
                s.close()
                s = Store(path)
                e = Engine.recover(s, s.read())
                self.assertEqual(e.status, "Paused")
                e.advance(e.now + 6000)
                self.assertEqual(e.status, "Paused")
                self.assertFalse(e.broker.active)
                self.assertGreaterEqual(len(e.broker.executions), before)
                self.assertEqual(len(e.broker.orders), 2)
                s.close()

    def test_persisted_loss_and_crashed_cancel(self):
        s = Store(self.path)
        self.addCleanup(s.close)
        e = Engine(PROTECTED, s, latency=Latency(cancel=4000))
        e.start()
        e.advance(EPOCH + 250)
        e.books["MEXC"] = move(e.books["MEXC"], e.now, "-.2")
        e._evaluate(True)
        e.save()
        e = Engine.recover(s, s.read())
        self.assertEqual(e.status, "Hard stop")
        with self.assertRaises(ValueError):
            e.command("resume")
        e.command("emergency")
        e.advance(e.now + 2300)
        e = Engine.recover(s, s.read())
        self.assertEqual(e.status, "Stopping")
        e.advance(e.now + 3000)
        self.assertEqual(e.status, "Stopped")
        self.assertTrue(e.account.latch)
        e.command("review")
        self.assertFalse(e.account.latch)
        self.assertEqual(e.status, "Stopped")

    def test_atomic_rollback_and_bad_recording(self):
        s = Store(self.path)
        self.addCleanup(s.close)
        e = Engine(PROTECTED, s)
        e.start()
        before = s.read()
        n = s.db.execute("SELECT COUNT(*) FROM journal").fetchone()
        with self.assertRaises(TypeError):
            s.commit({"session": 1, "invalid": object()}, [(1, "failed", {})])
        self.assertEqual(s.read(), before)
        self.assertEqual(s.db.execute("SELECT COUNT(*) FROM journal").fetchone(), n)
        path = self.path / "test.jsonl"
        record(path, islice(demo(), 9), permitted=True)
        with path.open("a") as file:
            file.write("{}\n")
        e = Engine(replace(PROTECTED, replay=str(path)), s, session=2)
        e.start()
        e.advance(EPOCH + 3000)
        self.assertEqual(e.status, "Paused")
        self.assertFalse(e.broker.active)
        self.assertIn("Invalid", snapshot(e).message)
        e.command("stop")
        path.unlink()
        self.assertEqual(Engine.recover(s, s.read()).status, "Stopped")

    def test_replay_hash_pins_unconsumed_tail_through_recovery(self):
        path = self.path / "tail.jsonl"
        cfg = replace(PROTECTED, replay=str(path))
        record(path, islice(demo(), 25), permitted=True)
        store = Mock()
        engine = Engine(cfg, store)
        with closing(engine.tape):
            preview_digest = engine.tape.preview_digest
            engine.start()
            engine.advance(EPOCH + 1900)
            engine.command("stop")
            self.assertEqual(engine.status, "Stopping")
            state = loads(dumps(store.commit.call_args.args[0]))
        # Keep every consumed event. Removing the following +2 s print must
        # not convert an unresolved cancellation into a clean stopped state.
        path.unlink()
        record(path, islice(demo(), 6), permitted=True)
        with closing(Engine(cfg).tape) as changed:
            self.assertNotEqual(preview_digest, changed.preview_digest)
        with self.assertRaisesRegex(ValueError, "Recording changed"):
            Engine.recover(store, state)
        state.pop("recording_hash")
        with self.assertRaisesRegex(ValueError, "pending orders"):
            Engine.recover(store, state)

    def test_legacy_replay_migrates_only_with_monotone_time(self):
        path = self.path / "legacy.jsonl"
        cfg = replace(preset("Observe"), replay=str(path))
        sample = list(islice(demo(), 9))
        record(path, sample, permitted=True)
        store = Mock()
        engine = Engine(cfg, store)
        with closing(engine.tape):
            engine.start()
            engine.advance(EPOCH + 180)
            engine.command("pause")
            state = loads(dumps(store.commit.call_args.args[0]))
        state.pop("recording_hash")
        resumed = Engine.recover(store, state)
        with closing(resumed.tape):
            self.assertEqual(resumed.status, "Paused")
            self.assertTrue(store.commit.call_args.args[0]["recording_hash"])
        path.unlink()
        sample.insert(3, Trade("MEXC", "sell", D(".54"), D(4), EPOCH + 100))
        record(path, sample, permitted=True)
        with self.assertRaisesRegex(ValueError, "rewind"):
            Engine.recover(store, state)

    def test_replay_skips_disconnect_and_freezes_after_last_cancel(self):
        path = self.path / "gap.jsonl"
        events = list(islice(demo(), 9))
        events[2] = replace(events[2], healthy=False, reason="disconnect")
        record(path, events, permitted=True)
        engine = Engine(replace(PROTECTED, replay=str(path), venue="NonKYC"))
        with closing(engine.tape):
            self.assertEqual(engine.now, EPOCH + 1000)
            engine.start()
            engine.advance(EPOCH + 2000)
            self.assertEqual(engine.status, "Paused")
            self.assertTrue(engine.broker.active)
            engine.advance(EPOCH + 60000)
            self.assertEqual(engine.now, EPOCH + 2350)
            self.assertFalse(engine.broker.active)
            self.assertFalse(engine.account.stale)
