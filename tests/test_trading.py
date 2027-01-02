"""Real-session control flow with a fake clock and exchanges, and a real temporary journal."""

import json
import random
import unittest
from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_UP
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, call, patch

from firomm import biconomy_trade, mexc_feed, nonkyc_feed, trading
from firomm.execution import Fill, Market, Report, TradingError, history, outstanding, reserve
from firomm.live_limits import Limits
from firomm.model import EPOCH, Book, Rules
from firomm.risk import down, up
from firomm.trading import Plan, Session, resolve
from firomm.vault import Entry

BOOK = Market(
    Rules(D("0.0001"), D("0.01"), D("0.1"), D(1)),
    D("0.5499"),
    D("0.5501"),
    D(100),
    D(100),
    D(100),
    D(100),
    D("0.002"),
    total_firo=D(100),
    total_usdt=D(100),
    server_ms=EPOCH,
)
LIMITS = Limits(D(0), D(120), D(20), D(10))
MANUAL = Plan("MEXC", "Limit buy", D(5), 1, D("0.2"), limit=D("0.56"), limits=LIMITS)
RANGE = Plan(
    "NonKYC",
    "Two-sided range",
    D(6),
    2,
    D("0.2"),
    clip=D(4),
    participation=D(10),
    lower=D("0.50"),
    upper=D("0.60"),
    width=D(100),
    limits=LIMITS,
)
# The three risk levels as the product set them: distance from the market price in bp, round
# trips of daily order value beside the resting pair, fall of the FIRO price at the day's loss
# stop in %, share of the smaller free balance in %, minutes.
LEVELS = {
    "Cautious": (150, 2, 4, 5, 60),
    "Balanced": (100, 4, 6, 10, 240),
    "Active": (60, 8, 8, 20, 720),
}
CEILINGS = {"NonKYC": D(50), "MEXC": D(300)}


def price_book(bid=BOOK.bid, ask=BOOK.ask, *, venue="MEXC", at=10000):
    return Book(venue, ((D(bid), BOOK.bid_qty),), ((D(ask), BOOK.ask_qty),), at)


def report(ticket, filled=0, *, terminal=False):
    status = "Open"
    if terminal:
        status = "Filled" if filled == ticket.qty else "Cancelled"
    return Report("id-" + ticket.client_id, D(filled), terminal, status)


def fills(ticket, response):
    return (
        Fill(
            "trade-" + ticket.client_id,
            EPOCH,
            ticket.price,
            response.filled,
            ticket.price * response.filled,
            D(0),
            "USDT",
            ticket.maker,
        ),
    )


class SuggestionTests(unittest.TestCase):
    def snapshot_markets(self):
        samples = json.loads(Path(__file__).with_name("market_snapshots.json").read_text())
        n, m, b = (samples[k] for k in ("nonkyc", "mexc", "biconomy"))
        books = [
            ("NonKYC", n["book"], nonkyc_feed._rules(n["market"], n["book"]["timestamp"])),
            ("NonKYC", n["later_book"], nonkyc_feed._rules(n["market"], n["later_book"]["timestamp"])),
            ("MEXC", m["depth"], mexc_feed._rules(m["defaultSymbols"], m["exchangeInfo"])),
            ("Biconomy", b["depth"]["data"], biconomy_trade._rules(b["symbols"]["data"])[0]),
        ]

        def best(row):
            if isinstance(row, dict):
                return D(row["price"]), D(row["quantity"])
            return D(row[0]), D(row[1])

        for venue, book, rules in books:
            bid, bid_qty = best(book["bids"][0])
            ask, ask_qty = best(book["asks"][0])
            market = Market(
                rules,
                bid,
                ask,
                bid_qty,
                ask_qty,
                D(1000),
                D(1000),
                D(".002"),
                total_firo=D(1000),
                total_usdt=D(1000),
                server_ms=EPOCH,
            )
            yield venue, market

    def test_thin_market_snapshots_require_explicit_fixed_size(self):
        for venue, market in self.snapshot_markets():
            bid, ask, rules = market.bid, market.ask, market.rules
            with self.subTest(venue=venue, bid=bid):
                with self.assertRaisesRegex(trading.IncompleteSuggestion, "Fixed size"):
                    trading.suggest(venue, RANGE.mode, market, entered={"participation": D(10)})
                plan = trading.suggest(venue, RANGE.mode, market, entered={"fixed_size": True})
                self.assertIsNone(plan.target_firo)
                self.assertFalse(plan.skew_bp)
                for total in (plan.total, D(0)):
                    current = replace(plan, total=total)
                    with TemporaryDirectory() as folder:
                        text, orders, _ = trading.preview_details(current, market, Path(folder))
                    self.assertIn("Fixed size", text)
                    self.assertEqual([t.qty for t in orders], [plan.clip, plan.clip])
                    self.assertLessEqual(orders[0].price, bid)
                    self.assertGreaterEqual(orders[1].price, ask)
                    self.assertTrue(current.retain(market, {"buy": D(0), "sell": D(0)}, orders))
                    self.assertTrue(all(t.price * t.qty >= rules.min_value for t in orders))
                    with self.assertRaisesRegex(TradingError, "depth"):
                        trading.preview(replace(current, fixed_size=False), market)

    def test_uncapped_inventory_quotes_fund_only_active_sizes_on_captured_books(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        for venue, snapshot in self.snapshot_markets():
            plan = replace(
                RANGE,
                venue=venue,
                total=D(0),
                clip=D(20),
                fixed_size=True,
                upper=D(".65"),
                limits=Limits(D(0), D(200), D(100), D(10)),
                target_firo=D(30),
            )
            for held, cash, expected in (
                (0, 30, [("buy", 20)]),
                (200, 0, [("sell", 20)]),
                (15, 30, [("buy", 20), ("sell", 10)]),
                (115, 7, [("buy", 10), ("sell", 20)]),
            ):
                with self.subTest(venue=venue, bid=snapshot.bid, held=held):
                    book = replace(
                        snapshot, firo=D(held), total_firo=D(held), usdt=D(cash), total_usdt=D(cash)
                    )
                    current = replace(plan, one_sided=len(expected) == 1)
                    _, orders, _ = trading.preview_details(current, book, profile)
                    self.assertEqual([(t.side, t.qty) for t in orders], expected)
                    # The same balances cannot cover a finite cap on both sides.
                    with self.assertRaisesRegex(TradingError, "Insufficient"):
                        trading.preview(replace(current, total=plan.clip), book, profile)
        self.assertFalse(list(profile.iterdir()))

    def test_uncapped_depth_and_fee_checks_use_the_ticket_never_opposite_proceeds(self):
        plan = replace(RANGE, total=D(0))
        book = replace(
            BOOK, bid_qty=D(20), ask_qty=D(30), firo=D("3.006"), usdt=D("1.091178"), fee=D(".001")
        )
        orders = plan.quotes(book, {}, 0)
        self.assertEqual([t.qty for t in orders], [2, 3])
        for short in (replace(book, firo=D("3.005")), replace(book, usdt=D("1.091177"))):
            with self.assertRaisesRegex(TradingError, "fee ceiling"):
                plan.quotes(short, {}, 0)

    def test_unlimited_preview_warns_before_suggested_limits_commit(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        venue, snapshot = next(self.snapshot_markets())
        market = replace(snapshot, firo=D(100), total_firo=D(100), usdt=D(100), total_usdt=D(100))
        plan = trading.suggest(
            venue, RANGE.mode, market, entered={"fixed_size": True, "clip": D(10), "total": D(0)}
        )
        with patch.object(trading, "new_id", wraps=trading.new_id) as ids:
            text, orders, risk = trading.preview_details(plan, market, profile)
            self.assertEqual(ids.call_count, 2)
        self.assertEqual(risk.orders, orders)
        self.assertEqual(plan.limits.daily_usdt, D("12.009"))
        for side in ("buy", "sell"):
            self.assertIn(f"After a full {side} → next pair exceeds inventory and daily", text)
        self.assertIn("midnight UTC", text)
        self.assertFalse(list(profile.iterdir()))
        self.assertNotIn("After a full", trading.preview(replace(plan, total=D(10)), market, profile))

    def test_unlimited_preview_recalculates_inventory_sizing_after_each_fill(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        plan = replace(
            RANGE,
            total=D(0),
            target_firo=D(100),
            one_sided=True,
            limits=replace(LIMITS, max_firo=D(104), daily_usdt=D("4.4")),
        )
        text = trading.preview(plan, BOOK, profile)
        self.assertIn("After a full buy → next sell fits inventory and daily turnover", text)
        self.assertIn("After a full sell → next pair exceeds daily turnover", text)
        text = trading.preview(replace(plan, one_sided=False), BOOK, profile)
        self.assertIn("After a full buy → no pair", text)

    def test_next_cycle_accounts_for_a_fee_that_changes_the_active_sides(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        plan = replace(
            RANGE,
            venue="MEXC",
            total=D(0),
            target_firo=D(10),
            fixed_size=True,
            one_sided=True,
            limits=replace(LIMITS, daily_usdt=D(4)),
        )
        market = replace(BOOK, firo=D("7.54"), total_firo=D("7.54"))
        text = trading.preview(plan, market, profile)
        self.assertIn("With a USDT fee, next pair exceeds daily turnover", text)
        self.assertIn("With a FIRO fee at the ceiling, next buy fits", text)

    def test_zero_session_cap_funds_each_order_and_keeps_all_other_limits(self):
        plan = replace(RANGE, total=D(0), fixed_size=True)
        filled = {"buy": D(30), "sell": D(18)}
        self.assertEqual([t.qty for t in plan.quotes(BOOK, filled, 0)], [4, 4])
        self.assertFalse(plan.exhausted(filled, BOOK.rules))
        for changes in ({"usdt": D(2)}, {"firo": D(4)}, {"fee": D(".004")}, {"bid": D(".3")}):
            with self.subTest(changes=changes), self.assertRaises(TradingError):
                plan.quotes(replace(BOOK, **changes), filled, 0)
        for policy in ({"daily_usdt": D(4)}, {"max_firo": D(103)}, {"loss_usdt": D(".00001")}):
            with (
                self.subTest(policy=policy),
                TemporaryDirectory() as folder,
                self.assertRaises(TradingError),
            ):
                # A quote near the touch still has to reserve enough for fees.
                trading.preview(
                    replace(plan, limits=replace(LIMITS, **policy), width=D(21)),
                    replace(BOOK, ask=D(".56")),
                    Path(folder),
                )
        for mode in ("Buyback", "Liquidation"):
            s = replace(MANUAL, mode=mode, total=D(0), clip=D(3), participation=D(5))
            self.assertEqual(s.quotes(BOOK, filled, 0)[0].qty, 3)
            self.assertFalse(s.quotes(replace(BOOK, bid_qty=D(1), ask_qty=D(1)), filled, 0))
            with self.assertRaises(TradingError):
                replace(s, fixed_size=True)

    range_book = replace(
        BOOK,
        rules=Rules(D(".01"), D(".1"), D(1), D(1)),
        bid=D(1),
        ask=D("1.02"),
        fee=D(".001"),
        firo=D(50),
        total_firo=D(50),
    )

    def test_suggest_can_fund_the_current_uncapped_bid_below_the_range_ceiling(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        market = replace(self.range_book, usdt=D("10.1"), total_usdt=D("10.1"))
        inputs = {"total": D(0), "clip": D(10), "fixed_size": True}
        plan = trading.suggest("MEXC", RANGE.mode, market, entered=inputs)
        self.assertGreater(plan.buy_cost(plan.clip), market.usdt)
        _, pair, _ = trading.preview_details(plan, market, profile)
        self.assertEqual([t.price for t in pair], [D(".99"), D("1.03")])
        with self.assertRaisesRegex(TradingError, "Free funds"):
            trading.suggest("MEXC", RANGE.mode, replace(market, usdt=D(9)), entered=inputs)

    def test_typed_sell_needs_free_principal_and_total_inventory_for_fees(self):
        market = replace(self.range_book, total_firo=D(100))
        inputs = {"total": D(50), "limit": D("1.02")}
        plan = trading.suggest("MEXC", "Limit sell", market, entered=inputs)
        self.assertEqual(plan.limits.min_firo, D("49.95"))
        trading.preview(plan, market, Path(self.enterContext(TemporaryDirectory())))
        for changed in (replace(market, total_firo=D(50)), replace(market, firo=D(49))):
            with self.assertRaisesRegex(TradingError, "Free funds"):
                trading.suggest("MEXC", "Limit sell", changed, entered=inputs)

    def test_every_mode_previews_and_eventually_quotes_within_free_funds_and_depth(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        market = replace(BOOK, total_firo=D(237), total_usdt=D(500), ask_qty=D("43.21"))
        for venue in trading.TRADING_VENUES:
            for mode in trading.MODES:
                with self.subTest(venue=venue, mode=mode):
                    with patch.object(trading, "new_id", side_effect=AssertionError):
                        plan = trading.suggest(venue, mode, market)
                    self.assertFalse(plan.private_updates)
                    self.assertIn(mode, trading.preview(plan, market, profile))
                    orders = plan.quotes(market, {"buy": D(0), "sell": D(0)}, plan.minutes * 60)
                    self.assertEqual(tuple(t.side for t in orders), plan.sides)
                    for ticket in orders:
                        buy = ticket.side == "buy"
                        depth = market.bid_qty if buy else market.ask_qty
                        self.assertLessEqual(ticket.qty, depth * D(".05"))
                        if not plan.paired:
                            self.assertEqual(plan.limit, market.bid if buy else market.ask)
                        if buy:
                            self.assertLessEqual(plan.buy_cost(plan.total), market.usdt * D(".05"))
                            self.assertEqual(plan.limits.max_firo, market.total_firo + plan.total)
                        else:
                            sold = plan.total * (1 + plan.fee_pct / 100)
                            self.assertLessEqual(sold, market.firo * D(".05"))
                            self.assertEqual(plan.limits.min_firo, market.total_firo - sold)
                    if plan.paired:
                        self.assertEqual(plan.target_firo, market.total_firo)
                        self.assertEqual(plan.clip, D("2.16"))
                        self.assertGreaterEqual(plan.limits.daily_usdt, 2 * plan.total * plan.upper)
        self.assertFalse(list(profile.iterdir()))

    def test_saved_limits_cap_total_without_changing_policy(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        for mode, limits, total in (
            ("Limit buy", replace(LIMITS, max_firo=D("102.54")), D("2.54")),
            ("Liquidation", replace(LIMITS, min_firo=D(97)), D("2.99")),
            ("Two-sided range", replace(LIMITS, daily_usdt=D(3)), D("2.59")),
            ("Limit buy", replace(LIMITS, loss_usdt=BOOK.bid * BOOK.fee * 3), D("2.99")),
        ):
            with self.subTest(mode=mode, limits=limits):
                plan = trading.suggest("MEXC", mode, BOOK, limits)
                self.assertIs(plan.limits, limits)
                self.assertEqual(plan.total, total)
                trading.preview(plan, BOOK, profile)

    def test_range_respects_non_decimal_steps_ticks_and_fee_ceiling(self):
        market = replace(
            BOOK,
            rules=Rules(D(".025"), D(".25"), D(0), D(1)),
            bid=D(".525"),
            ask=D(".55"),
            fee=D(".00999"),
        )
        plan = trading.suggest("NonKYC", "Two-sided range", market)
        self.assertEqual((plan.fee_pct, plan.width), (D(1), D(105)))
        self.assertEqual((plan.lower, plan.upper), (D(".50"), D(".575")))
        self.assertEqual((plan.total, plan.clip), (D("4.75"), D("4.75")))
        bid, ask = plan.quotes(market, {"buy": D(0), "sell": D(0)}, 0)
        self.assertEqual((bid.price, ask.price), (market.bid, market.ask))

    def test_range_uses_the_entered_fee_exactly_and_rejects_a_lower_than_reported_fee(self):
        market = replace(self.range_book, fee=D(".00101"), firo=D("1.501575"), total_firo=D("1.501575"))
        entered = {"fee_pct": D(".105"), "total": D("1.5")}
        plan = trading.suggest("NonKYC", "Two-sided range", market, entered=entered)
        self.assertEqual(plan.fee_pct, entered["fee_pct"])
        self.assertEqual(plan.limits.min_firo, 0)
        self.assertIn("sell 1.5", trading.preview(plan, market))
        entered["fee_pct"] = D(".1")
        with self.assertRaisesRegex(TradingError, r"exchange fee of 0\.101%.*0\.1%"):
            trading.suggest("NonKYC", "Two-sided range", market, entered=entered)
        with self.assertRaisesRegex(TradingError, "fee ceiling"):
            trading.suggest(
                "NonKYC",
                "Two-sided range",
                replace(market, fee=D(0)),
                LIMITS,
                entered={"fee_pct": D(0)},
            )

    def test_depth_minimum_is_computed_at_each_side_price(self):
        market = replace(self.range_book, ask_qty=D(20))
        plan = trading.suggest("NonKYC", "Two-sided range", market)
        bid, ask = plan.quotes(market, {"buy": D(0), "sell": D(0)}, 0)
        self.assertEqual((bid.price, bid.qty), (D(".99"), D("1.1")))
        self.assertEqual((ask.price, ask.qty), (D("1.03"), D(1)))
        for thin, warning in (
            (replace(market, ask_qty=D(19)), r"Your sell .*minimum 1 FIRO\n.*ask depth"),
            (replace(market, bid_qty=D(20)), r"Your buy .*minimum 1\.1 FIRO\n.*bid depth"),
        ):
            with (
                self.subTest(warning=warning),
                self.assertRaisesRegex(trading.IncompleteSuggestion, warning) as caught,
            ):
                trading.suggest("NonKYC", "Two-sided range", thin)
            partial = caught.exception.fields
            self.assertEqual(partial["minutes"], plan.minutes)
            self.assertEqual(partial["participation"], plan.participation)
            self.assertEqual(partial["total"], plan.total)
            self.assertEqual(partial["daily_usdt"], plan.limits.daily_usdt)

    def test_precise_width_produces_valid_optional_skew_and_simple_skips_it(self):
        entered = {"width": D("35.123456789123")}
        plan = trading.suggest("NonKYC", "Two-sided range", self.range_book, entered=entered)
        self.assertEqual(plan.skew_bp, D("12.561728394561"))
        self.assertEqual(plan.width, entered["width"])
        trading.preview(plan, self.range_book)
        market = replace(self.range_book, total_firo=D("50.0000000000001"))
        simple = trading.suggest(
            "NonKYC", "Two-sided range", market, entered=entered, include_target=False
        )
        self.assertIsNone(simple.target_firo)
        self.assertEqual(simple.skew_bp, 0)
        trading.preview(simple, market)

    def test_a_suggested_target_keeps_one_side_quoting_after_fills_the_other_way(self):
        funds = {"firo": D(1000), "total_firo": D(1000), "usdt": D(500), "total_usdt": D(500)}
        market = replace(BOOK, bid_qty=D(40), ask_qty=D(40), **funds)
        plan = trading.suggest("NonKYC", RANGE.mode, market)
        self.assertEqual((plan.clip, plan.target_firo, plan.one_sided), (2, 1000, True))
        held, filled = market.total_firo, {"buy": D(0), "sell": D(0)}
        for _ in range(2):
            bid, _ = plan.quotes(replace(market, firo=held, total_firo=held), filled, 0)
            # Only the bid fills, so holdings climb away from the target.
            held, filled["buy"] = held + bid.qty, filled["buy"] + bid.qty
        after = replace(market, firo=held, total_firo=held)
        self.assertEqual([t.side for t in plan.quotes(after, filled, 0)], ["sell"])
        # Without the switch neither order is placed, and nothing ends the wait.
        self.assertEqual(replace(plan, one_sided=False).quotes(after, filled, 0), ())

    def level_range(self, market, name, fee_pct):
        """Distance, the move of the midpoint that ends a session, and the range, from the table."""
        width = max(D(LEVELS[name][0]), 2 * fee_pct * 100 + 10)
        move = width / 10000 + max(D("0.2"), fee_pct) / 100
        mid, tick = (market.bid + market.ask) / 2, market.rules.tick
        lower = down(mid * (1 - move) * (1 - width / 10000), tick)
        upper = up(mid * (1 + move) * (1 + width / 10000), tick)
        return width, move, lower, upper

    def test_each_level_yields_its_width_range_limits_and_switches(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        unit = D("1e-12")
        books = [
            # On MEXC 250 FIRO more are held but not free. The day's limits count all of it.
            (venue, replace(book, total_firo=D(1250)) if venue == "MEXC" else book)
            for venue, book in self.snapshot_markets()
            if venue != "Biconomy"
        ]
        for venue, book in books:
            for rate, name in ((D(fee), n) for fee in ("0.0005", "0.002", "0.005") for n in LEVELS):
                market = replace(book, fee=rate)
                with self.subTest(venue=venue, bid=market.bid, fee=rate, level=name):
                    _, trips, fall, share, minutes = LEVELS[name]
                    width, _, lower, upper = self.level_range(market, name, rate * 100)
                    plan = trading.suggest(venue, RANGE.mode, market, level=name)
                    self.assertEqual(
                        (plan.width, plan.lower, plan.upper, plan.minutes, plan.max_age),
                        (width, lower, upper, minutes, 600),
                    )
                    switches = (plan.fixed_size, plan.one_sided, plan.total, plan.skew_bp)
                    self.assertEqual(switches, (True, True, 0, 0))
                    held, clip = market.total_firo, plan.clip
                    self.assertEqual(plan.target_firo, held)
                    # One order each way for the day, the resting pair plus the round trips,
                    # and a stop at the level's fall of the FIRO price.
                    limits = Limits(
                        down(held - clip * (1 + rate), unit),
                        held + clip,
                        up(2 * clip * upper * (1 + trips), unit),
                        up(D(fall) / 100 * (held + clip) * market.bid, unit),
                    )
                    self.assertEqual(plan.limits, limits)
                    _, (buy, sell), _ = trading.preview_details(plan, market, profile)
                    self.assertEqual((buy.qty, sell.qty), (clip, clip))
                    # With no amount entered: the level's share of the smaller balance, each
                    # side funded on its own, and never above the exchange's ceiling.
                    funded = min(market.usdt / upper, market.firo) * sell.price / (1 + rate)
                    amount = min(CEILINGS[venue], funded * share / 100)
                    self.assertEqual(clip, down(amount / sell.price, market.rules.step))

    def test_levels_keep_random_books_funded_and_every_fill_near_the_planned_price(self):
        rng = random.Random(7)
        profile = Path(self.enterContext(TemporaryDirectory()))
        rule_sets = {venue: market.rules for venue, market in self.snapshot_markets()}
        zero, plans = {"buy": D(0), "sell": D(0)}, 0
        for _ in range(500):
            venue = rng.choice(("NonKYC", "MEXC"))
            rules = rule_sets[venue]
            price = D(str(round(rng.uniform(0.05, 5), 5)))
            gap = D(rng.choice(("0.0005", "0.003", "0.006", "0.012", "0.03")))
            bid, ask = down(price * (1 - gap / 2), rules.tick), up(price * (1 + gap / 2), rules.tick)
            fee = D(rng.choice(("0", "0.0005", "0.001", "0.002", "0.0025", "0.005", "0.01")))
            firo = D(str(round(rng.uniform(0, 2000), rng.choice((0, 2, 4)))))
            usdt = D(str(round(rng.uniform(0, 2000), rng.choice((0, 2, 6)))))
            locked = D(rng.choice(("0", "3.5")))
            name = rng.choice(tuple(LEVELS))
            typed = (
                D(rng.choice(("1", "2", "7.5", "25", "50", "120", "300")))
                if rng.random() < 0.5
                else None
            )
            case = (venue, name, typed, bid, ask, fee, firo, usdt)
            if bid <= 0:
                continue
            market = Market(
                rules, bid, ask, D(3), D(3), firo, usdt, fee,
                total_firo=firo + locked, total_usdt=usdt, server_ms=EPOCH,
            )  # fmt: skip
            entered = {} if typed is None else {"depth_usdt": typed}
            try:
                plan = trading.suggest(venue, RANGE.mode, market, entered=entered, level=name)
            except TradingError:
                continue  # A level may refuse a book or an amount, and only in words.
            plans += 1
            rate = plan.fee_pct / 100
            # The plan passes today's preview with the journal's limit checks, unchanged.
            _, orders, _ = trading.preview_details(plan, market, profile)
            self.assertEqual(
                [(t.side, t.qty) for t in orders], [("buy", plan.clip), ("sell", plan.clip)], case
            )
            # The sale is worth at most the amount asked for or the exchange's ceiling.
            self.assertLessEqual(orders[1].price * plan.clip, typed or CEILINGS[venue], case)
            # The buy is funded at the range ceiling and the sale with a fee in FIRO.
            self.assertLessEqual(plan.clip * plan.upper * (1 + rate), usdt, case)
            self.assertLessEqual(plan.clip * (1 + rate), firo, case)
            # Wherever the book moves, no sale is priced further below and no purchase further
            # above the planned price than the slack, and a quote's distance from a price
            # that has moved adds its own small share.
            width, move, lower, upper = self.level_range(market, name, plan.fee_pct)
            self.assertEqual((plan.width, plan.lower, plan.upper), (width, lower, upper), case)
            mid, width = (bid + ask) / 2, width / 10000
            worst = max(D("0.002"), rate) + width * move
            steps = (D("0.5"), D("0.9"), D("0.999"), D("1.001"), D(2))
            for share in (sign * step for sign in (-1, 1) for step in steps):
                moved = mid * (1 + move * share)
                book = (down(moved * D("0.9999"), rules.tick), up(moved * D("1.0001"), rules.tick))
                if book[0] <= 0:
                    continue
                try:
                    quotes = plan.quotes(replace(market, bid=book[0], ask=book[1]), zero, 0)
                except TradingError:
                    quotes = ()
                # Coarse price steps can end a session a little early. That is the safe side.
                if abs(share) < D("0.95") and rules.tick * 20 < mid * move:
                    self.assertEqual(len(quotes), 2, (case, share))
                if abs(share) > D("1.5"):
                    self.assertFalse(quotes, (case, share))
                for ticket in quotes:
                    if ticket.side == "sell":
                        self.assertGreaterEqual(ticket.price, mid * (1 - worst) - 2 * rules.tick, case)
                    else:
                        self.assertLessEqual(ticket.price, mid * (1 + worst) + 2 * rules.tick, case)
        self.assertGreater(plans, 300)

    def test_a_wider_stop_from_the_risk_table_would_break_the_bound_on_each_fill(self):
        # The risk table's pause thresholds are 2, 3 and 4%. The engine cannot pause, and it
        # prices around whatever midpoint the book shows. With such a move as the stop, a
        # midpoint pushed to the edge lets a sale be priced that far, less the distance, below
        # the planned price. Keep the tight range until the engine has a pause or a second
        # price source.
        _, market = next(self.snapshot_markets())
        mid, tick = (market.bid + market.ask) / 2, market.rules.tick
        zero = {"buy": D(0), "sell": D(0)}
        for name, stop in (("Cautious", 2), ("Balanced", 3), ("Active", 4)):
            with self.subTest(level=name):
                plan = trading.suggest("NonKYC", RANGE.mode, market, level=name)
                width = plan.width / 10000
                wide = replace(
                    plan,
                    lower=down(mid * (1 - D(stop) / 100) * (1 - width), tick),
                    upper=up(mid * (1 + D(stop) / 100) * (1 + width), tick),
                )
                pushed = mid * (1 - (D(stop) - D("0.1")) / 100)
                book = replace(market, bid=down(pushed, tick) - tick, ask=down(pushed, tick) + tick)
                bound = mid * (1 - D("0.002") - plan.fee_pct / 100)
                self.assertLess(wide.quotes(book, zero, 0)[1].price, bound)
                with self.assertRaisesRegex(TradingError, "range"):
                    plan.quotes(book, zero, 0)

    def test_level_refusals_name_the_amount_in_money(self):
        _, market = next(self.snapshot_markets())
        poor = replace(market, firo=D(3), total_firo=D(3))
        wide = replace(market, ask=D("0.61"))
        # Enough for 40 USDT a side at the price now, not at the range ceiling or with a FIRO fee.
        cash = replace(market, usdt=D("40.5"), total_usdt=D("40.5"))
        coins = replace(market, firo=D("69.3"), total_firo=D("69.3"))
        dust = replace(market, total_firo=market.total_firo + D("1e-13"))
        for venue, mode, book, amount, message in (
            ("NonKYC", RANGE.mode, market, "51", "51 USDT on each side is above the 50 USDT"),
            ("MEXC", RANGE.mode, market, "300.01", "300.01 USDT on each side is above the 300 USDT"),
            ("NonKYC", RANGE.mode, market, "1", "^1 USDT on each side is below .* about 1.04 USDT"),
            (
                "NonKYC",
                RANGE.mode,
                poor,
                None,
                "0.17 USDT on each side is below .* 10% of your smaller",
            ),
            ("NonKYC", RANGE.mode, cash, "40", "cannot cover 40 USDT .* about 39.9[0-9] USDT"),
            ("NonKYC", RANGE.mode, coins, "40", "cannot cover 40 USDT .* about 39.9[0-9] USDT"),
            ("NonKYC", RANGE.mode, wide, None, "0.61 to sell, are too far apart for Balanced"),
            ("NonKYC", RANGE.mode, dust, None, "12 decimal places. Use Custom"),
            ("Biconomy", RANGE.mode, market, None, "not available on Biconomy"),
            ("NonKYC", "Buyback", market, None, "Provide liquidity only"),
        ):
            entered = {"depth_usdt": D(amount)} if amount else {}
            with self.subTest(message=message), self.assertRaisesRegex(TradingError, message):
                trading.suggest(venue, mode, book, entered=entered, level="Balanced")
        # The ceiling itself can be entered. The sale is then worth it, less a part of one step.
        entered = {"depth_usdt": CEILINGS["NonKYC"]}
        plan = trading.suggest("NonKYC", RANGE.mode, market, entered=entered, level="Balanced")
        _, sale = plan.quotes(market, {"buy": D(0), "sell": D(0)}, 0)
        self.assertEqual(plan.clip, down(CEILINGS["NonKYC"] / sale.price, market.rules.step))

    def test_limits_saved_today_bind_a_level_to_the_holdings_its_first_session_began_at(self):
        _, market = next(self.snapshot_markets())
        first = trading.suggest(
            "NonKYC", RANGE.mode, market, entered={"depth_usdt": D(25)}, level="Balanced"
        )
        # The buy filled and the price fell. The same amount is now more FIRO than one order.
        held = first.limits.max_firo
        later = replace(market, bid=D("0.56000"), ask=D("0.56300"), firo=held, total_firo=held)
        with self.assertRaisesRegex(
            TradingError, r"Today's limits allow at most 24\.\d\d USDT on each"
        ):
            trading.suggest(
                "NonKYC", RANGE.mode, later, first.limits, entered={"depth_usdt": D(25)}, level="Active"
            )
        plan = trading.suggest("NonKYC", RANGE.mode, later, first.limits, level="Active")
        self.assertIs(plan.limits, first.limits)
        self.assertEqual((plan.target_firo, plan.clip), (market.total_firo, first.clip))
        # At the day's maximum only the sale is quoted, back toward where the day began.
        self.assertEqual([t.side for t in plan.quotes(later, {"buy": D(0), "sell": D(0)}, 0)], ["sell"])
        outside = replace(later, firo=held + 1, total_firo=held + 1)
        with self.assertRaisesRegex(TradingError, "outside today's limits"):
            trading.suggest("NonKYC", RANGE.mode, outside, first.limits, level="Active")
        terms = trading.trade_levels.explain(plan, later, "Active", used=D("24.5"), saved=True)
        self.assertIn("24.50 USDT of that is already used.", terms[1])
        self.assertIn("midnight UTC. Active sets no new limits today.", terms[1])
        # The saved stop counts from today's first order, so no fall from the price now is named.
        self.assertTrue(terms[2].endswith("until midnight UTC. It does not sell your FIRO."))
        fresh = trading.trade_levels.explain(first, market, "Balanced")
        self.assertNotIn("sets no new limits", " ".join(fresh))
        self.assertIn("A fall of about 6% in the FIRO price alone can do that.", fresh[2])
        # Limits that no level made. A buy and a sale with its fee in FIRO share the room between
        # them, so the target lies a little above the middle and the order is a whole step.
        own = Limits(D(990), D(1100), D(80), D(4))
        plan = trading.suggest("NonKYC", RANGE.mode, market, own, level="Balanced")
        room = (own.max_firo - own.min_firo) / (2 + plan.fee_pct / 100)
        self.assertEqual(
            (plan.target_firo, plan.clip),
            (down(own.max_firo - room, D("1e-12")), down(room, market.rules.step)),
        )
        # Limits with less room than the smallest order, and holdings below the minimum, are refused.
        narrow = replace(own, min_firo=D(999), max_firo=D(1001))
        with self.assertRaisesRegex(TradingError, r"allow at most 0\.57 USDT .* is about 1\.04 USDT"):
            trading.suggest("NonKYC", RANGE.mode, market, narrow, level="Balanced")
        below = replace(market, firo=D(989), total_firo=D(989))
        with self.assertRaisesRegex(TradingError, "outside today's limits"):
            trading.suggest("NonKYC", RANGE.mode, below, own, level="Balanced")

    def test_a_levels_hint_and_review_sentences_state_its_own_figures(self):
        _, market = next(self.snapshot_markets())
        held, mid = market.total_firo, (market.bid + market.ask) / 2
        for name, (_, trips, fall, _, minutes) in LEVELS.items():
            with self.subTest(level=name):
                hint = trading.trade_levels.describe(name)
                # The resting pair fills as well, so the day allows one pair more than the round trips.
                self.assertIn(f"than you hold and about {trips + 1} buy and sell pairs", hint)
                self.assertIn(f"and it stops if FIRO falls about {fall}%.", hint)
                plan = trading.suggest("NonKYC", RANGE.mode, market, level=name)
                limits, rate = plan.limits, plan.fee_pct / 100
                width, move, lower, upper = self.level_range(market, name, plan.fee_pct)
                each = f"{plan.clip * mid:.2f}"
                more, less = limits.max_firo - held, held - limits.min_firo
                # The buy sits on the range floor at the lowest midpoint that still quotes, and
                # the sale on its ceiling at the highest. The other order of each pair is the
                # lowest sale and the highest buy of the session.
                pair = (1 + width / 10000) / (1 - width / 10000)
                sale, buy = lower * pair, upper / pair
                # One full order bought at the highest price, fee included, is worth this
                # much less after a fall.
                lost = [f"{plan.clip * buy * (drop + plan.fee_pct) / 100:.2f}" for drop in (5, 10)]
                worse = max(1 - sale / mid, buy / mid - 1) + rate
                terms = trading.trade_levels.explain(plan, market, name)
                for sentence, part in (
                    (0, f"of up to {plan.clip.normalize():f} FIRO each, about {each} USDT, kept at"),
                    (0, f"kept at least {width / 100:f}% from the market price."),
                    (1, f"up to {more.normalize():f} FIRO more or {less.normalize():f} FIRO less"),
                    (1, f"and orders worth about {limits.daily_usdt:.2f} USDT at most"),
                    (2, f"worth about {limits.loss_usdt:.2f} USDT less than at today's first order"),
                    (2, f"A fall of about {fall}% in the FIRO price alone can do that."),
                    (3, f"It ends after {minutes} min, at midnight UTC, when today's order value"),
                    (
                        3,
                        f"or at the latest when the price has moved about {(move * 100).normalize():f}%",
                    ),
                    (3, "It ends sooner if other people's orders are far from the price or disappear."),
                    (4, f"up to two orders of about {each} USDT each stay on NonKYC and can still"),
                    (5, f"about {lost[0]} USDT less than you paid if the price ends 5% below"),
                    (5, f"your buy price, or {lost[1]} USDT less at 10% below."),
                    (5, f"up to {round(worse * 100, 2).normalize():f}% worse than the price now, fee"),
                    (5, f"included, about {limits.daily_usdt * worse:.2f} USDT today at most."),
                ):
                    self.assertIn(part, terms[sentence])

    def test_on_a_wide_book_the_review_states_bounds_that_the_quotes_keep(self):
        _, market = next(self.snapshot_markets())
        price, tick = (market.bid + market.ask) / 2, market.rules.tick
        # Other people's best prices are 2.7% apart: more than twice Balanced's distance of 1%,
        # and still inside its range.
        wide = replace(market, bid=down(price * D("0.9865"), tick), ask=up(price * D("1.0135"), tick))
        mid, zero = (wide.bid + wide.ask) / 2, {"buy": D(0), "sell": D(0)}
        plan = trading.suggest("NonKYC", RANGE.mode, wide, level="Balanced")
        # Both orders join the best prices, which lie further out than the level's distance.
        self.assertEqual([t.price for t in plan.quotes(wide, zero, 0)], [wide.bid, wide.ask])

        def last(sign):
            """How many ticks the book can shift this way before the plan stops quoting."""
            for ticks in range(int((plan.upper - plan.lower) / tick)):
                shift = sign * (ticks + 1) * tick
                try:
                    plan.quotes(replace(wide, bid=wide.bid + shift, ask=wide.ask + shift), zero, 0)
                except TradingError:
                    return ticks

        # This book keeps the orders further out and ends the session sooner than the plan alone.
        kept, moved = (wide.ask - wide.bid) / 2 / mid * 100, min(last(-1), last(1)) * tick / mid * 100
        self.assertEqual((round(kept, 2), round(moved, 1)), (D("1.35"), D("0.8")))
        # The sentences give the plan's own figures, which hold on any book: the book can close
        # up again, and the session then quotes 1% away until the price has moved 1.2%.
        terms = trading.trade_levels.explain(plan, wide, "Balanced")
        self.assertIn("kept at least 1% from the market price.", terms[0])
        self.assertIn("or at the latest when the price has moved about 1.2% either way.", terms[3])

    def test_small_one_way_budgets_give_manual_guidance_without_a_retry_loop(self):
        market = replace(self.range_book, usdt=D(10), firo=D(10))
        for mode in ("Limit buy", "Limit sell", "Buyback", "Liquidation"):
            entered = {} if mode.startswith("Limit") else {"total": D(2)}
            with (
                self.subTest(mode=mode),
                self.assertRaisesRegex(trading.IncompleteSuggestion, "manually") as caught,
            ):
                trading.suggest("NonKYC", mode, market, entered=entered)
            self.assertNotIn("Suggest from balances again", str(caught.exception))

    def test_explicit_manual_size_can_exceed_defaults_but_never_funds_or_saved_limits(self):
        market = replace(BOOK, bid_qty=D(1), ask_qty=D(1), usdt=D(2), firo=D(2))
        for mode in ("Limit buy", "Limit sell"):
            with self.subTest(mode=mode):
                entered = {"total": D("1.99")}
                plan = trading.suggest("NonKYC", mode, market, entered=entered)
                self.assertEqual(plan.total, entered["total"])
                trading.preview(plan, market)
                limits = replace(LIMITS, daily_usdt=D("1.05"))
                with self.assertRaisesRegex(trading.IncompleteSuggestion, "Saved limits"):
                    trading.suggest("NonKYC", mode, market, limits, entered=entered)
                for qty in ("1", "1.995", "4"):
                    with self.assertRaises(trading.IncompleteSuggestion):
                        trading.suggest("NonKYC", mode, market, entered={"total": D(qty)})

    def test_zero_fee_and_zero_firo_allow_buy_with_verified_totals(self):
        market = replace(BOOK, fee=D(0), firo=D(0), total_firo=D(0))
        plan = trading.suggest("MEXC", "Buyback", market)
        self.assertEqual(plan.fee_pct, D(".01"))
        self.assertEqual(plan.limits.min_firo, 0)
        self.assertEqual(plan.total, D("9.09"))
        self.assertIn("Waiting", trading.preview(plan, market))

    def test_small_account_preserves_subcent_limits_without_rounding_up_to_minimum(self):
        market = replace(
            BOOK,
            rules=Rules(D(".0001"), D(".001"), D(0), D(0)),
            firo=D(0),
            total_firo=D(0),
            usdt=D(".1"),
            total_usdt=D(".1"),
        )
        plan = trading.suggest("Biconomy", "Limit buy", market)
        self.assertEqual(plan.total, D(".009"))
        self.assertEqual(plan.limits.loss_usdt, D(".001"))
        self.assertEqual(plan.limits.daily_usdt, market.bid * plan.total)
        rules = replace(market.rules, min_qty=D(".0091"))
        with self.assertRaisesRegex(TradingError, "minimum 0.010 FIRO"):
            trading.suggest("Biconomy", "Limit buy", replace(market, rules=rules))

    def test_no_suggestion_if_snapshot_or_limits_cannot_support_minimum(self):
        for mode, market, limits, message in (
            ("Limit buy", replace(BOOK, total_firo=None), None, "total MEXC FIRO"),
            ("Liquidation", replace(BOOK, total_usdt=D(10)), None, "total MEXC USDT"),
            ("Limit sell", replace(BOOK, firo=D(30)), None, "free funds"),
            ("Buyback", replace(BOOK, usdt=D(20)), None, "free funds"),
            ("Limit buy", replace(BOOK, bid_qty=D(36)), None, "depth"),
            ("Two-sided range", replace(BOOK, ask_qty=D(36)), None, "depth"),
            ("Two-sided range", replace(BOOK, ask=D(".70")), None, "range"),
            ("Two-sided range", replace(BOOK, total_firo=D("100.0000000000001")), None, "12 decimal"),
            ("Limit buy", replace(BOOK, fee=D(".01001")), None, "fee"),
            ("Limit sell", BOOK, replace(LIMITS, max_firo=D(99)), "outside"),
            ("Two-sided range", BOOK, replace(LIMITS, min_firo=D(100)), "minimum"),
        ):
            with (
                self.subTest(mode=mode, message=message),
                self.assertRaisesRegex(TradingError, message),
            ):
                trading.suggest("MEXC", mode, market, limits)


class SliceErrorTests(unittest.TestCase):
    def test_paced_quotes_release_exact_steps_without_funding_a_cycle_early(self):
        for mode in ("Buyback", "Liquidation"):
            with self.subTest(mode=mode):
                plan = replace(
                    MANUAL,
                    mode=mode,
                    limit=BOOK.bid,
                    minutes=18,
                    total=D("12.60"),
                    clip=D(2),
                    participation=D(10),
                )
                filled = {"buy": D(0), "sell": D(0)}
                self.assertFalse(plan.quotes(BOOK, filled, 119))
                (ticket,) = plan.quotes(BOOK, filled, 120)
                self.assertEqual(ticket.qty, D("1.82"))
                self.assertEqual(plan._released(1080), plan.total)

    def error(self, plan, market=BOOK):
        with self.assertRaises(TradingError) as caught:
            trading.preview(plan, market)
        return str(caught.exception)

    def test_range_reports_each_thin_side_at_its_own_quote_price(self):
        market = replace(BOOK, bid_qty=D("4.2"), ask_qty=D("10.1"))
        heading, buy, bid, sell, ask, action = filter(None, self.error(RANGE, market).splitlines())
        self.assertIn("NonKYC · Minimum per order 0.1 FIRO and 1 USDT", heading)
        self.assertIn("Your buy at 0.5445 USDT · 0.42 FIRO · minimum 1.84 FIRO", buy)
        self.assertIn("10% of the best bid depth · 4.2 FIRO shown, 18.40 FIRO needed", bid)
        self.assertIn("Your sell at 0.5555 USDT · 1.01 FIRO · minimum 1.81 FIRO", sell)
        self.assertIn("10% of the best ask depth · 10.1 FIRO shown, 18.10 FIRO needed", ask)
        self.assertIn("Fixed size", action)
        self.assertNotIn("order cap", buy + sell)
        deeper = replace(BOOK, bid_qty=D("18.4"), ask_qty=D("18.1"))
        self.assertIn("buy 1.84 at 0.5445", trading.preview(RANGE, deeper))

    def test_nonkyc_thin_book_explains_both_sides_without_changing_size(self):
        market = replace(
            BOOK,
            rules=Rules(D(".00001"), D(".0001"), D(0), D(1)),
            bid=D(".57045"),
            ask=D(".58198"),
            bid_qty=D("2.02610000"),
            ask_qty=D("2.01340000"),
        )
        plan = replace(RANGE, participation=D(5))
        with self.assertRaises(trading.IncompleteSuggestion) as draft:
            trading.suggest(plan.venue, plan.mode, market)
        with self.assertRaises(trading.OrderSizeError) as preview:
            trading.preview(plan, market)
        self.assertTrue(draft.exception.depth_limited and preview.exception.depth_limited)
        self.assertNotIn("clip", draft.exception.fields)
        self.assertFalse(plan.fixed_size)
        self.assertEqual(str(draft.exception), str(preview.exception))
        heading, buy, bid, sell, ask, action = filter(None, str(preview.exception).splitlines())
        self.assertEqual(heading, "NonKYC · Minimum per order 1 USDT")
        self.assertEqual(buy, "Your buy at 0.57045 USDT · 0.1013 FIRO · minimum 1.7531 FIRO")
        self.assertEqual(bid, "5% of the best bid depth · 2.0261 FIRO shown, 35.0620 FIRO needed")
        self.assertEqual(sell, "Your sell at 0.58198 USDT · 0.1006 FIRO · minimum 1.7183 FIRO")
        self.assertEqual(ask, "5% of the best ask depth · 2.0134 FIRO shown, 34.3660 FIRO needed")
        self.assertIn("Wait for more depth or review Fixed size", action)
        deeper = replace(market, bid_qty=D("35.0620"), ask_qty=D("34.3660"))
        _, orders, _ = trading.preview_details(plan, deeper)
        self.assertEqual([o.qty for o in orders], [D("1.7531"), D("1.7183")])
        self.assertIn("Fixed size", trading.preview(replace(plan, fixed_size=True), market))

    def test_fixed_size_guidance_is_specific_to_depth_limited_ranges(self):
        thin = replace(BOOK, bid_qty=D(1))
        for plan, market in (
            (replace(RANGE, clip=D(1), fixed_size=True), thin),
            (replace(RANGE, clip=D(1)), BOOK),
            (replace(MANUAL, mode="Buyback", clip=D(3), participation=D(5)), thin),
        ):
            with self.subTest(plan=plan), self.assertRaises(trading.OrderSizeError) as caught:
                trading.preview(plan, market)
            self.assertFalse(caught.exception.depth_limited)
            self.assertNotIn("Fixed size", str(caught.exception))
        with self.assertRaises(trading.IncompleteSuggestion) as caught:
            trading.suggest(RANGE.venue, RANGE.mode, replace(thin, usdt=D(1)))
        self.assertFalse(caught.exception.depth_limited)
        self.assertIn("limited by USDT", str(caught.exception))
        self.assertNotIn("Fixed size", str(caught.exception))

    def test_paced_order_distinguishes_total_and_cap_from_temporary_wait(self):
        plan = replace(
            MANUAL, mode="Buyback", limit=D(".40"), total=D(2), clip=D(1), participation=D(5)
        )
        message = self.error(plan)
        self.assertIn("MEXC · Minimum per order", message)
        self.assertIn("Your buy at 0.40 USDT · 1 FIRO · minimum 2.5 FIRO", message)
        self.assertIn("total of 2 FIRO and order cap of 1 FIRO", message)
        self.assertNotIn("depth", message)
        plan = replace(plan, venue="Biconomy", mode="Liquidation", limit=D(".59"))
        message = self.error(plan)
        self.assertIn("Biconomy · Minimum per order", message)
        self.assertIn("Your sell at 0.59 USDT · 1 FIRO · minimum 1.70 FIRO", message)
        self.assertIn("order cap of 1 FIRO", message)
        self.assertNotIn("total", message)
        self.assertIn("Waiting", trading.preview(replace(plan, clip=D("1.70")), BOOK))

    def test_target_scaling_applies_to_both_cap_and_depth_before_rounding(self):
        plan = replace(RANGE, target_firo=D(50))
        message = self.error(plan, replace(BOOK, bid_qty=D(40)))
        self.assertIn("Your buy at 0.5445 USDT · 1.14 FIRO", message)
        self.assertIn("20/70", message)
        self.assertIn("50 FIRO target against 100 held", message)
        self.assertIn("At least 6.44 FIRO", message)
        self.assertIn("bid depth · 40 FIRO shown, 64.40 FIRO needed", message)
        self.assertNotIn("Your sell", message)
        blocked = self.error(plan, replace(BOOK, total_firo=D(120)))
        self.assertIn("0/70", blocked)
        self.assertNotIn("order cap", blocked)
        self.assertNotIn("Wait for", blocked)
        # Less than one order of room: a larger cap or more depth could not help either.
        tight = self.error(plan, replace(BOOK, total_firo=D(119)))
        self.assertIn("Only 1 FIRO of room is left before your Maximum FIRO held of 120.", tight)
        self.assertNotIn("order cap", tight)
        self.assertNotIn("Wait for", tight)
        low = self.error(plan, replace(BOOK, total_firo=D(1)))
        self.assertIn("Only 1 FIRO of room is left before your Minimum FIRO held of 0.", low)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.entry = Entry("test-key", "test-secret")
        self.stop = Event()
        self.now = 0
        self.enterContext(patch.object(trading, "time")).monotonic.side_effect = lambda: self.now
        self.enterContext(patch.object(self.stop, "wait", side_effect=self.wait))
        self.clients = {"MEXC": Mock(), "NonKYC": Mock()}
        self.enterContext(patch.dict(trading.CLIENTS, self.clients, clear=True))
        for venue, factory in self.clients.items():
            client = factory.return_value
            client.preflight.return_value = BOOK
            client.fills.side_effect = fills
            client.prices.return_value = price_book(venue=venue)
            client.submit.side_effect = client.query.side_effect = report
            client.cancel.side_effect = lambda t: report(t, terminal=True)

    def wait(self, seconds):
        self.now += seconds
        return self.stop.is_set()

    def session(self, plan):
        return Session(self.profile, self.entry, plan, self.stop, Mock())

    def test_missing_exposure_prevents_any_order(self):
        with (
            patch.object(trading.live_limits, "assess", return_value=None),
            self.assertRaisesRegex(TradingError, "Cannot confirm daily limits"),
        ):
            self.session(MANUAL).run()
        self.clients["MEXC"].return_value.submit.assert_not_called()
        self.assertFalse(history(self.profile))

    def test_partial_firo_fee_over_ceiling_starts_cleanup_at_first_poll(self):
        client = self.clients["MEXC"].return_value
        client.query.side_effect = lambda ticket: report(ticket, 1)
        client.cancel.side_effect = lambda ticket: report(ticket, 1, terminal=True)

        def charged(ticket, response):
            (fill,) = fills(ticket, response)
            return (replace(fill, fee=D(".0021"), fee_asset="FIRO"),)

        client.fills.side_effect = charged
        with self.assertRaisesRegex(TradingError, "charged.*fee ceiling"):
            self.session(MANUAL).run()
        self.assertEqual(self.now, trading.INTERVAL)
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertFalse(outstanding(self.profile))
        self.assertIn("fees 0.0021 FIRO", history(self.profile))

    def test_actual_fee_ceiling_includes_exact_limit_in_each_asset(self):
        fill = Fill("1", EPOCH, D(".50"), D(2), D(1), D(".002"), "USDT", True)
        MANUAL.check_fees((fill, replace(fill, fee=D(".004"), fee_asset="FIRO")))
        with self.assertRaisesRegex(TradingError, "charged.*fee ceiling"):
            MANUAL.check_fees((replace(fill, fee=D(".00200001")),))

    def test_nonkyc_fee_ceiling_allows_less_than_one_unit_of_rounding(self):
        plan = replace(MANUAL, venue="NonKYC")  # A fee ceiling of 0.2%.
        rate, unit = D("0.002"), D("0.00000001")
        stop = "charged.*fee ceiling"
        # 0.54321 x 1.2345 = 0.670592745 has nine decimals. 0.2% of it is 0.00134118549.
        price, qty = D("0.54321"), D("1.2345")
        product = price * qty
        exact = product * rate
        fill = Fill("1", EPOCH, price, qty, product, exact, "USDT", False)
        plan.check_fees((fill,))
        for rounding in (ROUND_DOWN, ROUND_HALF_UP, ROUND_HALF_EVEN, ROUND_UP):
            with self.subTest(rounding=rounding):
                plan.check_fees((replace(fill, fee=exact.quantize(unit, rounding=rounding)),))
        # The ceiling applies to the trade value rounded up to eight decimals, 0.67059275.
        # Up to one whole unit above that is rounding.
        ceiling = product.quantize(unit, rounding=ROUND_CEILING) * rate
        self.assertEqual(ceiling, D("0.0013411855"))
        for fee in (ceiling + D("0.0000000099999"), ceiling + unit):
            with self.subTest(fee=fee):
                plan.check_fees((replace(fill, fee=fee),))
        # More than one unit is a higher fee, and so is a higher rate.
        for fee in (ceiling + unit + D("1E-30"), ceiling + 2 * unit, product * D("0.0025")):
            with self.subTest(fee=fee), self.assertRaisesRegex(TradingError, stop):
                plan.check_fees((replace(fill, fee=fee),))
        # Binary arithmetic can turn a fee that needs no rounding into one unit more:
        # 154 FIRO at 0.53278 cost 82.04812, and 0.2% of that is 0.16409624 exactly.
        whole = Fill("2", EPOCH, D("0.53278"), D(154), D("82.04812"), D("0.16409625"), "USDT", False)
        self.assertEqual(whole.fee - whole.quote * rate, unit)
        plan.check_fees((whole,))
        with self.assertRaisesRegex(TradingError, stop):
            plan.check_fees((replace(whole, fee=D("0.16409626")),))
        # MEXC and Biconomy are held to the exact ceiling, in either fee asset.
        up = exact.quantize(unit, rounding=ROUND_UP)
        for venue in ("MEXC", "Biconomy"):
            strict = replace(plan, venue=venue)
            strict.check_fees((fill,))
            with self.subTest(venue=venue), self.assertRaisesRegex(TradingError, stop):
                strict.check_fees((replace(fill, fee=up),))
        # NonKYC reports its fees in USDT. A FIRO fee gets no allowance there either.
        in_firo = replace(fill, fee=qty * rate, fee_asset="FIRO")
        plan.check_fees((in_firo,))
        with self.assertRaisesRegex(TradingError, stop):
            plan.check_fees((replace(in_firo, fee=qty * rate + D("0.000000001")),))

    def test_nonkyc_fee_ceiling_counts_the_larger_of_the_product_and_the_recorded_gross(self):
        plan = replace(MANUAL, venue="NonKYC")
        rate, unit, slack = D("0.002"), D("0.00000001"), D("0.000000019")
        stop = "charged.*fee ceiling"
        # NonKYC may charge its rate on the exact product or on the gross it reports, and
        # the recorded gross may differ from the product by less than two units.
        # 0.00114 x 438.5965 = 0.50000001, so 0.2% of the product is 0.00100000002 and
        # rounds up to 0.00100001. The recorded gross is lower here.
        price, qty = D("0.00114"), D("438.5965")
        self.assertEqual(price * qty, D("0.50000001"))
        charged_on_product = (price * qty * rate).quantize(unit, rounding=ROUND_UP)
        low = Fill("1", EPOCH, price, qty, price * qty - slack, charged_on_product, "USDT", False)
        self.assertGreaterEqual(low.fee - low.quote * rate, unit)
        plan.check_fees((low,))
        # 0.0007 x 714.2857 = 0.49999999. The recorded gross is higher here, 0.2% of it is
        # 0.001000000018, and that rounds up to 0.00100001.
        price, qty = D("0.0007"), D("714.2857")
        self.assertEqual(price * qty, D("0.49999999"))
        gross = price * qty + slack
        charged_on_gross = (gross * rate).quantize(unit, rounding=ROUND_UP)
        high = Fill("2", EPOCH, price, qty, gross, charged_on_gross, "USDT", False)
        self.assertGreaterEqual(high.fee - price * qty * rate, unit)
        plan.check_fees((high,))
        # One more unit is too much against either figure.
        for fill in (low, high):
            with self.subTest(fill=fill.trade_id), self.assertRaisesRegex(TradingError, stop):
                plan.check_fees((replace(fill, fee=fill.fee + unit),))
        # With the smaller of the two figures alone, each of these fees would be more than
        # one unit above the ceiling.
        self.assertGreater(low.fee - low.quote * rate, unit)
        self.assertGreater(high.fee - high.price * high.qty * rate, unit)
        # NonKYC may also round the product up to eight decimals before it charges its rate,
        # while the gross it reports stays lower. Here the ceiling is 0.15%:
        # 0.47084 x 3776.5623 = 1778.156593332, charged on 1778.15659334.
        plan = replace(plan, fee_pct=D("0.15"))
        price, qty, rate = D("0.47084"), D("3776.5623"), D("0.0015")
        self.assertEqual(price * qty, D("1778.156593332"))
        fee = (D("1778.15659334") * rate).quantize(unit, rounding=ROUND_UP)
        rounded = Fill("3", EPOCH, price, qty, D("1778.15659333"), fee, "USDT", False)
        self.assertEqual(fee, D("2.66723490"))
        self.assertGreater(fee - price * qty * rate, unit)
        plan.check_fees((rounded,))
        with self.assertRaisesRegex(TradingError, stop):
            plan.check_fees((replace(rounded, fee=fee + unit),))

    def test_nonkyc_fee_ceiling_passes_every_rounding_of_fee_value_and_total(self):
        plan = replace(MANUAL, venue="NonKYC")
        rate, unit = D("0.002"), D("0.00000001")
        modes = (ROUND_DOWN, ROUND_HALF_UP, ROUND_HALF_EVEN, ROUND_UP)
        checked = 0
        for tick in range(54000, 54040):
            for step in range(12340, 12380, 3):
                price, qty = D(tick) / 100000, D(step) / 10000
                product = price * qty
                for value_mode in (None, *modes):
                    # The exchange charges its rate on the exact product, or on the product
                    # it first rounded to eight decimals.
                    value = product if value_mode is None else product.quantize(unit, value_mode)
                    for fee_mode in modes:
                        fee = (value * rate).quantize(unit, rounding=fee_mode)
                        for total_mode in modes:
                            for buy in (True, False):
                                # What it reports as paid or received, and the gross that
                                # leaves once the fee is taken out again.
                                total = (value + fee if buy else value - fee).quantize(
                                    unit, rounding=total_mode
                                )
                                gross = total - fee if buy else total + fee
                                fill = Fill("1", EPOCH, price, qty, gross, fee, "USDT", False)
                                plan.check_fees((fill,))
                                checked += 1
        self.assertEqual(checked, 40 * 14 * 5 * 4 * 4 * 2)

    def test_nonkyc_fee_ceiling_holds_each_fill_of_a_batch_on_its_own(self):
        plan = replace(MANUAL, venue="NonKYC")
        rate, unit = D("0.002"), D("0.00000001")
        price, qty = D("0.54321"), D("1.2345")
        product = price * qty
        ceiling = product.quantize(unit, rounding=ROUND_CEILING) * rate
        # The allowance is per fill. Three fills that are each 0.6 units above the ceiling
        # pass together, although they add up to 1.8 units.
        within = Fill("1", EPOCH, price, qty, product, ceiling + D("0.000000006"), "USDT", False)
        plan.check_fees((within, replace(within, trade_id="2"), replace(within, trade_id="3")))
        # One fill two units above stops the session wherever it stands among the others.
        over = replace(within, trade_id="4", fee=ceiling + 2 * unit)
        for batch in ((over, within), (within, over), (within, over, within)):
            with (
                self.subTest(position=batch.index(over), fills=len(batch)),
                self.assertRaisesRegex(TradingError, "charged.*fee ceiling"),
            ):
                plan.check_fees(batch)

    def test_the_fee_ceiling_holds_from_one_quantity_step_to_millions_of_usdt(self):
        plan = replace(MANUAL, venue="NonKYC")  # A fee ceiling of 0.2%.
        rate, unit = D("0.002"), D("0.00000001")
        stop = "charged.*fee ceiling"
        sizes = (
            (D("0.50001"), D("0.0001")),  # One quantity step, 0.000050001 USDT.
            (D("0.54321"), D("1.2345")),  # 0.670592745 USDT.
            (D("0.54321"), D("45678.9123")),  # About 24,813 USDT.
            (D("1.23457"), D("2345678.9123")),  # About 2.9 million USDT.
        )
        for price, qty in sizes:
            product = price * qty
            value = product.quantize(unit, rounding=ROUND_CEILING)
            # The fee rounded up to eight decimals, then the largest eight-decimal fee that
            # still passes, and one unit more.
            rounded = (value * rate).quantize(unit, rounding=ROUND_CEILING)
            largest = (value * rate + unit).quantize(unit, rounding=ROUND_DOWN)
            fill = Fill("1", EPOCH, price, qty, product, rounded, "USDT", False)
            with self.subTest(product=product):
                plan.check_fees((fill, replace(fill, fee=largest)))
                with self.assertRaisesRegex(TradingError, stop):
                    plan.check_fees((replace(fill, fee=largest + unit),))
                # MEXC and Biconomy hold a fill of any size to the exact ceiling.
                for venue in ("MEXC", "Biconomy"):
                    strict = replace(plan, venue=venue)
                    strict.check_fees((replace(fill, fee=product * rate),))
                    with self.assertRaisesRegex(TradingError, stop):
                        strict.check_fees((replace(fill, fee=product * rate + D("0.000000000001")),))
        # A rate one basis point higher is noticed however NonKYC rounds it.
        for price, qty in sizes[1:]:
            product = price * qty
            for rounding in (ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP):
                fee = (product * D("0.0021")).quantize(unit, rounding=rounding)
                higher = Fill("1", EPOCH, price, qty, product, fee, "USDT", False)
                with (
                    self.subTest(product=product, rounding=rounding),
                    self.assertRaisesRegex(TradingError, stop),
                ):
                    plan.check_fees((higher,))

    def charged_session(self, venue, fee):
        """A session whose one partial fill of 1 FIRO at 0.56 USDT is charged this fee."""
        client = self.clients[venue].return_value
        client.query.side_effect = lambda ticket: report(ticket, 1)
        client.cancel.side_effect = lambda ticket: report(ticket, 1, terminal=True)

        def charged(ticket, response):
            (fill,) = fills(ticket, response)
            return (replace(fill, fee=fee),)

        client.fills.side_effect = charged
        self.session(replace(MANUAL, venue=venue)).run()
        return client

    def test_a_nonkyc_session_goes_on_after_a_fee_that_is_only_rounded(self):
        # A ceiling of 0.2% allows a fee of 0.00112 USDT. This one is higher by exactly one
        # unit of NonKYC's eighth decimal.
        rounded = D("0.00112001")
        # MEXC holds the fee to the exact ceiling and ends the session at the first poll.
        with self.assertRaisesRegex(TradingError, "charged.*fee ceiling"):
            self.charged_session("MEXC", rounded)
        self.assertEqual(self.now, trading.INTERVAL)
        self.assertFalse(outstanding(self.profile))
        # NonKYC takes it for rounding. The session runs on until the order expires.
        self.now = 0
        client = self.charged_session("NonKYC", rounded)
        self.assertEqual(self.now, 60)
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertFalse(outstanding(self.profile))
        self.assertIn("fees 0.00112001 USDT", history(self.profile))

    def test_a_nonkyc_session_stops_after_a_fee_two_units_above_the_ceiling(self):
        with self.assertRaisesRegex(TradingError, "charged.*fee ceiling"):
            self.charged_session("NonKYC", D("0.00112002"))
        self.assertEqual(self.now, trading.INTERVAL)
        self.assertFalse(outstanding(self.profile))
        self.assertIn("fees 0.00112002 USDT", history(self.profile))

    def test_a_fee_above_the_ceiling_on_the_second_order_settled_together_stops_the_session(self):
        client = self.clients[RANGE.venue].return_value
        # One FIRO of each quote trades before the first status check. Both orders are
        # cancelled and settled together.
        client.query.side_effect = lambda ticket: report(ticket, 1)
        client.cancel.side_effect = lambda ticket: report(ticket, 1, terminal=True)

        def charged(ticket, response):
            (fill,) = fills(ticket, response)
            # Only the sale is charged above the ceiling of 0.2%, by two whole units.
            fee = fill.quote * D("0.002") + (D("0.00000002") if ticket.side == "sell" else 0)
            return (replace(fill, fee=fee),)

        client.fills.side_effect = charged
        with self.assertRaisesRegex(TradingError, "charged.*fee ceiling"):
            self.session(RANGE).run()
        self.assertEqual(client.submit.call_count, 2)
        self.assertEqual(client.cancel.call_count, 2)
        self.assertFalse(outstanding(self.profile))
        self.assertEqual(history(self.profile).count("1 fill, average"), 2)

    def test_manual_limit_is_reserved_before_submission_and_runs_once(self):
        def submit(ticket):
            self.assertEqual(outstanding(self.profile, self.entry.key), (ticket,))
            return report(ticket, 1)

        client = self.clients["MEXC"].return_value
        client.submit.side_effect = submit
        client.query.side_effect = lambda t: report(t, t.qty, terminal=True)
        session = self.session(MANUAL)
        session.run()
        ticket = client.submit.call_args.args[0]
        self.assertEqual(
            (ticket.side, ticket.qty, ticket.price, ticket.maker), ("buy", 5, MANUAL.limit, False)
        )
        client.validate.assert_called_once_with(ticket)
        client.cancel.assert_not_called()
        self.assertEqual(session.filled["buy"], 5)
        with self.assertRaises(TradingError):
            session.run()
        client.submit.assert_called_once()
        self.assertFalse(outstanding(self.profile))
        self.clients["NonKYC"].assert_not_called()

    def test_manual_order_expires_and_counts_the_last_partial_fill_only_once(self):
        factory = self.clients["NonKYC"]
        client = factory.return_value
        client.query.side_effect = lambda t: report(t, 1)
        client.cancel.side_effect = lambda t: report(t, 2, terminal=True)

        def executions(ticket, response):
            (first,) = fills(ticket, report(ticket, 1))
            if response.filled == 1:
                return (first,)
            return first, replace(first, trade_id="second")

        client.fills.side_effect = executions
        session = self.session(replace(MANUAL, venue="NonKYC", mode="Limit sell"))
        session.run()
        self.assertEqual(self.now, 60)
        self.assertTrue(session.is_set())
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertFalse(factory.call_args.args[1].is_set())
        self.assertEqual(session.filled, {"buy": 0, "sell": 2})
        self.assertFalse(outstanding(self.profile))

    def test_expiry_during_preflight_prevents_submission(self):
        def delayed():
            self.now += 61
            return BOOK

        client = self.clients["MEXC"].return_value
        client.preflight.side_effect = delayed
        self.session(MANUAL).run()
        client.submit.assert_not_called()
        self.assertFalse(outstanding(self.profile))

    def test_stop_during_reservation_records_unused_ticket_and_cancels_only_bid(self):
        def delayed(*args, **kwargs):
            reserve(*args, **kwargs)
            if args[1].side == "sell":
                self.stop.set()

        client = self.clients[RANGE.venue].return_value
        with patch.object(trading, "reserve", side_effect=delayed):
            self.session(RANGE).run()
        client.submit.assert_called_once()
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertIn("Not sent", history(self.profile))
        self.assertFalse(outstanding(self.profile))

    def test_release_only_proven_unsent_orders(self):
        client = self.clients["MEXC"].return_value
        client.submit.side_effect = TradingError("Expired")
        client.post_attempted = False
        with self.assertRaisesRegex(TradingError, "Expired"):
            self.session(MANUAL).run()
        self.assertFalse(outstanding(self.profile))
        client.cancel.assert_not_called()
        client.post_attempted = True
        client.cancel.side_effect = TimeoutError
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            self.session(MANUAL).run()
        self.assertEqual(outstanding(self.profile), (client.submit.call_args.args[0],))

    def test_stop_and_lost_ack_retry_the_cancellation_but_never_the_create(self):
        def stopped(ticket):
            self.stop.set()
            raise TimeoutError

        def cancel(ticket):
            # The first cancellation attempt is lost as well. Cleanup asks again.
            if client.cancel.call_count == 1:
                raise TimeoutError
            return report(ticket, 1, terminal=True)

        factory = self.clients["MEXC"]
        client = factory.return_value
        client.submit.side_effect = stopped
        client.cancel.side_effect = cancel
        session = self.session(MANUAL)
        with self.assertRaises(TimeoutError):
            session.run()
        client.submit.assert_called_once()
        self.assertEqual(client.cancel.call_args_list, [call(client.submit.call_args.args[0])] * 2)
        self.assertFalse(factory.call_args.args[1].is_set())
        self.assertEqual(session.filled["buy"], 1)
        self.assertFalse(outstanding(self.profile))

    def test_buyback_replaces_only_the_remaining_amount_after_cancellation(self):
        plan = Plan(
            "MEXC",
            "Buyback",
            D(10),
            1,
            D("0.2"),
            limit=D("0.56"),
            clip=D(6),
            participation=D(10),
            limits=LIMITS,
        )
        client = self.clients[plan.venue].return_value
        client.preflight.side_effect = [
            BOOK,
            replace(BOOK, total_firo=D(105), usdt=D("97.2505"), total_usdt=D("97.2505")),
        ]
        client.submit.side_effect = lambda t: (
            report(t, t.qty, terminal=True) if self.now else report(t, 2)
        )
        client.query.side_effect = lambda t: report(t, 3)
        client.cancel.side_effect = lambda t: report(t, 5, terminal=True)

        def executions(t, response):
            if t.qty != 6 or response.filled != 5:
                return fills(t, response)
            # The final two FIRO are a new execution after the observed partial.
            (first,) = fills(t, report(t, 3))
            (last,) = fills(t, report(t, 2))
            return first, replace(last, trade_id="late")

        client.fills.side_effect = executions
        session = self.session(plan)
        session.run()
        first, second = [c.args[0] for c in client.submit.call_args_list]
        self.assertEqual((first.qty, second.qty), (6, 5))
        self.assertTrue(first.maker and second.maker)
        self.assertNotEqual(first.client_id, second.client_id)
        client.cancel.assert_called_once_with(first)
        self.assertEqual(session.filled["buy"], plan.total)
        self.assertFalse(outstanding(self.profile))

    def test_liquidation_waits_for_a_valid_slice_and_leaves_subminimum_dust(self):
        plan = Plan(
            "NonKYC",
            "Liquidation",
            D(3),
            2,
            D("0.2"),
            limit=D("0.55"),
            clip=D(3),
            participation=D(10),
            limits=LIMITS,
        )
        client = self.clients[plan.venue].return_value
        client.submit.side_effect = lambda t: report(t, t.qty, terminal=True)
        client.preflight.side_effect = lambda: (
            replace(BOOK, total_firo=D("97.9"), firo=D("97.9"), total_usdt=D("101.15521"))
            if client.submit.called
            else BOOK
        )
        session = self.session(plan)
        session.run()
        client.submit.assert_called_once()
        ticket = client.submit.call_args.args[0]
        self.assertEqual((ticket.side, ticket.qty, ticket.maker), ("sell", D("2.1"), False))
        self.assertEqual(session.filled["sell"], ticket.qty)
        self.assertEqual(self.now, 120)
        self.assertFalse(outstanding(self.profile))

    def test_range_requotes_against_independent_fill_caps_then_stops(self):
        client = self.clients[RANGE.venue].return_value
        client.submit.side_effect = report
        client.query.side_effect = lambda t: report(t, 1)
        client.cancel.side_effect = lambda t: report(
            t, (3 if t.side == "buy" else 1) if self.now == 12 else t.qty, terminal=True
        )
        after = replace(BOOK, firo=D(102), total_firo=D(102), usdt=D("98.922"), total_usdt=D("98.922"))
        client.preflight.side_effect = [BOOK, BOOK, after, after]
        session = self.session(RANGE)
        session.run()
        bid, ask, next_bid, next_ask = tickets = [c.args[0] for c in client.submit.call_args_list]
        self.assertEqual([t.side for t in tickets], ["buy", "sell", "buy", "sell"])
        self.assertEqual([t.qty for t in tickets], [4, 4, 3, 4])
        self.assertEqual(len({t.client_id for t in tickets}), 4)
        self.assertLess(bid.price, ask.price)
        self.assertLess(next_bid.price, next_ask.price)
        self.assertEqual(
            client.preflight.call_args_list,
            [
                call(),
                call(allow=bid, bounds=(RANGE.lower, RANGE.upper)),
                call(),
                call(allow=next_bid, bounds=(RANGE.lower, RANGE.upper)),
            ],
        )
        self.assertEqual(session.filled, {"buy": 6, "sell": 5})
        self.assertFalse(outstanding(self.profile))

    def test_partial_fill_below_every_allowed_minimum_ends_after_cleanup(self):
        client = self.clients[RANGE.venue].return_value
        client.query.side_effect = lambda ticket: report(ticket, 4, terminal=True)
        session = self.session(replace(RANGE, total=D("4.99")))
        result = session.run()
        self.assertEqual(self.now, 12)
        self.assertEqual(session.filled["buy"], 4)
        self.assertEqual(client.submit.call_count, 2)
        self.assertFalse(outstanding(self.profile))
        self.assertIn("No allowed price", session.notify.call_args.args[0])
        self.assertIn("No allowed price", result)
        # The opposing ask needs space in the range. A 1.70 FIRO bid can
        # meet the notional at the ceiling but not at the highest valid bid.
        fills = {"buy": D("4.30"), "sell": D(0)}
        self.assertTrue(RANGE.exhausted(fills, BOOK.rules))
        self.assertFalse(RANGE.exhausted(dict(fills, buy=D("4.29")), BOOK.rules))
        self.assertFalse(RANGE.exhausted({"buy": D(0), "sell": D("4.30")}, BOOK.rules))
        skewed = replace(RANGE, target_firo=D(90), skew_bp=D(20))
        self.assertFalse(skewed.exhausted(fills, BOOK.rules))

    def test_uncapped_session_requotes_after_full_fills_until_daily_limit(self):
        plan = replace(RANGE, total=D(0), fixed_size=True, limits=replace(LIMITS, daily_usdt=D(10)))
        client = self.clients[plan.venue].return_value
        client.query.side_effect = client.cancel.side_effect = lambda t: report(t, t.qty, terminal=True)

        def preflight(**kwargs):
            cash = D(100) + D(".044") * (client.submit.call_count // 2)
            return replace(BOOK, usdt=cash, total_usdt=cash, bid_qty=D(1), ask_qty=D(1))

        client.preflight.side_effect = preflight
        session = self.session(plan)
        with self.assertRaisesRegex(TradingError, "Daily NonKYC"):
            session.run()
        self.assertEqual(session.filled, {"buy": 8, "sell": 8})
        self.assertEqual(client.submit.call_count, 4)
        self.assertFalse(outstanding(self.profile))

    def test_a_level_session_trades_its_round_trips_and_ends_with_nothing_unresolved(self):
        for name, trips in (("Cautious", 2), ("Balanced", 4), ("Active", 8)):
            with self.subTest(level=name):
                self.profile = Path(self.enterContext(TemporaryDirectory()))
                self.now = 0
                plan = trading.suggest("NonKYC", RANGE.mode, BOOK, level=name)
                client = self.clients["NonKYC"].return_value
                client.reset_mock()
                # Every order fills in full at its own price, as soon as it is looked up.
                client.query.side_effect = client.cancel.side_effect = lambda t: report(
                    t, t.qty, terminal=True
                )

                def preflight(client=client, **kwargs):
                    pairs = client.submit.call_args_list[: client.submit.call_count // 2 * 2]
                    cash = BOOK.usdt + sum(
                        t.price * t.qty * (1 if t.side == "sell" else -1) for (t,), _ in pairs
                    )
                    return replace(BOOK, usdt=cash, total_usdt=cash)

                client.preflight.side_effect = preflight
                session = self.session(plan)
                # The day's order value ends it: the resting pair and the level's round trips.
                with self.assertRaisesRegex(TradingError, "Daily NonKYC"):
                    session.run()
                sent = [c.args[0] for c in client.submit.call_args_list]
                self.assertEqual(len(sent), 2 * (1 + trips))
                self.assertEqual(
                    session.filled, {"buy": plan.clip * (1 + trips), "sell": plan.clip * (1 + trips)}
                )
                self.assertTrue(
                    all(t.qty == plan.clip and plan.lower <= t.price <= plan.upper for t in sent)
                )
                self.assertLessEqual(sum(t.price * t.qty for t in sent), plan.limits.daily_usdt)
                self.assertFalse(outstanding(self.profile))

    def test_uncapped_session_keeps_buying_when_a_fill_removes_the_sell(self):
        plan = replace(RANGE, total=D(0), fixed_size=True, target_firo=D(10), one_sided=True)
        client = self.clients[plan.venue].return_value
        before = replace(BOOK, firo=D(6), total_firo=D(6))
        cash = BOOK.usdt + D("2.4") * D(".5555")
        after = replace(BOOK, firo=D("3.6"), total_firo=D("3.6"), usdt=cash, total_usdt=cash)
        client.preflight.side_effect = [before, before, after]
        client.query.side_effect = lambda t: (
            report(t, t.qty, terminal=True) if t.side == "sell" else report(t)
        )

        def submit(ticket):
            if client.submit.call_count == 3:
                self.stop.set()
            return report(ticket)

        client.submit.side_effect = submit
        session = self.session(plan)
        session.run()
        self.assertEqual(session.filled, {"buy": 0, "sell": D("2.4")})
        orders = [(c.args[0].side, c.args[0].qty) for c in client.submit.call_args_list]
        self.assertEqual(orders, [("buy", 4), ("sell", D("2.4")), ("buy", 4)])
        self.assertFalse(outstanding(self.profile))

    def test_unlimited_preview_counts_existing_turnover_and_only_the_filled_leg(self):
        client = self.clients["MEXC"].return_value
        client.submit.side_effect = lambda t: report(t, t.qty, terminal=True)
        self.session(MANUAL).run()
        market = replace(BOOK, firo=D(105), total_firo=D(105), usdt=D("97.2"), total_usdt=D("97.2"))
        plan = replace(RANGE, venue="MEXC", total=D(0), limits=replace(LIMITS, daily_usdt=D("9.4")))
        text, _, risk = trading.preview_details(plan, market, self.profile)
        self.assertEqual(risk.used, D("2.8"))
        # Existing 2.8 plus the 4.4 next pair leaves 2.2 for a fill on either side.
        self.assertIn("After a full buy → next pair fits inventory and daily turnover", text)
        self.assertIn("After a full sell → next pair exceeds daily turnover", text)
        # The same remaining 6.6 USDT only covers 12 FIRO at the current bid.
        paced = replace(
            MANUAL, mode="Buyback", total=D(13), clip=D(3), participation=D(5), limits=plan.limits
        )
        text = trading.preview(paced, market, self.profile)
        self.assertIn("Review the 13 FIRO session cap", text)
        self.assertIn("up to 12 FIRO at 0.5499 USDT", text)

    def test_second_leg_rechecks_changed_depth_and_cleans_up_the_first(self):
        client = self.clients[RANGE.venue].return_value
        client.preflight.side_effect = [BOOK, replace(BOOK, ask_qty=D(1))]
        client.cancel.side_effect = lambda t: self.stop.set() or report(t, terminal=True)
        session = self.session(RANGE)
        session.run()
        session.notify.assert_any_call("The book changed before the ask. Canceling the bid.")
        client.submit.assert_called_once()
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertFalse(outstanding(self.profile))

    def test_range_stops_after_immediate_zero_fill_instead_of_selling_alone(self):
        client = self.clients[RANGE.venue].return_value
        client.submit.side_effect = lambda t: report(t, terminal=True)
        with self.assertRaisesRegex(TradingError, "closed early"):
            self.session(RANGE).run()
        client.submit.assert_called_once()
        self.assertEqual(client.submit.call_args.args[0].side, "buy")
        client.cancel.assert_not_called()
        self.assertFalse(outstanding(self.profile))

    def test_external_cancel_after_partial_fill_stops_requoting(self):
        client = self.clients[RANGE.venue].return_value
        client.query.side_effect = lambda t: report(t, 1, terminal=True)
        session = self.session(RANGE)
        with self.assertRaisesRegex(TradingError, "closed early"):
            session.run()
        self.assertEqual(client.submit.call_count, 2)
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertEqual(session.filled, {"buy": 1, "sell": 0})
        self.assertFalse(outstanding(self.profile))

    def test_range_rechecks_cover_for_more_than_the_first_clip(self):
        client = self.clients[RANGE.venue].return_value
        for market in (replace(BOOK, usdt=D(3)), replace(BOOK, firo=D(5))):
            with self.subTest(market=market):
                client.preflight.return_value = market
                with self.assertRaisesRegex(TradingError, "Insufficient"):
                    self.session(RANGE).run()
                client.submit.assert_not_called()
                self.assertFalse(outstanding(self.profile))

    def test_range_stops_if_remaining_cover_disappears_between_cycles(self):
        client = self.clients[RANGE.venue].return_value
        client.query.side_effect = lambda t: report(t, 1)
        client.preflight.side_effect = [BOOK, BOOK, replace(BOOK, firo=D(4), total_usdt=D("100.011"))]
        client.cancel.side_effect = lambda t: report(t, 1, terminal=True)
        session = self.session(RANGE)
        with self.assertRaisesRegex(TradingError, "Insufficient"):
            session.run()
        self.assertEqual(session.filled, {"buy": 1, "sell": 1})
        self.assertEqual(client.submit.call_count, 2)
        self.assertFalse(outstanding(self.profile))

    def test_midpoint_leaves_bracket_and_both_orders_are_cancelled(self):
        client = self.clients[RANGE.venue].return_value
        client.preflight.side_effect = [BOOK, BOOK, replace(BOOK, bid=D(".61"), ask=D(".62"))]
        with self.assertRaisesRegex(TradingError, "range"):
            self.session(RANGE).run()
        self.assertEqual(client.submit.call_count, 2)
        self.assertEqual(
            client.preflight.call_args,
            call(
                resting=tuple(c.args[0] for c in client.submit.call_args_list),
                bounds=(RANGE.lower, RANGE.upper),
            ),
        )
        self.assertEqual(client.cancel.call_args_list, client.submit.call_args_list)
        self.assertFalse(outstanding(self.profile))

    def test_second_leg_timeout_and_unknown_first_cancel_block_new_sessions(self):
        def submit(ticket):
            if ticket.side == "sell":
                raise TimeoutError
            return report(ticket)

        def cancel(ticket):
            if ticket.side == "buy":
                raise TimeoutError
            return report(ticket, terminal=True)

        client = self.clients[RANGE.venue].return_value
        client.submit.side_effect = submit
        client.cancel.side_effect = cancel
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            self.session(RANGE).run()
        self.assertEqual(client.submit.call_count, 2)
        cancels = client.cancel.call_args_list
        self.assertEqual(cancels[:2], client.submit.call_args_list)
        # Only the unconfirmed bid is asked again, for the whole retry window.
        self.assertEqual(cancels[2:], cancels[:1] * 8)
        bid = client.submit.call_args_list[0].args[0]
        self.assertEqual(outstanding(self.profile), (bid,))
        with self.assertRaises(TradingError):
            self.session(MANUAL).run()
        self.clients["MEXC"].assert_not_called()
        with self.assertRaises(TradingError):
            resolve(self.profile, self.entry, RANGE.venue, cancel=False)
        self.assertEqual(outstanding(self.profile), (bid,))
        client.cancel.side_effect = lambda t: report(t, terminal=True)
        resolve(self.profile, self.entry, RANGE.venue, cancel=True)
        self.assertFalse(outstanding(self.profile))
