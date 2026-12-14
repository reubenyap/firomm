"""Format immutable desk snapshots and a narrow, redacted CSV."""

import csv
from datetime import UTC, datetime
from decimal import Decimal as D

from .model import VENUES, Table, View
from .risk import Fee, depth
from .venues import CAPABILITIES, local_path


def utc(at):
    return datetime.fromtimestamp(at / 1000, UTC).strftime("%H:%M:%S") if at is not None else "None"


def preview(e):
    c = e.config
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
    return "\n".join(
        [
            f"{c.template}   /   {'REPLAY' if c.replay else 'PAPER'}   /   {c.venue} midpoint {e.books[c.venue].mid}",
            f"Budget {c.budget} USDT including {c.inventory} FIRO. Starting sale value plus cash {e.account.equity:.4f}.",
            f"Fixed range {c.lower} to {c.upper}. Ceiling {c.max_qty} FIRO. Buy headroom {c.buy_budget} USDT.",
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


def snapshot(e, **extras):
    a = e.account
    c = e.config
    metrics = []
    lots = []
    balances = []
    cash = realized = cost = D(0)
    fees = {}
    oldest = None
    next_sell = min((q.price for q in e.candidates if q.side == "sell"), default=None)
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
            if lot.cost is None:
                unknown = True
            else:
                cost += lot.qty * lot.cost
                oldest = lot.at if oldest is None else min(oldest, lot.at)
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
    marked = not (a.missing or a.stale)
    comparable = marked and not a.benchmark_missing
    caution = "Caution. Probes suspended." if c.cross else "Caution. Half size, 50% wider."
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
            ("Inventory range", f"{c.low:.1%} to {c.high:.1%}, target {c.target:.1%}"),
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
            ("Recovery", e.reason or (caution if e.caution else "Clear")),
        ]
    )
    venues = []
    levels = []
    for v in VENUES:
        b = e.books.get(v)
        if not b:
            venues.append((v, "Absent", "", "", "", "", "", CAPABILITIES[v]))
            continue
        valid = b.healthy and e.now - b.at <= 2000
        venues.append(
            (
                v,
                "Healthy" if valid else b.reason or "Stale",
                e.now - b.at,
                utc(e.last_trade.get(v)),
                b.mid if valid else "Unavailable",
                *(depth(b) if valid else ("", "")),
                CAPABILITIES[v],
            )
        )
        for side, rows in (("Bid", b.bids), ("Ask", b.asks)):
            levels.extend((v, side, format(p, "f"), format(q, "f")) for p, q in rows)
    orders = list(e.broker.orders.values())
    fills = e.broker.executions
    sheets = (
        table(
            "Venues",
            ("Venue", "Feed", "Age (ms)", "Last trade UTC", "Mid", "Bid depth", "Ask depth", "Access"),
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
                + [o for o in orders if not o.active][-100:][::-1]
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
                for f in reversed(fills[-100:])
            ),
        ),
        table("Ladder", ("Venue", "Side", "USDT", "FIRO"), levels),
        table(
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
                for r in e.routes
            ),
        ),
        table("Activity", ("UTC", "Event", "Detail"), ((utc(t), k, s) for t, k, s in e.activity)),
        table("Lots", ("Venue", "Lot", "FIRO", "Free", "Basis", "Free lot floor", "Age (s)"), lots),
        table(
            "Candidates",
            ("Venue", "Side", "Type", "Price", "FIRO", "Decision"),
            [(q.venue, q.side, q.kind, q.price, q.qty, "Proposed") for q in e.candidates]
            + [("", "", "", "", "", s) for s in e.skipped],
        ),
    )
    alerts = [a.latch or e.reason]
    if e.residual:
        alerts.append(
            f"Frozen route. Holding {e.residual:+} FIRO for {(e.now - e.unmatched_at) // 1000} s."
        )
    if c.template == "Two-sided range" and any(l.buy_hold for l in e.ledgers.values()):
        alerts.append("Buy streak reached three. Pause and review before adding FIRO.")
    unresolved = [o.id for o in e.broker.active if o.state in ("unknown", "cancel pending")]
    if unresolved:
        alerts.append("Reconciling " + ", ".join(unresolved))
    if not e.tape.next:
        alerts.append(e.tape.error or "End of recording")
    if e.caution:
        alerts.append(caution)
    alerts.append(extras.pop("message", ""))
    return View(
        "REPLAY" if c.replay else "PAPER",
        e.status,
        e.status == "Ready",
        c,
        tuple(metrics),
        sheets,
        message="  ".join(filter(None, alerts)),
        now=e.now,
        recording=bool(e.tape.file),
        at_end=e.tape.next is None,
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
        for fill in e.broker.executions:
            out.writerow([fill[k] for k in fields])
