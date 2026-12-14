# Operating the paper desk

**PAPER** runs the synthetic tape in virtual UTC. **REPLAY** consumes a permitted local file. The simulation starts at the first usable group of snapshots. Select a venue and template, edit the inputs and review both proposed orders and the all-bids-fill stress case. The preview applies a further 30% fall to executable bid proceeds, including the simulated sell fee. It assumes no asks fill. A worse loss is possible.

The budget includes starting coins. Basis is their historical acquisition cost per FIRO, separate from the mark. A blank basis creates a protected, unsellable lot. For the 0.55 demo the fixed range defaults to 0.495 through 0.605. For other recordings, leave both price fields blank to propose 10% either side of the initial reference, or enter fixed limits. Check the starting quantity and basis. The preview reports the opening midpoint and limits. Confirm new limits only through a new simulation. A basis point is 0.01%, so 75 bp means 0.75%.

| Template | First experiment |
|---|---|
| Observe | View proposed quotes and the route scanner. No simulated orders. |
| Protected range | 10% target, 5% to 15% allowed, 2 percentage points of deadband. One 5 USDT level each side, 100 bp minimum half-width and 50 bp lot gain. |
| Two-sided range | 20% target, 10% to 30% allowed, 3 points of deadband. Two 5 USDT levels each side at 75 and 125 bp, 30 bp lot gain. Three consecutive buy executions latch a buy hold. Pause and review to release it. |
| Cross-venue lab | One third of the budget, coins, ceiling and acquisition headroom on each venue. All six directions probe 2, 10 and 50 FIRO, with more than 50 bp and 0.10 USDT of projected surplus required. The best qualifying surplus is selected. |

## Reading the desk

The Overview shows market data, depth within 1% of each midpoint and candidate decisions. The Ladder is external liquidity. Paper orders are never inserted into it. A quiet last-trade time is acceptable while the book is confirmed. Balances lists locked and free funds by venue. Orders lists all open requests, including unknown orders, then up to 100 terminal orders. Fills and Activity show recent events. Export CSV writes the session's executions to a new file without profile paths or order IDs. The file still reveals dates, amounts and prices.

Portfolio shows sale-value equity, peak drawdown, daily loss and performance relative to simply keeping the initial portfolio. Marks walk the bids, charge fees once and include locked balances once. Unavailable marks suspend submissions. Realized P&L uses net sale proceeds less the exact consumed lot cost. Open P&L compares the remaining inventory's sale proceeds with its basis. An unknown cost makes open P&L unavailable. An existing gain or loss at startup is included in lot P&L. The holding comparison isolates the effect of subsequent trades.

A 10 FIRO buy at 0.55 with 0.2% USDT fees costs 5.5110. Earning at least 0.5% net requires an ask of 0.5550 on the 0.0001 tick. A full sale nets 0.0279 profit. If a floor would exceed the bracket, the corresponding buy or sale is omitted. A multi-lot sale must clear every selected floor. **Underwater FIRO can remain trapped indefinitely.** Unknown deposits need their own documented basis. A withdrawal would remove the specific units and their cost, and a manual purchase would add a new lot including fees. Keep records and enter known starting basis only for homogeneous inventory. The desktop does not import balances, deposit history or manual orders.

## Controls and limits

* Use Ctrl+N for setup, Ctrl+Return to advance, Ctrl+P to pause and cancel, Ctrl+R to resume, Ctrl+K to stop and Ctrl+E to export. Use Command instead of Ctrl on macOS. F12 triggers emergency stop. Local visual and sound alerts flag safety holds.
* Pause cancels bot requests while the tape continues. A user pause needs explicit Resume. Stop persists across restart. Stopping means outstanding IDs still need reconciliation. A delayed fill can change balances after cancellation was requested. A sleeping computer cannot cancel. Neither a stop nor a loss threshold guarantees a maximum loss.
* A missing UI heartbeat, sleep or a clock discontinuity pauses the desk. A broken feed, gap or unknown order blocks new risk and starts reconciliation. Wait for fresh data and warm-up. The simulated acknowledgment delays are 150 and 280 ms. Normal cancellation takes 350 ms. A timeout at 2 s means unknown, with funds retained.
* A 1% daily loss or 3% peak drawdown, including open losses, latches a stop by default. Review the history, balances and remaining locks. **Review stop** clears the buy hold and, after a latched loss, resets the loss references to current marked equity. This requires confirmation and a complete mark. Resume separately. At UTC midnight the new daily reference is the last complete closing mark, so a gap cannot hide the first loss of the new day.
* Caution halves size and widens quotes by 50% once. Fixed cross probes pause during caution. A 1% one-minute move, 2% five-minute move, 60% loss of either side's depth, bracket break or failed agreement cancels both sides. Recovery needs 30 minutes since the most recent shock and five continuous healthy minutes. A user pause still takes precedence.
* Advanced settings expose conservative fees, buffers and edge budgets. Ordinary limits are a separate simulation using the configured worst-case fee. A crossing maker-only instruction is rejected. Normal refresh is every 15 seconds at 20 bp movement or 90 seconds of age. Safety cancellations bypass refresh.
* The cross scanner shows volume-weighted prices and deductions. Confirmations must be within 2 seconds with at most 500 ms skew. IOC cancels an unfilled remainder immediately. FOK needs the full size at arrival. The legs settle independently. Inventory can reverse through a later favorable trade. A transfer cost is an economic hurdle only. No blockchain movement is assumed. A mismatch freezes the route and holds the signed residual.
* **Loss exit lab** is separate from the presets. Pause and reconcile, then enter a maximum cumulative quantity, minimum price and maximum cumulative loss. Confirm the simulated IOC sale explicitly. A cross hedge can only reduce a positive residual from the affected buy lots, with arrival within five seconds. Other mismatches stay frozen. No stop or rebalance invokes this experiment.

## Encrypted API keys

The paper desk works with an empty vault. If you want local storage, open **API keys** at the bottom of the desk. Create a unique passphrase of 15 to 1,024 characters and repeat it. A long, randomly generated passphrase is preferable. Keep it separately. **There is no passphrase recovery.**

Choose an exchange, enter its API key and optional paired secret, then choose **Save encrypted**. The first save creates `keys.firovault` in this profile and locks it. The desk never tests the keys, sends them anywhere or uses them to place orders. The journal, SQLite backups, market recordings and CSV exports exclude them.

To inspect an entry, unlock the vault and select its exchange. Hold **Hold to reveal** to view the fields privately. Check the confirmation box before replacing or deleting an existing entry. Switching exchanges discards unsaved edits. Saving, deleting, closing the window or 60 seconds of inactivity clears the fields and locks the vault. **Lock** does this immediately. Deleting the last entry removes the local file. Deleting a local copy does not revoke a key at the exchange or remove older backups.

If you need a backup, close the desk and keep a separate copy of the encrypted file. Store the passphrase elsewhere. To restore, copy the file into a fresh local profile while the app is closed. Encryption protects the saved contents. Anyone with the file can try passphrases offline. It cannot protect an unlocked session on a compromised computer, clipboard history, screenshots, memory dumps or previous backups. Python and Qt cannot guarantee erasure of every in-memory copy.

## Files and recovery

During a running simulation, **Record locally** asks for explicit permission and a new local `.jsonl` file. Stop recording before replay. Choose **Local replay**, select the file and confirm usage rights. A single-book file needs the advanced one-book setting and halves order budgets. See the [file format](capabilities.md#local-replay-format-v1). Keep recordings and CSV files private. Each book carries a full external ladder. A trade consumes queue ahead only through executed volume. A touch or canceled external size is insufficient.

The default profile uses Qt's application-local data directory, normally under `%LOCALAPPDATA%\FIRO Paper Desk` on Windows or `~/Library/Application Support/FIRO Paper Desk` on macOS. A second writer is refused. SQLite stores the configuration, UTC state, positions and reservations, normalized events for the demo, replay fingerprints and recovery checkpoints. The profile includes the last books and local replay filename. Keep the entire original recording at its path until stopped and reconciled. Edits anywhere in the recording invalidate a new checkpoint. Older replay checkpoints with pending orders and no full fingerprint require a fresh profile. Preserve the old profile for review.

At replay end, the clock stops after pending orders settle. If the last book cannot price the holdings and a loss stop remains, stop the replay, inspect the history and confirm **Review stop**. This logs the acknowledgement and permits a separate new simulation. The old portfolio remains stopped with its original loss references.

On reopening an active session the desk reconciles pending orders and stays paused. A stopped session stays stopped. The verified startup backup is `backup-v1.sqlite`. To restore, close all instances, preserve the entire existing directory and copy the verified backup as `desk.sqlite` into a **new** local profile directory. Launch with `--profile` pointing there. Never overwrite the only copy. The engine refuses an unknown newer schema.
