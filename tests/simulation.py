"""Synthetic comparison harness. The ablations are outside the desktop distribution."""

from contextlib import ExitStack
from dataclasses import replace
from decimal import Decimal as D
from statistics import mean
from unittest.mock import patch

from firomm.broker import Latency
from firomm.engine import Engine
from firomm.model import EPOCH, Book, preset
from firomm.risk import Fee, Ledger
from firomm.strategy import Shock
from firomm.venues import RULES, demo

START = EPOCH + 600000
DURATION = 600
HORIZONS = (5, 30, 300)


def evaluation(stress):
    for event in demo():
        if event.at < START:
            continue
        sec = (event.at - START) // 1000
        if isinstance(event, Book):

            def adjust(levels, sec=sec):
                return tuple(
                    (
                        p - (D(".006") if 420 <= sec < 430 else D(0)),
                        q / 2 if stress == "half depth" else q,
                    )
                    for p, q in levels
                )

            event = replace(event, bids=adjust(event.bids), asks=adjust(event.asks))
            if stress == "gaps" and 60 <= sec < 66:
                event = replace(
                    event, healthy=False, reason="gap" if event.venue == "MEXC" else "disconnect"
                )
        yield event


def unlocked(ledger, config, fee, venue):
    for lot, qty in ledger.available():
        yield RULES[venue].tick, lot, qty


def project(name):
    cross = name.startswith("Cross")
    c = preset("Cross-venue lab" if cross else "Protected range")
    # Start above target with a protected basis above the midpoint to exercise skew and floors.
    if not cross:
        c = replace(c, inventory=D(235), basis=D(".556"))
    if name == "high fees":
        c = replace(c, fee=D(".01"))
    latency = (
        Latency(300, 560, 700)
        if name == "double latency"
        else Latency(reject_second=name == "Cross rejection")
    )
    with ExitStack() as stack:
        if name in ("Symmetric", "Skew", "Floors"):
            stack.enter_context(patch.object(Shock, "update", return_value=(False, "")))
        if name in ("Symmetric", "Skew"):
            stack.enter_context(patch.object(Ledger, "floors", unlocked))
        if name == "Symmetric":
            stack.enter_context(patch("firomm.strategy.skew", return_value=D(0)))
        engine = Engine(c, events=evaluation(name), latency=latency)
        if name != "Hold":
            engine.start()
        return measure(name, engine)


def measure(name, e):
    paused = age = 0
    draw = residual = D(0)
    mids = {}
    for sec in range(DURATION + 1):
        e.advance(START + 1000 * sec)
        if e.status in ("Paused", "Suspended", "Hard stop") and sec < DURATION:
            paused += 1
        draw = max(draw, e.account.drawdown)
        residual = max(residual, abs(e.residual))
        for venue, b in e.books.items():
            if not b.healthy:
                continue
            mids[(venue, sec)] = b.mid
        for venue, ledger in e.ledgers.items():
            if venue not in e.books:
                continue
            for lot in ledger.lots:
                rule = RULES[venue]
                floor = Fee(e.config.fee).floor(
                    lot.cost, e.config.gain_bp / 10000, rule.tick, rule.step
                )
                if floor > e.books[venue].bids[0][0] and name not in ("Hold", "Skew", "Symmetric"):
                    age = max(age, (e.now - lot.at) // 1000)
    results = []
    fills = e.broker.executions
    for h in HORIZONS:
        samples = []
        for f in fills:
            # At the exact horizon the last known 1 Hz confirmation is the prior whole second.
            key = (f["venue"], (f["at"] - START) // 1000 + h)
            if key in mids:
                samples.append((mids[key] / f["price"] - 1) * (10000 if f["side"] == "buy" else -10000))
        results.append(f"{mean(samples):+.2f} ({len(samples)})" if samples else "n/a")
    pnl = e.account.equity - e.account.benchmark
    return (
        f"| {name} | {paused} | {age} | {draw:.3%} | {pnl:+.5f} | {len(fills)} | "
        f"{sum(f['partial'] for f in fills)} | {residual:f} | " + " | ".join(results) + " |"
    )


def main():
    print("""# Synthetic FIRO paper simulation

Run `uv run --locked python -m tests.simulation` from the repository root. All inputs are synthetic.
The first 600 seconds are reserved for calibration and discarded. There is no fitting.
Evaluation runs from second 600 through 1200 of the deterministic demo, with a 0.006 USDT
drop for ten seconds at evaluation second 420. Each run starts fresh. The repeated tape,
sparse prints and instantaneous book replenishment are deliberately artificial. Results
provide regression checks only.

| Run | Paused s | Trapped age s | Max drawdown | USDT vs hold | Fills | Partial prints | Peak residual FIRO | 5 s bp (n) | 30 s bp (n) | 300 s bp (n) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|""")
    for name in (
        "Hold",
        "Symmetric",
        "Skew",
        "Floors",
        "Full",
        "high fees",
        "double latency",
        "half depth",
        "gaps",
        "Cross lab",
        "Cross rejection",
    ):
        print(project(name))
    print("""
Range comparisons use 235 FIRO at a 0.556 basis inside a 1,000 USDT Protected range budget.
Symmetric disables skew, lot floors and shock controls only inside this harness.
Skew restores inventory weight adjustments. Floors also restores lot protection.
Full adds shock controls. High fees uses 1% per side. Double latency doubles both
arrival and cancellation delays. Half depth halves every level. Gaps interrupts all
three venues for six seconds. The last two runs use separate Cross-venue lab balances.
The final run rejects the second leg. Forecast restoration allowances and risk reserves
are scanner hurdles, not actual cash outflows. Only executed trades change balances.

One-second observations measure time blocked, maximum age of a held lot whose protected
floor exceeds the best bid, peak drawdown and maximum absolute reconciled mismatch.
A partial print leaves part of its order unfilled at that execution. Net P&L compares
final executable equity with the identical starting portfolio held through the same tape.
Signed markouts average 10,000 times the midpoint return from each fill price, positive
for a rise after buying or a fall after selling. Missing and post-window observations
are excluded. Future mids are read only after all decisions finish.""")


if __name__ == "__main__":
    main()
