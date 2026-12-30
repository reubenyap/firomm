"""Ledger and reservation invariants, independent of event timing."""

from dataclasses import asdict, replace
from decimal import Decimal as D
from decimal import getcontext, localcontext
from unittest import TestCase

from firomm.account import Account
from firomm.broker import Broker, Latency
from firomm.model import Book, Config, Quote
from firomm.risk import Fee, Ledger, check_book, sweep
from firomm.store import dumps, loads

BOOK = Book("MEXC", ((D(".5499"), D(500)),), ((D(".5501"), D(500)),), 0)
BUY = Quote("MEXC", "buy", D(".55"), D(10))
SELL = Quote("MEXC", "sell", D(".555"), D(10))
CONFIG = Config(low=D(0))


def portfolio():
    account = Ledger(D(900))
    account.deposit("start", D(180), D(".55"), 0)
    return account


class CostTests(TestCase):
    def test_taker_sale_cannot_use_the_same_bid_to_meet_the_inventory_floor(self):
        thin = replace(BOOK, bids=((D(".5499"), D(100)), (D(".10"), D(200))))
        cfg = replace(
            CONFIG,
            template="Protected range",
            low=D(".03"),
            inventory=D(180),
            exit_confirmed=True,
            exit_price=D(".54"),
            exit_qty=D(100),
            exit_loss=D(2),
        )
        cfg.validate(thin.mid)
        order = replace(SELL, price=D(".54"), qty=D(100), kind="ioc", strategy="exit")
        ledger = portfolio()
        with self.assertRaisesRegex(ValueError, "cut exposure"):
            ledger.reserve("S", order, cfg, thin, 0)
        self.assertFalse(ledger.reserves)
        broker = Broker(Latency(), lambda *_: None)
        ledgers = {BOOK.venue: ledger}
        submitted = broker.submit([order], cfg, ledgers, {BOOK.venue: BOOK}, 0)
        self.assertEqual(len(submitted), 1)
        broker.settle(150, {thin.venue: replace(thin, at=150)}, ledgers, cfg)
        self.assertEqual(submitted[0].state, "rejected")
        self.assertFalse(ledger.reserves)
        self.assertEqual(ledger.firo, D(180))

    def test_high_precision_fee_settles_the_exact_lock_across_partial_fills(self):
        precision = getcontext().prec
        cfg = replace(CONFIG, fee=D("0.004121936455607949858995"))
        cfg.validate(BOOK.mid)
        quote = replace(BUY, price=D(".5445"), qty=D("9.18"))
        ledger = Ledger(D(1000))
        ledger.reserve("B", quote, cfg, BOOK, 0)
        locked = ledger.reserves["B"].cash
        initial_free = ledger.free_cash
        ledger.fill("B", "first", D("4.82"), quote.price, 1)
        self.assertEqual(ledger.free_cash, initial_free)
        ledger = Ledger.from_dict(loads(dumps(ledger)))
        ledger.fill("B", "last", D("4.36"), quote.price, 2)
        self.assertEqual(getcontext().prec, precision)
        with localcontext(prec=100):
            self.assertEqual(locked, quote.price * quote.qty * (1 + cfg.fee))
            self.assertEqual(ledger.cash, D(1000) - locked)
            self.assertEqual(ledger.fees["USDT"], quote.price * quote.qty * cfg.fee)
        self.assertFalse(ledger.reserves)

    def test_taker_sales_consume_mark_depth_but_leave_the_benchmark_untouched(self):
        book = replace(BOOK, bids=((D(".5499"), D(100)), (D(".10"), D(200))))
        books = {book.venue: book}
        broker = Broker(Latency(), lambda *_: None)
        cfg = replace(
            CONFIG,
            inventory=D(180),
            exit_confirmed=True,
            exit_price=D(".54"),
            exit_qty=D(100),
            exit_loss=D(2),
        )
        account = Account.setup(cfg, books, 0)
        initial = account.equity
        order = replace(SELL, price=D(".54"), qty=D(100), kind="ioc", strategy="exit")
        broker.submit([order], cfg, account.ledgers, books, 0)
        broker.settle(150, books, account.ledgers, cfg)
        executable = broker.remaining(book)
        self.assertEqual(executable.bids, book.bids[1:])
        self.assertTrue(account.mark(books, cfg, 150, {book.venue: executable}))
        self.assertEqual((account.equity, account.benchmark, account.peak), (initial,) * 3)
        following = replace(executable, at=1000, seq=1)
        self.assertTrue(account.mark({book.venue: following}, cfg, 1000))
        self.assertFalse(account.latch)
        self.assertEqual(account.drawdown, 0)
        self.assertEqual(broker.remaining(replace(book, seq=1)).bids, book.bids)

    def test_exact_lot_and_no_double_count(self):
        ledger = Ledger(D(1000))
        ledger.reserve("B", BUY, CONFIG, BOOK, 0)
        self.assertEqual(ledger.free_cash, D("994.489"))
        self.assertTrue(ledger.fill("B", "1", D(10), D(".55"), 1))
        self.assertFalse(ledger.fill("B", "1", D(10), D(".55"), 1))
        self.assertEqual(ledger.spent, D("5.5110"))
        self.assertEqual(ledger.lots[0].cost, D(".5511"))
        self.assertEqual(next(ledger.floors(CONFIG, Fee(CONFIG.fee), "MEXC"))[0], D(".5550"))
        with self.assertRaisesRegex(ValueError, "outside"):
            ledger.reserve("S", SELL, replace(CONFIG, upper=D(".554")), BOOK, 0)
        with self.assertRaisesRegex(ValueError, "floor"):
            ledger.reserve("S", replace(SELL, price=D(".5549")), CONFIG, BOOK, 0)
        before = ledger.mark(BOOK, CONFIG.fee)
        ledger.reserve("S", SELL, CONFIG, BOOK, 0)
        self.assertEqual(ledger.free_firo, 0)
        self.assertEqual(ledger.mark(BOOK, CONFIG.fee), before)
        ledger.fill("S", "2", D(10), D(".555"), 2)
        self.assertEqual((ledger.realized, ledger.cash), (D(".0279"), D("1000.0279")))
        self.assertEqual(ledger.fees["USDT"], D(".0221"))
        self.assertEqual(ledger.spent, 0)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            ledger.reserve("B", BUY, CONFIG, BOOK, 0)

    def test_mixed_lots_and_partial_restore(self):
        ledger = Ledger(D(900))
        ledger.deposit("unknown", D(50), None, 0)
        ledger.deposit("z", D(5), D(".5"), 1)
        ledger.deposit("a", D(5), D(".59"), 2)
        with self.assertRaisesRegex(ValueError, "eligible"):
            ledger.reserve("S", SELL, CONFIG, BOOK, 0)
        ledger.reserve("S", replace(SELL, price=D(".60")), CONFIG, BOOK, 0)
        data = asdict(ledger)
        data["reserves"]["S"]["lots"] = {"a": D(5), "z": D(5)}
        recovered = Ledger.from_dict(data)
        for l in (ledger, recovered):
            l.fill("S", "trade1", D(".01"), D(".60"), 3)
            self.assertEqual(l.lots[1].qty, D("4.99"))
            self.assertEqual(l.free_firo, 50)
            l.fill("S", "trade2", D("9.99"), D(".60"), 4)
            self.assertEqual(l.firo, 50)
            with self.assertRaisesRegex(ValueError, "known basis"):
                l.reserve("S2", SELL, CONFIG, BOOK, 0)
        self.assertEqual(ledger, recovered)

    def test_base_fee_changes_net_acquisition_and_locks(self):
        ledger = Ledger(D(1000))
        fee = Fee(D(".002"), "FIRO")
        ledger.reserve("B", BUY, CONFIG, BOOK, 0, fee)
        ledger.fill("B", "one", D(10), D(".55"), 0)
        self.assertEqual(ledger.firo, D("9.98"))
        self.assertEqual(ledger.lots[0].cost * ledger.lots[0].qty, D("5.5"))
        floor = next(ledger.floors(CONFIG, fee, "MEXC"))[0]
        self.assertGreaterEqual(floor, ledger.lots[0].cost * D("1.005") * D("1.002"))
        with self.assertRaisesRegex(ValueError, "eligible"):
            ledger.reserve("S", replace(SELL, price=floor, qty=D("9.98")), CONFIG, BOOK, 0, fee)
        ledger.reserve("S", replace(SELL, price=floor, qty=D("9.96")), CONFIG, BOOK, 0, fee)
        self.assertEqual(ledger.free_firo, D("9.98") - D("9.96") * D("1.002"))
        ledger.fill("S", "two", D("9.96"), floor, 0)
        self.assertEqual(ledger.fees, {"FIRO": D(".03992")})
        self.assertGreater(ledger.realized, 0)

    def test_third_token_and_rounded_partials(self):
        ledger = Ledger(D(1000))
        fee = Fee(D(".002"), "TOKEN", D(".000001"), D(2))
        ledger.reserve("B", BUY, CONFIG, BOOK, 0, fee)
        locked = ledger.reserves["B"].cash
        ledger.fill("B", "tiny", D(".01"), D(".55"), 1)
        self.assertEqual(ledger.fees["TOKEN"], D(".000006"))
        self.assertEqual(ledger.lots[0].cost, D(".5512"))
        ledger.fill("B", "rest", D("9.99"), D(".55"), 2)
        self.assertLessEqual(ledger.spent, locked)
        floor = max(p for p, _, _ in ledger.floors(CONFIG, fee, "MEXC"))
        net = fee.flows(False, D(".01"), floor)[1]
        self.assertGreaterEqual(net, ledger.lots[0].cost * D(".01") * D("1.005"))
        ledger.reserve("S", replace(SELL, price=floor), CONFIG, BOOK, 0, fee)
        ledger.fill("S", "exit", D(10), floor, 3)
        self.assertGreaterEqual(ledger.realized, D("5.5") * D(".005"))

    def test_unknown_fee_or_invalid_basis(self):
        for args in ((None,), (D("NaN"),), (D(1),), (D(0), ""), (D(".02"), "ETH")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                Fee(*args)
        with self.assertRaises(ValueError):
            Ledger(D(50)).deposit("x", D(1), D(0), 1)
        with self.assertRaises(ValueError):
            Fee(D(".002")).floor(D(1), D(-1), D(".01"), D(1))


class GateTests(TestCase):
    def test_off_step_partial_does_not_spend_lots_or_discard_later_valid_fill(self):
        ledger = portfolio()
        fee = Fee(D(".002"), "USDT", D(".000001"))
        ledger.reserve("S", SELL, CONFIG, BOOK, 0, fee)
        before = asdict(ledger)
        for qty, price in ((D(".00001"), SELL.price), (D(".01"), D(".55501"))):
            with self.assertRaisesRegex(ValueError, "step"):
                ledger.fill("S", "trade", qty, price, 1)
            self.assertEqual(asdict(ledger), before)
        self.assertTrue(ledger.fill("S", "trade", D(".01"), SELL.price, 2))
        self.assertGreater(ledger.realized, 0)

    def test_missing_second_book_or_balance_rolls_back_first_leg(self):
        for missing in ("book", "balance", "unknown"):
            broker = Broker(Latency(), lambda *_: None)
            ledgers, books = {"MEXC": portfolio()}, {"MEXC": BOOK}
            venue = "Unknown" if missing == "unknown" else "NonKYC"
            if missing != "book":
                books[venue] = replace(BOOK, venue=venue)
            if missing != "balance":
                ledgers[venue] = portfolio()
            pair = (BUY, replace(SELL, venue=venue))
            self.assertFalse(broker.submit(pair, CONFIG, ledgers, books, 0))
            self.assertFalse(broker.orders)
            self.assertFalse(any(l.reserves for l in ledgers.values()))
            self.assertEqual(ledgers["MEXC"].free_cash, D(900))

    def test_invalid_or_crossed_book(self):
        for bad in (
            replace(BOOK, bids=()),
            replace(BOOK, healthy=False),
            replace(BOOK, at=-2001),
            replace(BOOK, asks=BOOK.bids),
            replace(BOOK, bids=BOOK.bids * 2),
            replace(BOOK, bids=((D("NaN"), D(20)),)),
        ):
            with self.subTest(book=bad), self.assertRaises(ValueError):
                check_book(bad, 0)
        check_book(BOOK, 2000)

    def test_rejections_do_not_mutate_and_exact_minimum_passes(self):
        ledger = portfolio()
        before = asdict(ledger)
        for field, value in (
            ("price", D("NaN")),
            ("price", D("Infinity")),
            ("qty", D(-1)),
            ("price", D(".5501")),
            ("price", D(".54991")),
            ("qty", D("1.999")),
            ("qty", D("1.8")),
            ("price", D(".4900")),
            ("kind", "market"),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                ledger.reserve("B", replace(BUY, **{field: value}), CONFIG, BOOK, 0)
            self.assertEqual(before, asdict(ledger))
        ledger.reserve("B", replace(BUY, qty=D(2), price=D(".5")), CONFIG, BOOK, 0)
        self.assertEqual(ledger.free_cash, D("898.998"))

    def test_all_bids_pending_manual_and_self_cross(self):
        ledger = portfolio()
        ledger.reserve("B", replace(BUY, strategy="manual"), CONFIG, BOOK, 0)
        add = replace(BUY, price=D(".54"))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            ledger.reserve("B2", BUY, CONFIG, BOOK, 0)
        with self.assertRaisesRegex(ValueError, "Self-cross"):
            ledger.reserve(
                "S", replace(SELL, price=D(".55"), kind="ioc", strategy="cross"), CONFIG, BOOK, 0
            )
        for config, message in (
            (replace(CONFIG, max_qty=D(199)), "All bids yield"),
            (replace(CONFIG, high=D(".107")), "exposure"),
            (replace(CONFIG, buy_budget=D(10)), "Acquisition"),
            (replace(CONFIG, budget=D(500)), "Open value"),
        ):
            with self.subTest(config=config), self.assertRaisesRegex(ValueError, message):
                ledger.reserve("B2", add, config, BOOK, 0)
        ledger.reserve("B2", add, CONFIG, BOOK, 0)
        ledger.fill("B2", "2", D(10), D(".54"), 10)
        ledger.fill("B", "1", D(10), D(".55"), 11)
        self.assertEqual(ledger.firo, D(200))
        self.assertEqual(ledger.spent, D("10.9218"))
        self.assertEqual(ledger.cash, ledger.free_cash)
        with self.assertRaisesRegex(ValueError, "Acquisition"):
            ledger.reserve(
                "B3", replace(BUY, price=D(".50")), replace(CONFIG, buy_budget=D(15)), BOOK, 0
            )

    def test_funds_floor_fit_ask_bounds_and_unpriced_depth(self):
        with self.assertRaisesRegex(ValueError, "only"):
            Ledger(D("5.50")).reserve("B", BUY, CONFIG, BOOK, 0)
        with self.assertRaisesRegex(ValueError, "needs a sale"):
            portfolio().reserve("B", BUY, replace(CONFIG, upper=D(".554")), BOOK, 0)
        ledger = portfolio()
        shallow = replace(BOOK, bids=((D(".5499"), D(179)),))
        self.assertEqual(ledger.mark(shallow, CONFIG.fee)[1], 1)
        with self.assertRaisesRegex(ValueError, "Cannot price"):
            ledger.reserve("B", BUY, CONFIG, shallow, 0)
        cfg = replace(CONFIG, low=D(".09"))
        ledger.reserve("S", SELL, cfg, BOOK, 0)
        with self.assertRaisesRegex(ValueError, "All asks"):
            ledger.reserve("S2", replace(SELL, price=D(".556")), cfg, BOOK, 0)

    def test_recheck_both_sides_after_mark_changes(self):
        ledger = portfolio()
        cfg = replace(CONFIG, low=D(".093"), high=D(".105"))
        ledger.reserve("B", BUY, cfg, BOOK, 0)
        ledger.reserve("S", SELL, cfg, BOOK, 0)
        ledger.fill("B", "partial", D(".01"), BUY.price, 1)
        self.assertFalse(ledger.exposure_breaches(cfg, BOOK))
        higher = replace(BOOK, bids=((D(".56"), D(500)),), asks=((D(".561"), D(500)),))
        lower = replace(BOOK, bids=((D(".54"), D(500)),))
        self.assertEqual(list(ledger.exposure_breaches(cfg, higher)), ["buy"])
        self.assertEqual(list(ledger.exposure_breaches(cfg, lower)), ["sell"])
        self.assertEqual(len(ledger.reserves), 2)

    def test_mixed_fee_locks_stress_exposure_at_admission_and_recheck(self):
        expensive = replace(SELL, price=D(".598")), Fee(D(".04"))
        ordinary = replace(SELL, price=D(".587"), qty=D(4)), Fee(CONFIG.fee)
        for first, second in ((expensive, ordinary), (ordinary, expensive)):
            ledger = portfolio()
            cfg = replace(CONFIG, low=D(".089"))
            ledger.reserve("S", first[0], cfg, BOOK, 0, first[1])
            with self.assertRaisesRegex(ValueError, "All asks"):
                ledger.reserve("S2", second[0], cfg, BOOK, 0, second[1])
            self.assertNotIn("S2", ledger.reserves)
            cfg = replace(cfg, low=D(".087"))
            ledger.reserve("S2", second[0], cfg, BOOK, 0, second[1])
            self.assertFalse(ledger.exposure_breaches(cfg, BOOK))
            lower = replace(BOOK, bids=((D(".54"), D(500)),))
            self.assertIn("sell", ledger.exposure_breaches(cfg, lower))

    def test_sale_does_not_clear_review_hold(self):
        ledger = portfolio()
        config = replace(CONFIG, template="Two-sided range")
        ledger.reserve("B", BUY, config, BOOK, 0)
        for i in range(3):
            ledger.fill("B", str(i), D(3), D(".55"), i)
        ledger.release("B")
        ledger.reserve("S", SELL, config, BOOK, 0)
        ledger.fill("S", "sell", D(10), D(".555"), 4)
        with self.assertRaisesRegex(ValueError, "Review"):
            ledger.reserve("B2", BUY, config, BOOK, 0)

    def test_confirmed_loss_sale_is_bounded_cumulatively(self):
        ledger = portfolio()
        q = replace(SELL, strategy="exit", kind="ioc", price=D(".54"))
        cfg = replace(
            CONFIG, exit_confirmed=True, exit_price=D(".54"), exit_qty=D(12), exit_loss=D(".12")
        )
        for bad in (
            replace(cfg, exit_confirmed=False),
            replace(cfg, exit_qty=D(9)),
            replace(cfg, exit_loss=D(".10")),
            replace(cfg, exit_price=D(".541")),
        ):
            with self.assertRaises(ValueError):
                ledger.reserve("E", q, bad, BOOK, 0)
        ledger.reserve("E", q, cfg, BOOK, 0)
        ledger.fill("E", "first", D(10), D(".54"), 1)
        self.assertEqual(ledger.exit_loss, D(".1108"))
        with self.assertRaisesRegex(ValueError, "Loss"):
            ledger.reserve("E2", replace(q, qty=D(2)), cfg, BOOK, 0)
        with self.assertRaisesRegex(ValueError, "eligible"):
            ledger.reserve("S", replace(q, strategy="cross"), cfg, BOOK, 0)

    def test_hedge_cannot_spend_other_inventory_or_mask_a_residual_loss(self):
        ledger = Ledger(D(900))
        ledger.deposit("cheap", D(180), D(".30"), 0)
        broker = Broker(Latency(), lambda *_: None)
        ledgers, books = {"MEXC": ledger}, {"MEXC": BOOK}
        buy = replace(BUY, price=D(".5501"), kind="ioc", strategy="cross")
        (order,) = broker.submit([buy], CONFIG, ledgers, books, 0)
        broker.settle(150, books, ledgers)
        hedge = replace(SELL, price=D(".54"), qty=D(4), kind="ioc", strategy="hedge")
        cfg = replace(
            CONFIG, exit_confirmed=True, exit_price=D(".54"), exit_qty=D(4), exit_loss=D(".05")
        )
        for wrong_id in (None, "other"):
            self.assertFalse(broker.submit([hedge], cfg, ledgers, books, 150, hedge_order_id=wrong_id))
        tight = replace(cfg, exit_loss=D(".04"))
        self.assertFalse(broker.submit([hedge], tight, ledgers, books, 150, hedge_order_id=order.id))
        (sell,) = broker.submit([hedge], cfg, ledgers, books, 150, hedge_order_id=order.id)
        self.assertEqual(ledger.reserves[sell.id].lots, {f"buy/{order.id}.1": D(4)})
        broker.settle(300, books, ledgers)
        self.assertEqual([lot.qty for lot in ledger.lots], [D(180), D(6)])
        self.assertEqual(ledger.realized, D("-.0096"))

    def test_simultaneous_limits_share_arrival_size(self):
        broker = Broker(Latency(), lambda *_: None)
        ledgers, books = {"MEXC": portfolio()}, {"MEXC": BOOK}
        config = replace(CONFIG, ordinary=True)
        for limit in (".5445", ".5431"):
            q = replace(BUY, price=D(limit), qty=D(9), kind="limit")
            broker.submit([q], config, ledgers, books, 0)
        books["MEXC"] = replace(BOOK, at=100, bids=((D(".5429"), D(500)),), asks=((D(".543"), D(10)),))
        broker.settle(150, books, ledgers)
        self.assertEqual([f["qty"] for f in broker.executions], [D(9), D(1)])
        self.assertEqual(broker.active[0].state, "partially filled")
        self.assertEqual(ledgers["MEXC"].reserves[broker.active[0].id].remaining, D(8))

    def test_fok_checks_recovered_depth_and_ioc_uses_only_remainder(self):
        broker = Broker(Latency(), lambda *_: None)
        ledgers, books = {"MEXC": portfolio()}, {"MEXC": BOOK}
        initial = replace(BUY, price=D(".551"), qty=D(6), kind="ioc", strategy="cross")
        books["MEXC"] = replace(BOOK, asks=((D(".5501"), D(10)),))
        broker.submit([initial], CONFIG, ledgers, books, 0)
        broker.settle(150, books, ledgers)
        state = {k: getattr(broker, k) for k in ("orders", "executions", "serial", "consumed")}
        broker = Broker(Latency(), lambda *_: None)
        broker.restore(loads(dumps(state)))
        fok = replace(initial, kind="fok")
        for i, (quote, expected, status) in enumerate(
            ((fok, 0, "rejected"), (initial, 4, "canceled"), (fok, 6, "filled")), start=1
        ):
            if i == 3:
                books["MEXC"] = replace(books["MEXC"], seq=1)
            (order,) = broker.submit([quote], CONFIG, ledgers, books, i * 150)
            broker.settle((i + 1) * 150, books, ledgers)
            self.assertEqual((order.done, order.state), (expected, status))

    def test_depth_example(self):
        levels = [
            (D(p), D(q))
            for p, q in [
                (".55185", "2.0674"),
                (".55069", "2.0756"),
                (".54929", "2.0985"),
                (".54790", "2.0914"),
                (".54681", "2.0977"),
            ]
        ]
        value, _, missing = sweep(levels, D(10))
        self.assertEqual(value, D("5.49405693"))
        self.assertEqual(missing, 0)
        self.assertEqual(sweep(levels, D(11))[2], D("0.5694"))
