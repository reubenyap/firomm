"""Format immutable desk snapshots and a narrow, redacted CSV."""

import csv
from datetime import UTC, datetime
from decimal import Decimal as D

from .model import LIVE_VENUES, VENUES, Table, View
from .risk import Fee, depth
from .store import HISTORY_LIMIT
from .strategy import compare_prices, reference
from .venues import CAPABILITIES, local_path


def utc(at):
    return datetime.fromtimestamp(at / 1000, UTC).strftime("%H:%M:%S") if at is not None else "None"


def preview(e):
    c = e.config
    source = f"Live {c.venue} / PAPER" if c.live else "REPLAY" if c.replay else "PAPER"
    total = D(0)
    for v, l in e.ledgers.items():
        bids = [q for q in e.candidates if q.venue == v and q.side == "buy"]
        cash = l.cash - sum(q.qty * q.price * (1 + c.fee) for q in bids)
        qty = l.firo + sum(q.qty for q in bids)
        value, short = l.mark(e.books[v], c.fee, qty)
        if short:
            raise ValueError(f"Cannot stress {short} unpriced FIRO.")
        total += cash + value * D(".70")
    orders = [
        f"{q.venue}   {q.kind.upper()}   {q.side.upper()}   {q.qty} FIRO at {q.price} USDT"
        for q in e.candidates
    ]
    if c.scheduled:
        buy = c.template == "Buyback"
        unit = "USDT including fees" if buy else "FIRO"
        limit = c.price_limit or (c.upper if buy else c.lower)
        _, single = reference(c, e.books, e.now)
        cap = c.order_cap(single=single, caution=e.caution)
        details = [
            (
                f"{c.schedule_amount} {unit} over {c.duration_min} minutes. "
                f"{'Maximum bid' if buy else 'Minimum ask'} {limit} USDT/FIRO."
            ),
            f"One maker order per minute at most. Up to {cap} USDT per order at current limits.",
            f"Configured cap {c.order_value} USDT. A single valid book and caution each halve it.",
            f"Depth limit {c.participation:.2%} of same-side depth within 1% of mid.",
            f"Fee ceiling {c.fee:.3%}. Protected sale floors apply. Pauses count toward the deadline.",
            "Unfilled amounts stay unfilled at the deadline. Real market impact is unknown.",
        ]
    else:
        details = [
            (
                f"Simulated fee ceiling {c.fee:.3%} per side. Adverse selection {c.adverse_bp} bp, "
                f"latency {c.latency_bp} bp, required edge {c.edge_bp} bp. 100 bp = 1%."
            ),
            (
                "Cross-venue "
                + c.route_kind.upper()
                + ", books within 2 s and 500 ms skew. Separate balances."
                if c.cross
                else "Quote currency fees. Maker-only unless ordinary limit was selected. Strict lot protection applies."
            ),
        ]
    return "\n".join(
        [
            f"{c.template}   /   {source}   /   {c.venue} midpoint {e.books[c.venue].mid}",
            *(
                [
                    "Virtual funds only. No real orders."
                    + ("" if c.scheduled else " One book halves the order budget."),
                    "Start within 30 seconds. Paper orders use the latest prices with these fixed limits.",
                ]
                if c.live
                else []
            ),
            f"Budget {c.budget} USDT including {c.inventory} FIRO. Starting sale value plus cash {e.account.equity:.4f}.",
            f"Fixed range {c.lower} to {c.upper}. Ceiling {c.max_qty} FIRO. Buy headroom {c.buy_budget} USDT.",
            *details,
            "",
            "Proposed orders" + (" (display only)" if c.template == "Observe" else ""),
            *(orders or ["No eligible orders yet."]),
            *e.skipped[:3],
            "",
            "Stress case   /   All proposed bids fill, then executable FIRO prices fall 30%.",
            f"Equity {total:.4f} USDT, change {total - e.account.equity:+.4f} USDT including simulated fees.",
            "Protected lots may remain underwater indefinitely. Stops cannot guarantee a loss limit.",
        ]
    )


def table(name, headers, rows):
    return Table(name, headers, tuple(tuple(map(str, r)) for r in rows))


def market_metrics(book):
    labels = (
        "Best bid (USDT)",
        "Best ask (USDT)",
        "Mid (USDT)",
        "Spread (bp)",
        "Bid FIRO within 1%",
        "Ask FIRO within 1%",
    )
    if not book:
        return [(caption, "Unavailable") for caption in labels]
    bid, ask = book.bids[0][0], book.asks[0][0]
    values = (bid, ask, book.mid, f"{(ask - bid) * 10000 / book.mid:.2f}", *depth(book))
    return list(zip(labels, map(str, values), strict=True))


def comparison_table(routes):
    def row(r):
        # Empty estimates are distinct from a measured zero surplus.
        priced = bool(r.buy_vwap and r.sell_vwap)
        return (
            r.buy.venue,
            r.sell.venue,
            r.buy.qty,
            "Above" if r.price_signal else "Skip",
            f"{r.surplus:.6f}" if priced else "",
            f"{r.edge_bp:.2f}" if priced else "",
            f"{r.buy_vwap:.6f}" if priced else "",
            f"{r.sell_vwap:.6f}" if priced else "",
            f"{r.buy_fee:.5f}" if priced else "",
            f"{r.sell_fee:.5f}" if priced else "",
            r.restoration if priced else "",
            r.risk if priced else "",
            r.reason,
        )

    return table(
        "Scanner",
        (
            "Buy",
            "Sell",
            "FIRO",
            "Signal",
            "Net USDT",
            "Net bp",
            "Buy VWAP",
            "Sell VWAP",
            "Buy fee",
            "Sell fee",
            "Restore",
            "Risk",
            "Outcome",
        ),
        map(row, routes),
    )


def review_prompt(e, marked):
    if e.status not in ("Paused", "Stopped", "Hard stop") or e.broker.active:
        return ""
    if e.archive_loss:
        return (
            "Confirm you reviewed the final fills, limits and losses. The portfolio is unpriced. "
            "Acknowledging the loss leaves the original loss references intact. This simulation "
            "stays stopped. You can start a fresh simulation."
        )
    if not marked:
        return ""
    if e.account.latch:
        next_step = "This simulation stays stopped." if e.status == "Stopped" else "Resume separately."
        return (
            "Confirm you reviewed the fills, limits and losses. This clears the buy streak "
            f"and resets loss references to current marked equity. {next_step}"
        )
    if e.status == "Paused" and any(l.consecutive_buys or l.buy_hold for l in e.ledgers.values()):
        return "Confirm you reviewed the fills. This clears the buy streak. Resume separately."
    return ""


def snapshot(e, **extras):
    a = e.account
    c = e.config
    public = c.live or bool(extras.get("live_status"))
    source = extras.get("live_venue") or c.venue
    watching = public and (not c.live or source != c.venue)
    comparison = extras.pop("comparison", None)
    routes = () if public else e.routes
    book = extras.get("live_book") if extras.get("live_ready") else None
    if public and (not book or not book.healthy or not book.bids or not book.asks):
        extras.update(live_ready=False, live_book=None)
        book = None
    metrics = []
    lots = []
    balances = []
    cash = realized = cost = D(0)
    fees = {}
    oldest = None
    candidates = () if public and not book else e.candidates
    stopped = c.live and e.status == "Stopped"
    reason = "Stopped. The paper portfolio is no longer priced." if stopped else e.reason
    next_sell = min((q.price for q in candidates if q.side == "sell"), default=None)
    unknown = False
    for v, l in a.ledgers.items():
        cash += l.cash
        realized += l.realized
        for currency, value in l.fees.items():
            fees[currency] = fees.get(currency, D(0)) + value
        balances.append(
            (
                v,
                f"{l.free_cash:.5f}",
                f"{l.cash - l.free_cash:.5f}",
                f"{l.free_firo:.5f}",
                f"{l.firo - l.free_firo:.5f}",
                f"{l.spent:.5f}",
                l.consecutive_buys,
            )
        )
        free = {lot.id: n for lot, n in l.available()}
        eligible = {lot.id: p for p, lot, _ in l.floors(c, Fee(c.fee), v)}
        for lot in l.lots:
            oldest = lot.at if oldest is None else min(oldest, lot.at)
            if lot.cost is None:
                unknown = True
            else:
                cost += lot.qty * lot.cost
            p = eligible.get(lot.id)
            lots.append(
                (
                    v,
                    lot.id,
                    f"{lot.qty:.6f}",
                    f"{free.get(lot.id, 0):.6f}",
                    "Unknown" if lot.cost is None else f"{lot.cost:.7f}",
                    p or "Locked / unknown",
                    (e.now - lot.at) // 1000,
                )
            )
    marked = not (stopped or a.missing or a.stale or (c.live and not book))
    comparable = marked and not a.benchmark_missing
    caution = "Caution. Probes suspended." if c.cross else "Caution. Half size, 50% wider."
    if c.scheduled:
        caution = "Caution. Per-order cap halved."
    metrics.extend(
        [
            ("Equity (USDT)", f"{a.equity:,.4f}" if marked else "Unpriced"),
            ("Realized P&L", f"{realized:+.4f}"),
            ("Open P&L", f"{a.equity - cash - cost:+.4f}" if marked and not unknown else "Unknown"),
            ("vs holding", f"{a.equity - a.benchmark:+.4f}" if comparable else "Unpriced"),
            ("Drawdown", f"{a.drawdown:.3%}" if marked else "Unpriced"),
            ("FIRO weight", f"{1 - cash / a.equity:.2%}" if marked and a.equity else "Unpriced"),
            (
                "Return vs holding",
                f"{(a.equity - a.benchmark) / c.budget:+.4%}" if comparable else "Unpriced",
            ),
            ("Fees", ", ".join(f"{n:.8f} {k}" for k, n in fees.items()) or "0 USDT"),
            ("Unpriced FIRO", f"{a.missing:.6f}"),
            ("Daily loss / limit", f"{a.daily:.3%} / {c.daily_loss:.2%}"),
            ("Peak / loss limit", f"{a.peak:.4f} USDT / {c.drawdown:.2%}"),
            (
                "Inventory range",
                f"{c.low:.1%} to {c.high:.1%}" + ("" if c.scheduled else f", target {c.target:.1%}"),
            ),
            ("Absolute FIRO ceiling", str(c.max_qty)),
            ("Acquisition budget", f"{c.buy_budget} USDT"),
            ("Oldest protected lot", f"{(e.now - oldest) // 1000} s" if oldest is not None else "None"),
            ("Next eligible sell", str(next_sell) if next_sell else "No eligible ask"),
            ("Bracket", f"{c.lower} to {c.upper}"),
            ("Per-side fee ceiling", f"{c.fee:.3%}"),
            ("Adverse / latency / edge", f"{c.adverse_bp} / {c.latency_bp} / {c.edge_bp} bp"),
            ("Route age / skew limits", "2,000 ms / 500 ms"),
            (
                "Unmatched FIRO",
                f"{e.residual:+} for {(e.now - e.unmatched_at) // 1000 if e.residual else 0} s",
            ),
            ("Recovery", reason or (caution if e.caution else "Clear")),
        ]
    )
    venues = []
    levels = []
    if comparison:
        display, rules, now = comparison
        assumptions, skew, routes = compare_prices(display, rules, now)
        extras["live_ready"] = bool(routes)
        sources = LIVE_VENUES
    else:
        display = {source: book} if public else e.books
        sources = (source,) if public else VENUES
    for v in sources:
        b = display.get(v)
        if not b:
            venues.append(
                (v, "Unavailable" if public else "Absent", "", "", "", "", "", CAPABILITIES[v])
            )
            continue
        valid = b.healthy and (public or 0 <= e.now - b.at <= 2000)
        venues.append(
            (
                v,
                "Healthy" if valid else b.reason or "Stale",
                utc(b.at) if public else e.now - b.at,
                "" if watching else utc(e.last_trade.get(v)),
                b.mid if valid else "Unavailable",
                *(depth(b) if valid else ("", "")),
                CAPABILITIES[v],
            )
        )
        if valid:
            for side, rows in (("Bid", b.bids), ("Ask", b.asks)):
                levels.extend((v, side, format(p, "f"), format(q, "f")) for p, q in rows)
    orders = list(e.broker.orders.values())
    fills = e.broker.executions
    sheets = (
        table(
            "Venues",
            (
                "Venue",
                "Feed",
                "Book UTC" if public else "Age (ms)",
                "Last trade UTC",
                "Mid",
                "Bid depth",
                "Ask depth",
                "Access",
            ),
            venues,
        ),
        table(
            "Balances",
            (
                "Venue",
                "Free USDT",
                "Locked USDT",
                "Free FIRO",
                "Locked FIRO",
                "Acquired USDT",
                "Buy streak",
            ),
            balances,
        ),
        table(
            "Orders",
            (
                "Order ID",
                "Venue",
                "Strategy",
                "Side",
                "State",
                "Limit",
                "FIRO",
                "Filled",
                "Queue ahead",
            ),
            (
                (o.id, o.q.venue, o.q.strategy, o.q.side, o.state, o.q.price, o.q.qty, o.done, o.ahead)
                for o in [o for o in orders if o.active]
                + [o for o in orders if not o.active][-HISTORY_LIMIT:][::-1]
            ),
        ),
        table(
            "Fills",
            ("UTC", "ID", "Venue", "Side", "Price", "FIRO", "Fee", "Currency"),
            (
                (
                    utc(f["at"]),
                    f["id"],
                    f["venue"],
                    f["side"],
                    f["price"],
                    f["qty"],
                    f["fee"],
                    f["currency"],
                )
                for f in reversed(fills[-HISTORY_LIMIT:])
            ),
        ),
        table("Ladder", ("Venue", "Side", "USDT", "FIRO"), levels),
        comparison_table(routes)
        if comparison
        else table(
            "Scanner",
            (
                "Buy",
                "Sell",
                "FIRO",
                "Buy VWAP",
                "Sell VWAP",
                "Buy fee",
                "Sell fee",
                "Restore",
                "Risk",
                "Net USDT",
                "Net bp",
                "Buy cap",
                "Sell floor",
                "One-leg risk (FIRO)",
                "Outcome",
            ),
            (
                (
                    r.buy.venue,
                    r.sell.venue,
                    r.buy.qty,
                    f"{r.buy_vwap:.6f}",
                    f"{r.sell_vwap:.6f}",
                    f"{r.buy_fee:.5f}",
                    f"{r.sell_fee:.5f}",
                    r.restoration,
                    r.risk,
                    f"{r.surplus:.6f}",
                    f"{r.edge_bp:.2f}",
                    r.buy.price or "n/a",
                    r.sell.price or "n/a",
                    f"+{r.buy.qty} / -{r.sell.qty}",
                    r.reason or "Eligible",
                )
                for r in routes
            ),
        ),
        table("Activity", ("UTC", "Event", "Detail"), ((utc(t), k, s) for t, k, s in e.activity)),
        table("Lots", ("Venue", "Lot", "FIRO", "Free", "Basis", "Free lot floor", "Age (s)"), lots),
        table(
            "Candidates",
            ("Venue", "Side", "Type", "Price", "FIRO", "Decision"),
            [
                (
                    q.venue,
                    q.side,
                    q.kind,
                    q.price,
                    q.qty,
                    "Estimated" if c.template == "Observe" else "Proposed",
                )
                for q in candidates
            ]
            + [("", "", "", "", "", s) for s in e.skipped if not stopped],
        ),
    )
    alerts = [a.latch or reason]
    if c.scheduled:
        unit = "USDT" if c.template == "Buyback" else "FIRO"
        progress = f"{e.schedule_done:.5f} / {c.schedule_amount} {unit}"
        left = f"{c.schedule_amount - e.schedule_done:.5f} {unit}"
        seconds = max(0, (e.schedule_end - e.now + 999) // 1000)
        time = "Finished" if e.status == "Stopped" else f"{seconds // 60} min {seconds % 60} s left"
        alerts.append(f"{c.template} {progress}. {left} remaining. {time}.")
        metrics.extend([("Schedule progress", progress), ("Remaining", left), ("Schedule time", time)])
    if e.residual:
        alerts.append(
            f"Frozen route. Holding {e.residual:+} FIRO for {(e.now - e.unmatched_at) // 1000} s."
        )
    buy_hold = (
        c.template == "Two-sided range"
        and e.control != "Stopped"
        and any(l.buy_hold for l in e.ledgers.values())
    )
    if buy_hold:
        alerts.append("Buy streak reached three. Pause and review before adding FIRO.")
    unresolved = [o.id for o in e.broker.active if o.state in ("unknown", "cancel pending")]
    if unresolved:
        alerts.append("Reconciling " + ", ".join(unresolved))
    if not c.live and not e.tape.next:
        alerts.append(e.tape.outcome or e.tape.error or "End of recording")
    if e.caution:
        alerts.append(caution)
    if watching:
        # A connection can precede a session or follow a stopped session on
        # another venue. Never mix a dormant portfolio into the new prices.
        metrics = market_metrics(book)
        sheets = tuple(
            t if t.name in ("Venues", "Ladder", "Scanner") else Table(t.name, t.headers, ())
            for t in sheets
        )
        alerts = [a.latch]
        if comparison:
            metrics = [
                (f"{v} bid / ask", f"{b.bids[0][0]} / {b.asks[0][0]}" if b else "Unavailable")
                for v in LIVE_VENUES
                for b in (display.get(v),)
            ]
            metrics.extend(
                [
                    ("Book skew limit 500 ms", "Waiting" if skew is None else f"{skew} ms"),
                    ("Assumed fee per side", f"{assumptions.fee:.2%}"),
                    (
                        "Restore + risk (USDT)",
                        f"{assumptions.restoration} + {assumptions.risk_reserve}",
                    ),
                    (
                        "Above thresholds",
                        str(sum(r.price_signal for r in routes)) if routes else "Waiting",
                    ),
                ]
            )
            if skew is None:
                alerts.append("Waiting for both fresh books.")
            elif skew > 500:
                alerts.append(f"Book skew up to {skew} ms exceeds 500 ms. Waiting for closer updates.")
            alerts.append("Estimates only. Balances, actual fees and transfers unchecked. No orders.")
    alerts.append(extras.pop("message", ""))
    return View(
        "REPLAY" if c.replay and not public else "PAPER",
        e.status,
        e.status == "Ready",
        c,
        tuple(metrics),
        sheets,
        message="  ".join(filter(None, alerts)),
        review_prompt="" if watching else review_prompt(e, marked),
        session=e.session,
        now=e.now,
        recording=bool(e.tape.file),
        at_end=not c.live and e.tape.next is None,
        buy_hold=buy_hold and not watching,
        route_frozen=bool(e.residual),
        hedge_waiting=e.hedge_waiting,
        hedge_remaining_ms=e.hedge_remaining_ms if e.hedge_waiting else 0,
        **extras,
    )


def export(e, path):
    target = local_path(path)
    if target.suffix.lower() != ".csv":
        raise ValueError("Choose a new local .csv file.")
    with target.open("x", encoding="utf8", newline="") as f:
        out = csv.writer(f)
        fields = ("at", "venue", "side", "price", "qty", "fee", "currency", "partial")
        out.writerow(fields)
        fills = e.store.fills(e.session) if e.store else e.broker.executions
        for fill in fills:
            out.writerow([fill[k] for k in fields])
