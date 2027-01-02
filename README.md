# Firo Market Maker

**Firo Market Maker (FiroMM)** automates two-sided market making for FIRO/USDT on MEXC, NonKYC.io and approved Biconomy.com V3 accounts. The Windows and macOS app also supports limit orders, scheduled buybacks and gradual liquidation.

**Real trading opens by default.** A new profile starts on MEXC, disconnected with the vault locked. You must confirm each session before it can place orders. The header highlights the active mode. Select **Paper trading** there to try a strategy with simulated funds.

FiroMM starts in the dark theme. Use the sun or moon in the header to switch themes. FiroMM remembers your choice, last exchange and Simple or Advanced view.

**Experimental.** Real orders can lose money and remain open after a disconnect, a crash or when the computer sleeps. The trading clients have been tested against simulated exchange responses. No funded order or authenticated exchange session has been verified. Older downloads that show only the paper desk do not include this feature.

Firo Market Maker is licensed under the [GNU General Public License, version 3 only](LICENSE). Third-party components retain their own licenses.

## Run from source

Install [uv](https://docs.astral.sh/uv/) and run these commands from the repository root in PowerShell or a macOS terminal. The initial dependency sync requires internet access. The `--offline` option below applies to uv. A new profile starts disconnected.

```sh
uv sync --locked --python 3.11
uv run --locked --offline python -m firomm
```

Upgrading from FIRO Paper Desk keeps the same [profile directory](docs/operator.md#files-and-recovery), including encrypted keys and unresolved orders. To isolate a profile, append `--profile "$env:LOCALAPPDATA\FiroMM-Test"` in PowerShell or `--profile "$HOME/Library/Application Support/FiroMM-Test"` on macOS. Keep profiles on a local disk outside cloud-synced folders.

## Real trading

**New in 0.16.0**

* Review the exchange, proposed orders and whole-session limits, then select **Start real trading**. A separate click replaces the typed confirmation. Unlocking keys and previewing still place no orders.
* **Simple → Provide liquidity** on NonKYC and MEXC has a [**Risk level**](docs/operator.md#risk-levels). **Cautious**, **Balanced** and **Active** ask for one amount, **Keep on each side (USDT)**, and set the distance from the market price, a narrow price range, the duration and the day's limits from a balance check. They place one buy and one sell order of about that size on thin books too, up to 50 USDT a side on NonKYC and 300 USDT on MEXC at the prices of the balance check. **Custom** stays the default and works as before.
* The review of a risk level says in money what each order is worth, what the day's limits allow, what stays on the exchange if the computer sleeps, and two risks this version does not prevent. A session ends when the price has moved 0.8% to 1.7%, depending on the level, or when the day's order value is used, and does not start again by itself.
* A request that gets no usable answer no longer ends an automated session. After a timeout, a failed or cut connection, a server error, a clock reply or order book that arrives too late, or an order book older than the last one, FiroMM cancels its open orders and verifies that they are closed. The status then reads **Paused**, and the session [checks again](docs/operator.md#session-monitor) after 12 seconds, doubling up to five minutes while checks keep failing, before it quotes again inside the confirmed limits. The end time does not move. The line beside **Start real trading** says this beforehand. A rate limit, a server error that asks for a wait, a refused request, a limit or the loss stop, and a cancellation or fill that cannot be verified end the session as before. So does a rate limit or a refusal met while cancelling after a failed request, and any failed request in a session with a single limit order. On Biconomy a check that runs out of time as a whole, a slow clock reply or an expired order book also still ends the session.
* **Check balances**, **Suggest from balances**, **Test MEXC**, **Test order (no trade)** and **Preview real orders** no longer block trading on an exchange for the rest of the UTC day. While the account is at or below the daily loss stop they still refuse and name the bid, and they pass again if the price recovers. The exception is a bid that a session saved before its orders were settled: while the account is at or below the stop at that bid, they refuse until the next UTC day and say so. Only a running session that meets the stop [blocks trading on that exchange until midnight UTC](docs/operator.md#mexc-diagnostics-and-daily-limits).
* The receipt and **History** keep [P&L](docs/operator.md#session-performance) after a session that an error ended while every order was verified closed, such as a daily loss stop or a range exit. It is valued at the bid that ended the session. If that bid was checked a minute or more before the end, the receipt says how long before. Sessions interrupted by sleep, a stalled window or a paper desk failure, and sessions that needed recovery, still show a dash.
* **Suggest from balances** now ticks [**Quote one side alone at an inventory limit**](docs/operator.md#quote-management) together with the target it proposes. Without it, a few fills on one side could leave both orders waiting for the rest of the session. The tick is cleared whenever the suggested target is. A target you typed leaves the checkbox as you set it. A suggested target is no longer remembered after a session.
* Limits saved on an earlier UTC day no longer bind **Suggest from balances**. It replaces the ones you did not type with [limits for the new day](docs/operator.md#mexc-diagnostics-and-daily-limits), names each change and marks any limit that became looser. Without a risk level they still appear in the form until then, and a preview without a new suggestion proposes them again. A limit you typed stays in the form while it is at least as tight as the saved one. On the day they were saved, limits can still only be tightened.
* FiroMM now cancels an order by what identifies it, not by how the exchange words its state. If MEXC or NonKYC describes an order in a way FiroMM cannot read, for example with an unknown status, FiroMM [still requests its cancellation](docs/operator.md#recover-actual-orders). The reply must carry the recorded exchange order ID, the client ID and the order's pair, side, price and quantity, and must not show a status that FiroMM knows as closed. The order stays unresolved until a reply that FiroMM can read shows it closed, so **Cancel pending** can need a second click. If MEXC reports a maker-only order with another order type, FiroMM cancels that order, checks that it is closed and only then ends the session with an error. Neither case has been verified against a live exchange.
* If a cancellation cannot be confirmed, FiroMM [asks again for up to three minutes](docs/operator.md#session-monitor) before it reports an unresolved order. It never repeats an order submission. A Biconomy order that was never acknowledged cannot be looked up and is not asked about again.
* If MEXC or NonKYC answers a new order with an HTTP client error such as 400 or 403, FiroMM looks that order up. Once the exchange has reported no such order three times over at least seven seconds, the order is [recorded as rejected](docs/operator.md#recover-actual-orders) and needs no manual closure. If the order exists after all, FiroMM handles it like any other working order. Check open orders on the exchange after any refused order.
* A closed order whose fills cannot be verified no longer has to block the profile for good. After **Check status** has failed for it, the Recovery page offers the phrase `SETTLED` followed by the local ticket ID through [**Verify manually**](docs/operator.md#closed-orders-whose-fills-cannot-be-verified). Check the order's fills and fees on the exchange first. FiroMM keeps the quantity the exchange reported, without trade details, and blocks orders on that exchange until midnight UTC.
* NonKYC trades verify when the exchange's total and fee differ from price times quantity only by rounding to eight decimals, that is by less than 0.00000002 USDT. FiroMM records the exchange's figures. MEXC and Biconomy trades must still match exactly. The fee ceiling allows for the same rounding: a NonKYC fee may exceed the ceiling on the [trade value](docs/operator.md#recover-actual-orders) by up to 0.00000001 USDT per fill.
* If the API key that placed an unresolved MEXC or NonKYC order has expired or been revoked, [save a new key of the same exchange account](docs/operator.md#replacement-api-key). For an order the exchange acknowledged, the new key replaces the saved one only after it has found that order on the exchange. An order that the exchange never acknowledged can be closed with **Verify manually** using any saved trading key of that exchange. A Biconomy order that Biconomy acknowledged still needs the key that placed it.
* **Start real trading**, **Confirm transfer** and **Confirm fills and fees** accept a click only after they have been on screen for one second.
* A confirmed session asks the computer not to sleep when idle. Closing the lid, choosing Sleep or losing power still leaves orders live on the exchange.
* If the paper desk fails, an unresolved real order can still be checked and cancelled from [**Resolve real orders**](docs/operator.md#files-and-recovery). New sessions wait until FiroMM has been restarted with a working paper profile.
* **Stop and cancel** pressed while FiroMM waits for an exchange reply ends the session like any other stop. It ends normally once every order is verified closed, and with the usual warning when cleanup finds something to review, such as an order that somebody else closed. Esc no longer stops a confirmed session.
* A session that midnight UTC cuts short says so when it ends. The line beside **Start real trading** says so beforehand.
* When an exchange has several network addresses and one does not answer, FiroMM gives it half of the request's time and tries the next, alternating between IPv6 and IPv4. Status checks and cancellations on MEXC and NonKYC can then still get through a dead route. Previews and Biconomy requests can still fail as too slow.
* A long session no longer ends with "Desktop interrupted" because the computer's clocks drifted apart a little at a time. A jump of more than three seconds still stops it.
* A MEXC key that may not trade FIRO/USDT is named as the cause. A draft whose next order no longer fits inside **Maximum FIRO held** or **Minimum FIRO held** says so, where it used to ask for a larger order cap or more depth on that side.
* **Your orders** plots verified buy and sell prices alongside the external bid, midpoint and ask. The order cards distinguish working quantities, partial fills, cancellations and confirmed closures.
* NonKYC can retry a slow public clock check once when request capacity permits. The monitor explains scheduled quote replacements and when a check has stopped trading.
* Follow [session performance](docs/operator.md#session-performance) from the first order. Compare P&L against holding with the total change in account value. The receipt shows volumes in FIRO and USDT, fees, order outcomes and the number of individual fills.
* In [**History**](docs/operator.md#real-order-history), choose a completed session to review P&L versus holding at its saved bid, inspect orders, export fills or reuse settings. [**Presets**](docs/operator.md#strategy-presets) still let you compare, save and share named strategies.

**New in 0.15.0**

* A persistent status panel shows the current check, waiting reason or recovery step while you scroll. Its actions use the existing setup, preview and stop controls. Starting a session still requires a separate confirmation.
* **Simple → Provide liquidity** separates **Quote size** from **Session allowance**. Choose a depth share or fixed size, then a finite cap, a budget calculation or **Unlimited session volume**. The sizing summary explains which limits apply.
* The live quote monitor shows remaining FIRO, time since the local submission attempt and last verified order status, distance from a fresh external best price and the next planned check. Cancellation requests remain distinct from verified closure.

**New in 0.13.3**

* **Unlimited** previews now show whether the next orders would fit your inventory and daily turnover limits after either first order fills. Check those estimates before confirming. A zero session cap leaves all other limits in force.
* The desk can keep quoting after a verified fill during an order check. It reconciles the fill and fees, checks balances and reviews the market again before placing a replacement. Unexplained changes still stop the session.
* For **Limit buy** and **Limit sell**, suggestions use your price and quantity to estimate inventory and daily turnover limits. If a change to the spread, price or fee invalidates a budget, review the new amount and choose **Apply size** again.

**Also in the 0.13 series**

* In **Simple → Provide liquidity**, [check balances](docs/operator.md#suggested-settings) to fill missing settings and limits. Rechecking uses the session size you typed or applied. Choose **Suggest from balances** to refresh untouched estimates.
* The desk now explains when the order minimum, available depth, fee ceiling or inventory limits conflict with your draft. Scheduled purchases and sales also handle exact quantity increments correctly.
* MEXC checks both proposed orders against known price and value limits before submitting the first. It checks again before sending the second. Either order can still fill independently.
* The Real and Paper desks share a Firo theme, a mode selector and a stop control in the upper right. Choose the sun or moon to switch between light and dark.
* Follow **Strategy → Limits → Review** in Simple. Before starting, check **Whole session** for the full cap, duration and maximum buy including fees. These limits stay visible while you scroll through the first proposed orders.
* The market view uses the available window width and shows when stale prices will refresh or a failed request will retry. You can still type prices while chart editing is paused.
* [Design a strategy](docs/operator.md#public-order-book) on the public FIRO/USDT chart. Choose **Connect prices** once or enable **Auto-connect** for this exchange. Both require confirmation and work with locked keys. Click a price or drag a draft line. For a two-sided range, try **±2%**, **±5%**, **±10%** or **Recenter**. Only the draft changes.
* In **Simple**, pick a goal and [size from a budget](docs/operator.md#size-from-budget). Review the fee reserve, unused funds, limiting side and any size warnings before selecting **Apply size**.

**Available balances.** Verify eligibility and permissions, then choose **Unlock and check balances**. Setup keeps available FIRO and USDT, unavailable amounts and the age of the last account check above the chart. Unavailable includes order locks and other exchange restrictions. Review and the session monitor show the same information. On thin books, **Review fixed size** takes you to the sizing control without changing the strategy.

**Unlock and confirm.** [Unlock your trading keys once](docs/operator.md#unlocked-trading-keys) for checks, previews and recovery. FiroMM [remembers your settings](docs/operator.md#remembered-settings) for each exchange and strategy. Review restored prices and limits before confirming a new session. **Lock now** discards pending checks. During trading, **Lock setup keys** leaves the session running. Use **Stop and cancel** in the upper right or press **F12** to request cancellation. If a cancellation cannot be confirmed, FiroMM keeps asking for up to three minutes, and the window stays open during that time.

**Session setup.** Set up orders in [Simple or Advanced](docs/operator.md#set-up-and-review-a-session), review the whole session, then follow each order on the [session monitor](docs/operator.md#session-monitor). Both views use the same draft, exchange checks and trading limits.

For **Simple → Provide liquidity**, choose **Check balances** to fill blank settings and review the limits. A positive session cap applies separately to buys and sells. On thin books, select **Fixed size** and check balances again to suggest an order size without the depth cap. Either side can fill on its own. [Size from budget](docs/operator.md#size-from-budget) uses both a USDT buy budget and a FIRO sell inventory because either order can fill first.

**Optional uncapped sessions.** For Provide liquidity, Buyback or Liquidation, enter **0** as the direct FIRO total to remove the cumulative session cap. Each cycle can place up to **Max per order** immediately. Duration, price, available funds, inventory, daily turnover and loss limits still apply. Review shows whether the next orders would fit the inventory and daily turnover limits after either first order fills. Budgets always produce a finite total. [Review the sizing options](docs/operator.md#session-volume-and-thin-markets) before confirming.

**Risk controls since 0.8.0.** All three venues require inventory bounds, a daily turnover cap and a daily loss stop. FiroMM keeps the limits and fill history separate by venue. A running session that measures a breach of the loss stop blocks trading on that exchange for the rest of the UTC day, even if the price later recovers. Setup checks and previews refuse orders during a breach but save nothing, so they pass again if the price recovers, except at a bid that a session saved before its orders were settled. A pending order blocks new sessions on every exchange until recovery is complete. Earlier versions lack the new safeguards. Back up the profile and resolve open orders before upgrading.

**Quote management.** Two-sided range keeps both orders in the queue when prices and sizes still fit. The default refresh tolerance is 10 basis points and the maximum quote age is 180 seconds. Set an optional target FIRO balance to reduce buys above it or sales below it.

An optional price skew moves both range quotes down above the target and up below it. Near an inventory limit, you can allow a single order that moves holdings toward the target. [Quote management](docs/operator.md#quote-management) explains how these controls interact with hard limits.

For earlier MEXC fill checks, run any balance checks, suggestions or tests first. Then enable **Stream private orders and trades** in **Advanced** before previewing. Only a confirmed MEXC session can open that connection. Signed REST checks continue during ordinary disconnects. If MEXC imposes a cooldown, cancellations are blocked until it ends. FiroMM waits out a cooldown that ends within three minutes and then asks again. After a longer one it stops and says for about how long MEXC is refusing requests. Check open orders directly on MEXC.

If an order might still be live, resolve it first. See [balance checks](docs/operator.md#mexc-diagnostics-and-daily-limits) and [order recovery](docs/operator.md#recover-actual-orders) before upgrading. Keep the original profile and journal.

**MEXC diagnostics.** After creating a vault, select MEXC and expand **Diagnostics** in the key access panel. Use **Test MEXC** to check your trading key and account. Once you have entered a strategy, **Test order (no trade)** sends the first proposed order to [MEXC’s test endpoint](https://www.mexc.com/api-docs/spot-v3/spot-account-trade/test-new-order). A pair tests only the bid. A lone quote tests its proposed buy or sell. Neither button can start a session. A successful test cannot verify fills or cancellation. Both actions require an unlocked trading key.

1. Choose **MEXC**, **NonKYC** or **Biconomy** at the top of the Real trading screen. Each exchange keeps [its own draft](docs/operator.md#remembered-settings). Confirm permissions once per exchange each time you unlock the trading keys. If a previous real order is unresolved, the app opens recovery for its exchange first.
2. Select **Set up API keys** in the access panel and create or unlock your [encrypted vault](docs/operator.md#encrypted-api-keys). Choose the trading entry for your exchange, enter the key and secret, then select **Check and save**. FiroMM makes a signed read before saving. It checks exact permissions on MEXC. On NonKYC and Biconomy, verify permissions yourself since the check only confirms read access. Disable transfers and withdrawals. Use a separate key for **Read account**.
3. In **Simple**, start on **Strategy**. Enter your settings, size from a budget, or confirm permissions, [unlock your trading keys](docs/operator.md#unlocked-trading-keys) and select **Suggest from balances**. This reads the market and account to [fill blank fields](docs/operator.md#suggested-settings) across both steps. Choose **Next · Set limits** to review your inventory and [daily limits](docs/operator.md#mexc-diagnostics-and-daily-limits). **Advanced** shows all settings for the strategy, including [quote controls](docs/operator.md#quote-management).
4. With permissions confirmed and the keys unlocked, choose **Preview real orders**. The keys lock after five minutes without input. In **Review**, compare the first proposed orders with the **Whole session** totals beside the countdown. Check the exchange, duration, amounts, fee ceiling and limits. Preview sends no orders. Check the warnings for fixed size or unlimited volume if selected. **Start real trading** stays disabled for one second after it appears. Then click it once before the 60-second countdown ends. This authorizes the entire displayed session. The app rechecks the market before sending orders.
5. Keep the app open and the computer awake. While a confirmed session runs, FiroMM asks the system not to sleep when idle. Closing the lid, choosing Sleep or losing power still stops FiroMM and leaves orders live on the exchange. **Your orders** shows each verified limit against the last external bid, midpoint and ask. A quote for 500 FIRO with **Filled 0 of 500 FIRO** has no reported executions. Check the order status, fills and daily turnover on the [session monitor](docs/operator.md#session-monitor) and the exchange. **Stop and cancel** or **F12** requests cancellation of this session's orders. Verify final fills and open orders on the venue. Review the session receipt or [resolve any outstanding orders](docs/operator.md#recover-actual-orders) before returning to setup. A session that has ended never restarts automatically.

| Mode | Real order behavior |
| --- | --- |
| Limit buy or Limit sell | One limit order. A marketable price can fill immediately. |
| Buyback or Liquidation | Gradually buy or sell a positive target in FIRO. Zero allows a new order each cycle without pacing a total. Each slice is bounded by a price ceiling or floor, per-order quantity and share of the best displayed level. |
| Two-sided range | Quote a bid and ask around the midpoint inside a fixed price range. Set a per-order size and half-width. Choose a depth share or fixed size, with an optional cumulative cap per side. Either side may fill alone. |

MEXC requires exactly `SPOT_ACCOUNT_READ`, `SPOT_DEAL_READ` and `SPOT_DEAL_WRITE`. If MEXC limits the key to chosen trading pairs, FIRO/USDT must be one of them. Automated orders use `LIMIT_MAKER`. NonKYC requires read and trade permissions, which you must verify on the exchange. Its standard limits can take liquidity if the book moves. Confirm that your account agreement covers your location and strategy. See [MEXC terms](https://www.mexc.com/terms) and [NonKYC terms](https://nonkyc.io/legal/terms).

**Biconomy requires [API approval](https://biconomy.zendesk.com/hc/en-us/articles/64969285301017-Biconomy-com-API-Key-Usage-Agreement).** Use only `asset.read`, `spot.read` and `spot.write`. Verify them on Biconomy. Ordinary limit orders can take liquidity. An unacknowledged submission without an exchange order ID requires manual recovery. A nonzero fee triggers cancellation of working orders and pauses trading until you verify its currency against the exchange. If a manually closed order filled, verify the trades and fees before reconciling balances on a later UTC day. See [Biconomy recovery](docs/operator.md#biconomy-recovery).

Use a dedicated account at each venue, with no other bots, orders or transfers. The same local profile tracks each venue separately. It checks individual fills and fees against the order journal and checks balances before new orders. Paper settings and lot protections do not carry over. There is no live arbitrage, leverage, transfer or withdrawal support. Read [limits and recovery](docs/operator.md#real-trading) before enabling trading.

## Paper trading

1. Choose **Paper trading**. Leave Observe selected and choose **Set limits**, **Preview orders**, then **Start**. Observe never fills. The initial 1,000 USDT includes FIRO valued at the starting midpoint. Selling that FIRO into the simulated bids costs fees and consumes depth, so marked equity starts slightly lower.
2. Choose **Stop and cancel bot orders**, then **New simulation** and **Protected range** to see simulated partial fills. A new simulation starts a separate virtual portfolio and retains the old journal.
3. To simulate a gradual sale or purchase, choose [Liquidation or Buyback](docs/operator.md#liquidation-and-buyback). Set the amount, duration, price limit and maximum share of visible depth. These strategies can finish with some or all of the target unfilled.
4. Select **Emergency stop** in the upper right or press **F12** to stop the simulation and disconnect public prices. Check the paper Orders tab until reconciliation finishes. No stop sells your inventory.

To return to **Real trading**, stop the simulation and disconnect any public feed, then select **Real trading** in the header. If you reopen an unfinished simulation, the app shows the saved paper session first unless a real order needs recovery. If the paper desk itself cannot start, FiroMM shows that error first. When a real order is unresolved and this FiroMM holds the profile, the header button then reads **Resolve real orders**. If another FiroMM holds the profile or the profile cannot be locked, nothing is offered.

For [live paper trading](docs/operator.md#live-prices), use **Public prices** in the bottom bar. Choose **MEXC** or **NonKYC**, then **Connect**. Public prices need no key. Choose **Compare** to monitor both books in Scanner without starting a strategy. **Read account** uses a dedicated read-only key from the [encrypted vault](docs/operator.md#encrypted-api-keys) for the connected venue. NonKYC public data was checked on the exchange. Private account tests used synthetic responses.

Read the [operator guide](docs/operator.md) for replay, safeguards, accounting and recovery. The [capability matrix](docs/capabilities.md) distinguishes venue documentation from fixture assumptions. See the [synthetic comparison](docs/simulation.md) and [decision log](docs/decisions.md) for evidence and limits.

## Validation

```sh
uv run --locked python -m unittest discover -v
uv run --locked ruff check firomm tests tools
uv run --locked ruff format --check firomm tests tools
uv run --locked python -m tests.simulation
git diff --check
git diff --cached --check
```

The whole suite refuses name lookups and connections that leave this computer. The Qt tests also select the offscreen platform, run the actual single-writer worker in disposable profiles and deny Python sockets and DNS. The report command prints Markdown. Compare its output with `docs/simulation.md` or redirect to a separate file.

## Privacy policy

A new profile starts offline. The desk sends no telemetry. Local desktop alerts omit the exchange, order details and balances.

If you enable **Auto-connect** for an exchange, the real desk requests its public prices whenever you open that exchange in setup, including on startup. Choose **Disconnect** to turn it off. Confirming **Connect prices** in Real trading or **Connect** in Paper trading requests public prices from the selected exchange, or both in Compare mode. A connection can retry until disconnected.

In setup, **Unlock and check balances** sends a signed request with the selected API key. Confirming permissions after unlocking also starts this check. **Check and save**, **Check saved key**, **Suggest from balances**, **Read account** and other private **Real trading** actions send the selected API key and signed requests to that exchange. Trading can also send prices, quantities, order IDs and cancellations. With private updates enabled, the app requests a temporary MEXC listen key and receives account-wide order and trade events. It filters for FIRO/USDT locally. Neither the stream frames nor the listen key are written to the journal. The secret stays local.

The unencrypted order journal contains financial history, including exchange trade identifiers, fees, balances, transfer confirmations, risk limits, completed session settings, saved valuation bids and verified executions retained during incomplete recovery. API keys stay in the separate encrypted vault. The app keeps unlocked trading keys in memory until they [lock again](docs/operator.md#unlocked-trading-keys). A running session retains its own key until it finishes. Real trading saves drafts, preferences and named strategies as plain text in `real-drafts.json`, `real-preferences.json` and `real-presets.json`, without credentials. Locking the keys leaves local history accessible. Strategy files contain numeric settings that can reveal holdings. A suggested inventory target may equal the exact FIRO balance. When exporting a range with a target, choose whether to omit the target and its price skew or keep the complete strategy. Review the remaining numbers before sharing. Keep the profile and exported CSV or strategy files private. See the privacy policies of [MEXC](https://www.mexc.com/privacypolicy), [NonKYC](https://nonkyc.io/legal/privacy) and [Biconomy](https://biconomy.zendesk.com/hc/en-us/articles/64969195720473-Biconomy-com-Privacy-Policy). The build service receives release artifacts, never your profile or vault.

## Desktop builds

Download the ZIP for your platform and `SHA256SUMS` from the [latest release](https://github.com/reubenyap/firomm/releases/latest). Run the command below in your download folder and compare the result with the entry for your ZIP in `SHA256SUMS`. If the hashes differ, discard the ZIP.

| Platform | Check the SHA-256 hash | Launch |
| --- | --- | --- |
| Windows x64 | In PowerShell, run `Get-FileHash -Algorithm SHA256 .\FiroMM-Windows-x64.zip` | Extract the entire ZIP, then open `FiroMM.exe` in the `FiroMM` folder. |
| macOS 14 or later on Apple silicon | In Terminal, run `shasum -a 256 FiroMM-macOS-arm64.zip` | Extract the ZIP and open `FiroMM.app`. |

Checksums help detect a corrupted download. They do not establish publisher identity. See `THIRD-PARTY-NOTICES.txt` for the bundled dependencies and their licenses.

To uninstall, quit the desk and delete the extracted Windows folder or Mac app. Your [local profile](docs/operator.md), encrypted vault, exports and recordings remain on disk. Back up anything you need before removing them separately. Deleting a local key does not revoke it on the exchange.

### Prepare a release

[GitHub Actions](https://github.com/reubenyap/firomm/actions/workflows/desktop.yml) runs the offline suite on Windows x64 and Apple silicon for pull requests to `main`, pushes to `main`, and version tags. For a one-off build, choose **Actions > Desktop builds > Run workflow** and select a branch. Each runner builds a native ZIP, extracts it and launches the packaged application offscreen with a disposable profile.

The maintainer, [@reubenyap](https://github.com/reubenyap), reviews outside contributions and creates version tags. After the intended commit passes on `main`, push a tag matching the version in `pyproject.toml`. The workflow creates a draft with both tested ZIPs, dependency notices and checksums. Follow the [release checklist](docs/releases.md) before publishing.

### Build locally

Use a native 64-bit Python on Windows x64 or an Apple silicon Mac. The locked Qt wheels require macOS 14 or later. The current [cryptography dependency](https://cryptography.io/en/latest/changelog/#v49-0-0) no longer supports Intel Macs.

```sh
uv sync --locked --no-build --managed-python --python 3.11.15
uv run --locked --offline python tools/build_release.py
```

The ZIP goes in `dist/`. Move any previous ZIP of the same name before rebuilding. The packaging script uses a temporary PyInstaller specification and preserves other builds. On Windows it also excludes the unused TUIO plugin and native Qt Network DLL.
