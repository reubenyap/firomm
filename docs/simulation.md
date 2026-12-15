# Synthetic FIRO paper simulation

Run `uv run --locked python -m tests.simulation` from the repository root. All inputs are synthetic.
The first 600 seconds are reserved for calibration and discarded. There is no fitting.
Evaluation runs from second 600 through 1200 of the deterministic demo, with a 0.006 USDT
drop for ten seconds at evaluation second 420. Each run starts fresh. The repeated tape,
sparse prints and instantaneous book replenishment are deliberately artificial. Results
provide regression checks only.

| Run | Paused s | Trapped age s | Max drawdown | USDT vs hold | Fills | Partial prints | Peak residual FIRO | 5 s bp (n) | 30 s bp (n) | 300 s bp (n) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Hold | 0 | 0 | 0.155% | +0.00000 | 0 | 0 | 0 | n/a | n/a | n/a |
| Symmetric | 0 | 0 | 0.152% | +3.13682 | 138 | 59 | 0 | +100.58 (138) | +98.16 (131) | +101.04 (70) |
| Skew | 0 | 0 | 0.139% | +3.07439 | 138 | 59 | 0 | +100.80 (138) | +98.39 (131) | +101.37 (70) |
| Floors | 0 | 600 | 0.160% | +1.63517 | 102 | 43 | 0 | +105.69 (101) | +102.56 (97) | +104.51 (52) |
| Full | 174 | 600 | 0.156% | +1.15786 | 75 | 32 | 0 | +107.11 (75) | +100.48 (75) | +104.51 (52) |
| high fees | 174 | 600 | 0.154% | +0.39846 | 76 | 32 | 0 | +132.61 (76) | +125.63 (76) | +125.59 (53) |
| double latency | 174 | 600 | 0.156% | +1.15457 | 75 | 32 | 0 | +104.03 (75) | +102.24 (75) | +105.66 (53) |
| half depth | 174 | 600 | 0.156% | +1.15196 | 75 | 32 | 0 | +106.63 (75) | +100.43 (75) | +104.10 (52) |
| gaps | 184 | 600 | 0.161% | +1.09984 | 73 | 31 | 0 | +103.91 (73) | +102.20 (71) | +105.92 (51) |
| Cross lab | 198 | 600 | 0.252% | +2.27864 | 16 | 0 | 0 | -1.82 (16) | +108.41 (16) | +71.60 (12) |
| Cross rejection | 579 | 600 | 0.297% | +0.04145 | 1 | 0 | 50 | -1.83 (1) | +146.28 (1) | +56.68 (1) |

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
are excluded. Future mids are read only after all decisions finish.
