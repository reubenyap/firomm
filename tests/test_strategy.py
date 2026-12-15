"""Range controls, execution economics and rolling interlocks."""

from dataclasses import asdict, replace
from decimal import Decimal as D
from unittest import TestCase

from firomm.model import VENUES, Book, Config, Quote, preset
from firomm.risk import Fee, Ledger
from firomm.strategy import (
    Shock,
    common_step,
    economics,
    external,
    prices,
    range_plan,
    reference,
    scan,
    skew,
)
from firomm.venues import RULES, use_live_rules


def book(mid=".55", venue="MEXC", size=500, at=0):
    return Book(venue, ((D(mid) - D(".0001"), D(size)),), ((D(mid) + D(".0001"), D(size)),), at)


def books():
    return {v: book(venue=v) for v in VENUES}


def wallet(config):
    ledger = Ledger(config.budget - config.inventory * D(".55"))
    ledger.deposit("start", config.inventory, config.basis, 0)
    return ledger


class RangeTests(TestCase):
    def test_skew_examples_and_hard_limits(self):
        config = Config()
        for weight, expected in [
            (".10", "0"),
            (".08", "0"),
            (".12", "0"),
            ("0", "-1"),
            (".135", ".5"),
            (".065", "-.5"),
            (".15", "1"),
            ("1", "1"),
        ]:
            self.assertEqual(skew(config, D(weight)), D(expected))
        self.assertEqual(
            prices(D(".55"), D(".5"), D(20), D(75), D(".0001")), (D(".5453"), D(".5536"), D(".5"), D(1))
        )
        self.assertEqual(
            prices(D(".55"), D("-.5"), D(20), D(75), D(".0001")),
            (D(".5464"), D(".5547"), D(1), D(".5")),
        )
        with self.assertRaises(ValueError):
            skew(replace(config, high=D(".12")), D(".1"))

    def test_reference_modes_and_own_size(self):
        order = Quote("MEXC", "buy", D(".55"), D(3))
        raw = replace(book(), bids=((D(".55"), D(3)), *book().bids))
        self.assertEqual(external(raw, [order]), book())
        local = {"MEXC": book()}
        with self.assertRaisesRegex(ValueError, "opt-in"):
            reference(Config(), local, 0)
        cfg = replace(Config(), single=True)
        self.assertEqual(reference(cfg, local, 0), (D(".55"), True))
        full = range_plan(cfg, wallet(cfg), books(), 0)[0]
        half = range_plan(cfg, wallet(cfg), local, 0)[0]
        self.assertEqual([q.qty for q in half], [q.qty / 2 for q in full])
        local["Biconomy"] = book(".56", "Biconomy")
        with self.assertRaisesRegex(ValueError, "150 bp"):
            reference(cfg, local, 0)
        local["NonKYC"] = book(".551", "NonKYC")
        self.assertEqual(reference(cfg, local, 0)[0], D(".551"))
        with self.assertRaisesRegex(ValueError, "disagreement"):
            reference(replace(cfg, venue="Biconomy"), local, 0)
        with self.assertRaisesRegex(ValueError, "stale"):
            reference(cfg, local, 2001)
        with self.assertRaisesRegex(ValueError, "outside"):
            reference(replace(cfg, upper=D(".5509")), local, 0)

    def test_range_is_pure_and_strict(self):
        cfg = preset("Two-sided range")
        ledger = wallet(cfg)
        before = asdict(ledger)
        plan, reasons = range_plan(cfg, ledger, books(), 0)
        self.assertEqual(len(plan), 4)
        self.assertFalse(reasons)
        self.assertEqual(asdict(ledger), before)
        self.assertLessEqual(sum(q.price * q.qty for q in plan), D(20))
        for q in plan:
            self.assertLessEqual(q.qty * q.price, D(5))
        cfg = replace(Config(), basis=D(".5511"), upper=D(".554"))
        plan, reasons = range_plan(cfg, wallet(cfg), books(), 0)
        self.assertEqual([q.side for q in plan], ["buy"])
        self.assertIn("0.555", reasons[0])
        unknown = replace(cfg, basis=None)
        plan, reasons = range_plan(unknown, wallet(unknown), books(), 0)
        self.assertEqual([q.side for q in plan], ["buy"])
        self.assertIn("known-basis", reasons[0])

    def test_cheap_lots_sell_at_the_planned_price(self):
        def ask(*extra):
            ledger = wallet(cfg)
            for qty in extra:
                ledger.deposit("cheap", D(qty), D(".5456"), 0)
            return next(q for q in range_plan(cfg, ledger, books(), 0)[0] if q.side == "sell")

        # The starting lot's 0.5599 floor is above the planned 0.5555 ask.
        cfg = replace(preset("Protected range"), basis=D(".556"))
        pinned = ask()
        self.assertEqual(pinned.price, D(".5599"))
        self.assertEqual((ask("4").price, ask("4").qty), (D(".5555"), D(4)))
        # 1.5 FIRO is under the 1 USDT minimum, so it still joins the dearer lot.
        self.assertEqual(ask("1.5"), pinned)

    def test_zero_minimums_still_quote_the_first_lot_at_its_floor(self):
        self.addCleanup(use_live_rules, {})
        use_live_rules({"NonKYC": replace(RULES["NonKYC"], min_qty=D(0), min_value=D(0))})
        cfg = replace(preset("Protected range"), venue="NonKYC", single=True, basis=D(".556"))
        plan, reasons = range_plan(cfg, wallet(cfg), {"NonKYC": book(venue="NonKYC")}, 0)
        ask = next(q for q in plan if q.side == "sell")
        self.assertEqual((ask.price, ask.qty, reasons), (D(".55990"), D("4.4650"), ()))

    def test_halve_widen_cap_and_explicit_ordinary_mode(self):
        cfg = Config(ordinary=True)
        plan, _ = range_plan(cfg, wallet(cfg), books(), 0, caution=True)
        self.assertEqual([q.price for q in plan], [D(".5417"), D(".5583")])
        self.assertTrue(all(q.kind == "limit" and q.price * q.qty <= D("2.5") for q in plan))
        plan, _ = range_plan(cfg, wallet(cfg), books(), 0, typical=(D(30), D(40)))
        self.assertEqual([q.qty for q in plan], [D(3), D(4)])
        high_fee = replace(cfg, fee=D(".016"))
        plan, _ = range_plan(high_fee, wallet(cfg), books(), 0)
        self.assertEqual(len(plan), 2)
        self.assertGreaterEqual((plan[1].price - plan[0].price) / D(".55"), D(".036"))
        self.assertGreaterEqual(plan[1].price * D(".984"), plan[0].price * D("1.016") * D("1.004"))


class CrossTests(TestCase):
    def setUp(self):
        self.cfg = preset("Cross-venue lab").local()
        self.ledgers = {v: wallet(self.cfg) for v in VENUES}
        self.books = books()
        self.books["MEXC"] = book(".546")
        self.books["Biconomy"] = book(".554", "Biconomy")

    def routes(self, **kwargs):
        return scan(self.cfg, self.ledgers, self.books, 0, **kwargs)

    def test_six_directions_exact_probes_and_losing_example(self):
        routes = self.routes()
        self.assertEqual(len(routes), 18)
        self.assertEqual(len({(r.buy.venue, r.sell.venue) for r in routes}), 6)
        self.assertEqual([r.buy.qty for r in routes[:3]], [D(2), D(10), D(50)])
        self.assertTrue(routes[0].reason)
        self.assertFalse(routes[2].reason)
        self.assertEqual(
            routes[2].surplus, D(50) * (D(".5539") * D(".998") - D(".5461") * D("1.002")) - D(".07")
        )
        self.assertTrue(all(not l.reserves for l in self.ledgers.values()))
        cost = Fee(D(".0005")).flows(True, D(100), D(".55"))[1]
        net = Fee(D(".002")).flows(False, D(100), D(".56"))[1]
        self.assertEqual(economics(cost, net, D(".99"), D(0))[0], D("-.1295"))

    def test_walk_vwap_caps_and_short_depth(self):
        self.books["MEXC"] = replace(
            self.books["MEXC"], asks=((D(".5461"), D(10)), (D(".5466"), D(40)))
        )
        route = self.routes()[2]
        self.assertEqual(route.buy_vwap, D(".5465"))
        self.assertEqual(route.buy.price, D(".5466"))
        self.assertEqual(route.buy_fee, D(".05465"))
        self.books["MEXC"] = book(".546", size=49)
        self.assertIn("short", self.routes()[2].reason)

    def test_funding_skew_rate_and_balance_rejections(self):
        self.assertIn("restoration", self.routes(funding={})[2].reason)
        self.assertIn("fee", self.routes(fees={})[2].reason)
        self.books["MEXC"] = replace(self.books["MEXC"], at=-501)
        self.assertIn("500 ms", self.routes()[2].reason)
        self.books["MEXC"] = replace(self.books["MEXC"], at=-500)
        self.assertFalse(self.routes()[2].reason)
        self.books["MEXC"] = replace(self.books["MEXC"], at=-2001)
        self.assertIn("stale", self.routes()[2].reason)
        self.books["MEXC"] = book(".546")
        self.ledgers["MEXC"].cash = D(25)
        self.assertIn("only", self.routes()[2].reason)
        self.cfg = replace(self.cfg, route_budget=D(25))
        self.assertIn("Route", self.routes()[2].reason)

    def test_reject_chunk_dependent_base_fees_on_either_leg(self):
        for venue in ("MEXC", "Biconomy"):
            fees = {v: Fee(D(".002")) for v in VENUES}
            fees[venue] = Fee(D(".002"), "FIRO", D(".0001"))
            self.assertIn("rounding", self.routes(fees=fees)[2].reason)

    def test_match_net_steps_after_base_fees(self):
        self.assertEqual(common_step(D(".003"), D(".0007")), D(".021"))
        fees = {v: Fee(D(".002")) for v in VENUES}
        fees["MEXC"] = Fee(D(".002"), "FIRO")
        self.assertIn("net tradable", self.routes(fees=fees)[2].reason)
        fees["MEXC"] = Fee(D(".2"), "FIRO", D(".0001"))
        route = self.routes(fees=fees)[2]
        self.assertEqual(route.buy.qty, D("62.5"))
        self.assertEqual(route.sell.qty, D(50))
        self.assertLess(route.surplus, 0)


class ShockTests(TestCase):
    def test_flat_history_ignores_one_tick_but_keeps_the_move_interlocks(self):
        for venue, tick in (("MEXC", D(".0001")), ("NonKYC", D(".00001"))):
            alarm = Shock()
            for second in range(301):
                at = second * 1000
                alarm.update(book(venue=venue, at=at), at)
            self.assertEqual(alarm.vols, [[300000, 0]])
            for direction in (-1, 1):
                probe = Shock.from_dict(asdict(alarm))
                mid = D(".55") + direction * tick
                self.assertEqual(probe.update(book(mid, venue, at=301000), 301000), (False, ""))
                self.assertEqual(probe.update(book(venue=venue, at=302000), 302000), (True, ""))
            self.assertIn("60 s", alarm.update(book(".56", venue, at=301000), 301000)[1])

    def test_intrasecond_reversal_counts_only_the_close(self):
        alarm = Shock()
        alarm.update(book("1"), 0)
        alarm.vols = [[0, D(".001")]]
        alarm.update(book("1.0015", at=1100), 1100)
        self.assertEqual(alarm.update(book("1", at=1500), 1500), (False, ""))
        self.assertEqual(len(alarm.closes), 2)

    def test_move_between_depth_samples(self):
        alarm = Shock()
        for sec in range(61):
            alarm.update(book(".995" if sec == 1 else "1", at=sec * 1000), sec * 1000)
        self.assertIn("60 s", alarm.update(book("1.005", at=61000), 61000)[1])

    def test_fast_and_depth_equalities_and_overlapping_stops(self):
        alarm = Shock()
        alarm.update(book("1"), 0)
        self.assertIn("60 s", alarm.update(book("1.01", at=60_000), 60_000)[1])
        self.assertEqual(alarm.until, 1_860_000)
        for at in range(61_000, 125_000, 1000):
            alarm.update(book("1.01", at=at), at)
        self.assertIn("depth", alarm.update(book("1.01", size=200, at=125_000), 125_000)[1])
        self.assertEqual(alarm.until, 1_925_000)
        alarm = Shock.from_dict(asdict(alarm))
        self.assertIn("Cooldown", alarm.update(book("1.01", at=1_925_000), 1_925_000)[1])
        for at in range(1_926_000, 2_225_000, 1000):
            self.assertTrue(alarm.update(book("1.01", at=at), at)[1])
        self.assertEqual(alarm.update(book("1.01", at=2_225_000), 2_225_000), (False, ""))

    def test_slow_move_and_volatility_equality(self):
        alarm = Shock()
        alarm.update(book("1"), 0)
        alarm.update(book("1.006", at=240_000), 240_000)
        self.assertEqual(alarm.update(book("1.01", at=300_000), 300_000), (True, ""))
        alarm = Shock()
        alarm.update(book("1"), 0)
        alarm.vols = [[0, D(".002")]]
        self.assertEqual(alarm.update(book("1.004", at=1000), 1000), (False, ""))
        self.assertEqual(alarm.update(book("1.00401", at=2000), 2000), (True, ""))
        alarm = Shock()
        for i in range(5):
            at = i * 60_000
            self.assertFalse(alarm.update(book(D(1) + i * D(".004"), at=at), at)[1])
        self.assertIn("5 min", alarm.update(book("1.02", at=300_000), 300_000)[1])

    def test_reconnect_breaks_healthy_window(self):
        alarm = Shock()
        self.assertTrue(alarm.update(book(), 0, "Reference disagreement")[1])
        self.assertTrue(alarm.update(book(at=1_800_000), 1_800_000)[1])
        self.assertTrue(alarm.update(replace(book(at=1_801_000), healthy=False), 1_801_000)[1])
        self.assertIsNone(alarm.healthy_since)
        self.assertTrue(alarm.update(book(at=1_802_000), 1_802_000)[1])
        self.assertEqual(alarm.healthy_since, 1_802_000)
