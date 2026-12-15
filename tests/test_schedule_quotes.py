"""Maker-only scheduling, with released quantity and fee-inclusive cash limits."""

from dataclasses import asdict, replace
from decimal import Decimal as D
from unittest import TestCase

from firomm.model import Book, Quote, preset
from firomm.risk import Fee, Ledger
from firomm.strategy import scheduled_plan

BUY = preset("Buyback")
SELL = replace(preset("Liquidation"), basis=D(".50"))


def market(bid=".5499", ask=".5501"):
    return {v: Book(v, ((D(bid), D(500)),), ((D(ask), D(500)),), 0) for v in ("MEXC", "Biconomy")}


def wallet(config):
    ledger = Ledger(config.budget - config.inventory * D(".55"))
    if config.inventory:
        ledger.deposit("start", config.inventory, config.basis, 0)
    return ledger


def plan(c, *, ledger=None, books=None, now=0, caution=False, typical=None, due=None, remaining=None):
    return scheduled_plan(
        c,
        ledger or wallet(c),
        books or market(),
        now,
        caution,
        typical,
        c.schedule_amount if due is None else due,
        remaining=remaining,
    )


class ScheduledQuoteTests(TestCase):
    def quote(self, config, **kwargs):
        quotes, reasons = plan(config, **kwargs)
        self.assertEqual(reasons, ())
        self.assertEqual(len(quotes), 1)
        self.assertEqual((quotes[0].kind, quotes[0].strategy), ("maker", "schedule"))
        return quotes[0]

    def blocked(self, config, text, **kwargs):
        quotes, reasons = plan(config, **kwargs)
        self.assertFalse(quotes)
        self.assertIn(text, reasons[0])

    def test_join_a_one_tick_spread_or_improve_by_only_one_tick(self):
        for bid, ask, expected_buy, expected_sell in (
            (".5499", ".5500", ".5499", ".5500"),
            (".5499", ".5501", ".5500", ".5500"),
            (".5490", ".5510", ".5491", ".5509"),
        ):
            books = market(bid, ask)
            buy, sell = (self.quote(c, books=books) for c in (BUY, SELL))
            self.assertEqual((buy.side, buy.price), ("buy", D(expected_buy)))
            self.assertEqual((sell.side, sell.price), ("sell", D(expected_sell)))
            self.assertLess(buy.price, D(ask))
            self.assertGreater(sell.price, D(bid))

    def test_bracket_does_not_force_more_than_one_tick_of_improvement(self):
        for config, books, price in (
            (BUY, market(".4948", ".4953"), "0.4949"),
            (SELL, market(".6047", ".6052"), "0.6051"),
        ):
            quotes, reasons = plan(config, books=books)
            self.assertFalse(quotes)
            self.assertIn(price, reasons[0])
            self.assertIn("at most one tick", reasons[0])

    def test_operator_prices_round_toward_stricter_limits(self):
        buy = self.quote(replace(BUY, price_limit=D(".53678")))
        sell = self.quote(replace(SELL, price_limit=D(".56321")))
        self.assertEqual((buy.price, sell.price), (D(".5367"), D(".5633")))
        self.blocked(replace(SELL, price_limit=D(".7")), "outside")
        self.blocked(replace(BUY, upper=D(".551")), "needs a sale")

    def test_selected_venue_controls_improvement_and_amount_increment(self):
        books = market()
        books["NonKYC"] = replace(books["MEXC"], venue="NonKYC")
        sell = self.quote(replace(SELL, venue="NonKYC"), books=books, due=D("3.45678"))
        self.assertEqual((sell.price, sell.qty), (D(".55009"), D("3.4567")))
        buy = self.quote(replace(BUY, venue="NonKYC"), books=books)
        self.assertEqual(buy.price, D(".54991"))

    def test_sale_never_waives_protected_floor_or_uses_unknown_basis(self):
        c = preset("Liquidation")
        q = self.quote(c, due=D("3.459"))
        self.assertEqual((q.qty, q.price), (D("3.45"), D(".5512")))
        self.assertGreaterEqual(q.price * (1 - c.fee), c.basis)
        self.blocked(replace(c, basis=None), "known-basis")
        self.blocked(replace(c, basis=D(".61")), "Lot floor")
        mixed = Ledger(D(900))
        mixed.deposit("cheap", D(2), D(".52"), 0)
        mixed.deposit("protected", D(6), D(".56"), 0)
        q = self.quote(c, ledger=mixed, due=D(5))
        self.assertEqual((q.qty, q.price), (5, D(".5612")))

    def test_buyback_fee_is_inside_both_release_and_order_budgets(self):
        amount = D("2.2044")  # 4 FIRO at 0.55 with 0.20% fees.
        q = self.quote(BUY, due=amount)
        self.assertEqual(q.qty, 4)
        self.assertEqual(Fee(BUY.fee).flows(True, q.qty, q.price)[1], amount)
        self.assertEqual(self.quote(BUY, due=amount - D(".00000001")).qty, D("3.99"))
        self.assertEqual(self.quote(replace(BUY, order_value=amount)).qty, 4)
        self.assertEqual(self.quote(replace(BUY, buy_budget=amount)).qty, 4)
        self.assertEqual(self.quote(replace(BUY, high=D(1)), ledger=Ledger(amount)).qty, 4)
        self.assertEqual(self.quote(replace(BUY, max_qty=D("3.41"))).qty, D("3.41"))

    def test_one_reference_and_caution_each_halve_the_order_budget(self):
        single = {"MEXC": market()["MEXC"]}
        self.blocked(BUY, "opt-in", books=single)
        c = replace(BUY, single=True)
        self.assertEqual(self.quote(c).qty, D("9.07"))
        self.assertEqual(self.quote(c, books=single).qty, D("4.53"))
        self.assertEqual(self.quote(c, caution=True).qty, D("4.53"))
        self.assertEqual(self.quote(c, books=single, caution=True).qty, D("2.26"))

    def test_participation_uses_the_smaller_same_side_depth_inside_one_percent(self):
        books = market()
        books["MEXC"] = replace(
            books["MEXC"], bids=((D(".5499"), D(50)), (D(".50"), D(500))), asks=((D(".5501"), D(180)),)
        )
        typical = D(120), D(60)
        self.assertEqual(self.quote(BUY, books=books, typical=typical).qty, D("2.50"))
        self.assertEqual(self.quote(SELL, books=books, typical=typical).qty, 3)
        remaining = {"MEXC": replace(books["MEXC"], asks=((D(".5501"), D(40)),))}
        self.assertEqual(self.quote(SELL, books=books, typical=typical, remaining=remaining).qty, 2)
        self.blocked(BUY, "minimum", typical=(D(36), D(500)))
        self.blocked(replace(BUY, participation=D(".101")), "10%")

    def test_preview_preserves_locks_and_counts_manual_orders_in_gross_limit(self):
        ledger = wallet(BUY)
        books = market()
        manual = Quote("MEXC", "buy", D(".54"), D(30), strategy="manual")
        ledger.reserve("manual", manual, BUY, books["MEXC"], 0)
        before = asdict(ledger)
        q = self.quote(BUY, ledger=ledger, books=books)
        self.assertEqual(asdict(ledger), before)
        self.assertEqual(q.qty, D("6.90"))
        self.assertLessEqual(q.qty * q.price + manual.qty * manual.price, BUY.budget * D(".02"))
        ledger.reserve("pending", q, BUY, books["MEXC"], 0)
        self.blocked(BUY, "settle", ledger=ledger, books=books)

    def test_shared_reservation_blocks_self_cross_and_inventory_weight_breach(self):
        ledger = wallet(BUY)
        ledger.deposit("inventory", D(10), D(".49"), 0)
        manual = Quote("MEXC", "sell", D(".55"), D(3), strategy="manual")
        ledger.reserve("manual", manual, BUY, market()["MEXC"], 0)
        self.blocked(BUY, "Self-cross", ledger=ledger)
        self.blocked(replace(SELL, low=D(".079"), inventory=D(150)), "exposure")

    def test_bad_input_or_no_release_cannot_generate_a_quote(self):
        for config in (BUY, SELL):
            self.blocked(config, "due", due=D(0))
            self.blocked(config, "due", due=D("NaN"))
            self.blocked(config, "stale", now=2001)
            self.blocked(config, "crossed", books=market(".55", ".55"))
            self.blocked(config, "exhausted", remaining={})
            self.blocked(replace(config, ordinary=True), "maker-only")
            self.blocked(replace(config, exit_confirmed=True), "loss exits")
