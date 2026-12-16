# FIRO/USDT venue capabilities

Updated 16 December 2026. The paper engine never sends orders. **Real trading** is a separate opt-in FIRO/USDT spot client. See [operation and recovery](operator.md#real-trading). Biconomy remains offline.

| Spot venue | Advertised or reported | Tested here | Permitted in this release |
|---|---|---|---|
| MEXC · `FIROUSDT` | [Spot pair](https://www.mexc.com/exchange/FIRO_USDT). Availability is checked at connection. | Public Protobuf depth and prints, REST bridge, optional signed account reads | Authorized operators can separately enable spot limit orders and individual cancellation. No cross-market execution or live recording. |
| Biconomy.com · `FIRO_USDT` | [V3](https://biconomy.zendesk.com/hc/en-us/articles/57902268201497-Biconomy-com-API-Documentation-Update-Announcement) describes LIMIT and MARKET. Current pair status unverified. | V3 metadata, base and quote minimums and full REST depth responses | Fixtures and permitted local files. No API approval supplied. |
| NonKYC.io · `FIRO/USDT` | [REST v2](https://api.nonkyc.io/openapi.json) and [WebSocket](https://api.nonkyc.io/wsapi.json) publish market rules, depth and trades. | Public FIRO/USDT metadata, depth and subscription snapshots on the exchange. Synthetic deltas, trade updates and signed account reads in tests. | Authorized users may opt into prices, account reads or separate real spot limit orders and cancellation. No live recording or redistribution. Check [terms](https://nonkyc.io/legal/terms) before use. |

Public data checks and documentation do not verify trading permissions or private API compatibility. All private and funded order tests used local fakes. The per-venue order clients read the current instrument rules, fees, free balances, existing orders and best levels. There are no withdrawal, transfer, bulk cancellation, futures or cross-exchange order routes.

## Synthetic rules

The [version 1 fixture](../firomm/fixtures/spot.v1.json) defines these values. They are experiment inputs, unsuitable for funded trading. Starting fee assumptions are 20 bp per side in USDT. For MEXC and Biconomy the fixture represents that rate as a fraction of 0.002. NonKYC's example 0.2 is a percent and divides by 100. The strategy uses the operator's simulated ceiling.

| Venue | Price tick (USDT) | Step (FIRO) | Minimum (FIRO) | Minimum (USDT) | Simulated native FIRO withdrawal cost (FIRO) |
|---|---:|---:|---:|---:|---:|
| MEXC | 0.0001 | 0.01 | 0.1 | 1 | 0.01 |
| Biconomy | 0.0001 | 0.0001 | 1 | 1 | 0.03 |
| NonKYC | 0.00001 | 0.0001 | 0.1 | 1 | 0.02 |

For a prefunded route, the simulated manual restoration allowance covers at least the source network's FIRO charge valued at the source ask. The same named network must allow withdrawal at the buy venue and deposit at the sell venue. A missing network, unknown fee or disabled status blocks the route. Spark is unavailable. Native FIRO metadata supplies no evidence of Spark compatibility. The scanner deducts this allowance once from projected surplus. No transfer takes place.

## Rules and gaps

**MEXC.** The [User Agreement](https://www.mexc.com/terms) lists Malaysia among prohibited jurisdictions and restricts copying, storage and commercial reuse. [Automation restrictions](https://www.mexc.com/announcements/article/why-mexc-restricts-automated-trading-17827791531135) cover unauthorized bots and arbitrage. Written clearance for cross-market strategies is absent. Eligibility and the actual FIRO filters would need verification in an authorized environment. The official [default symbols](https://www.mexc.com/api-docs/spot-v3/market-data-endpoints/api-default-symbol), [exchange information](https://www.mexc.com/api-docs/spot-v3/market-data-endpoints/exchange-information) and [depth](https://www.mexc.com/api-docs/spot-v3/market-data-endpoints/order-book) pages give IP weights of 1, 25 and 3 respectively. The reader checks pair membership, active two-sided spot trading and LIMIT and LIMIT_MAKER support. Base and quote precision set increments, `baseSizePrecision` and `quoteAmountPrecision` set minimum quantity and value. The simulator does not enforce maximum order value or venue price bands.

The adapter consumes the [decoded public aggregate depth fields](https://www.mexc.com/api-docs/spot-v3/websocket-market-streams/diffdepth-stream). The [wire decoder](../firomm/mexc_wire.py) uses a subset of the [official Protobuf schemas](https://github.com/mexcdevelop/websocket-proto) for depth and [trades](https://www.mexc.com/api-docs/spot-v3/websocket-market-streams/trade-streams). Following the [MEXC sequencing guide](https://www.mexc.com/api-docs/spot-v3/websocket-market-streams/how-to-properly-maintain-a-local-copy-of-the-order-book), it buffers updates, waits for a sufficiently recent snapshot, discards versions already included and bridges the first overlapping range. Further ranges must start exactly one after the previous end. A gap invalidates the local book until rebuilt. After the initial bridge, a single background REST request checks quiet depth or samples the clock while WebSocket messages continue. Only an identical snapshot of the same version can renew a quiet book. The reader ignores a snapshot ahead of or behind the stream, or superseded by an update during the request. The original freshness deadline still applies. Conflicting data for the same version forces a rebuild. Delayed trades cannot fill orders that arrived after the estimated trade time.

MEXC uses HTTPS at `api.mexc.com` and public WebSocket messages at `wbs-api.mexc.com`. The real client separately verifies [key permissions](https://www.mexc.com/api-docs/spot-v3/spot-account-trade/query-api-key-info) and [allowed markets](https://www.mexc.com/api-docs/spot-v3/spot-account-trade/user-api-default-symbol). It uses [new order](https://www.mexc.com/api-docs/spot-v3/spot-account-trade/new-order), [query order](https://www.mexc.com/api-docs/spot-v3/spot-account-trade/query-order) and [cancel order](https://www.mexc.com/api-docs/spot-v3/spot-account-trade/cancel-order) for FIROUSDT. Manual orders use LIMIT and automated orders require LIMIT_MAKER. The client requests `CANCEL_TAKER`. MEXC also requires a strategy group for self-trade prevention. Do not assume this protects related accounts. Local request budgets are shared only within a process.

**Biconomy.com.** The [2 December 2026 agreement](https://biconomy.zendesk.com/hc/en-us/articles/64969285301017-Biconomy-com-API-Key-Usage-Agreement) requires approval and excludes regular users. No shared key may substitute for approval. The [V3 reference](https://github.com/BiconomyOfficial/APIDocs) gives 20 requests per second per IP for each of symbols, depth and recent trades. Separate `minQuantityBase` and `minQuantityQuote` fields constrain both dimensions. The synthetic model also honors `minQuantity`. Incremental messages lack a verified continuity contract here, so only complete snapshots are accepted. Price protection, transaction ID uniqueness and stability, and settlement fee currency remain unverified. A missing cancellation ID can target every order for a symbol. No such message can be constructed by the simulator.

**NonKYC.io.** Public checks on 15 December 2026 found an active FIRO/USDT market, tick 0.00001 USDT, step 0.0001 FIRO, minimum quantity field 0 and minimum quote value 1 USDT. Live mode reads these fields anew and rejects a paused, one-sided or unsupported market. The fixture above has a different minimum quantity. The paper broker simulates order instructions without assuming NonKYC would accept them.

The reader uses HTTPS GETs to `api.nonkyc.io` for time, market information and depth, plus public order book and trade subscriptions to `ws.nonkyc.io`. It tracks up to 100 levels per side. A new snapshot starts the sequence. The first retained depth update may jump forward under the [WebSocket contract](https://api.nonkyc.io/ws.html). Subsequent updates must increment by one. Sizes replace absolute levels, zero removes a level, and a gap restarts the subscriptions. Historical trades never fill orders. WebSocket ping and pong monitor the connection. During quiet periods a matching REST snapshot can renew the book. One background request at a time checks depth, rules or the clock while WebSocket updates keep arriving. A newer book supersedes a pending confirmation. After a simulated taker fill, the engine refuses older sequences even after restart. If the exchange resets its numbering, stop and start a new paper session. The local REST ceiling is 25 requests per 10 seconds across both NonKYC readers. Server limits can be lower.

The separate NonKYC account reader signs fixed GETs for balances, trading fees, active standard orders and spot trades. Fees arrive as percentages and are divided by 100. The separate trading client signs v2 createorder, getorder and cancelorder requests. It submits only strict standard limits with a client ID. It blocks existing standard and trigger orders except the matching range bid. NonKYC may execute limits immediately. There is no verified permission lookup or post-only guarantee. Private NonKYC compatibility, actual account permissions and transfer networks remain unverified.

Feed clocks track confirmations in monotonic seconds. The MEXC reader withholds the first book until a depth update covers the next version. A delayed update expires two seconds after its estimated source time at the latest. A heartbeat cannot extend this deadline. A quiet trade tape does not stale a fresh book. Each venue shares its own rate-limit cooldown across public and private reads. The desk caps each Retry-After instruction at 24 hours, including HTTP dates and WebSocket handshake refusals. Event timestamps use UTC milliseconds. Replays use advancing simulation time for freshness.

## Local replay format v1

Use UTF-8 JSON Lines, one object per line up to 64 KiB. The following two records illustrate a single-book file. Start all desired venues with full snapshots at the same instant for a multi-book experiment.

```jsonl
{"v":1,"kind":"book","venue":"MEXC","at":1796083200000,"seq":1,"healthy":true,"reason":"","bids":[["0.5499","1000"]],"asks":[["0.5501","1000"]]}
{"v":1,"kind":"trade","venue":"MEXC","at":1796083201000,"side":"sell","price":"0.5410","qty":"4"}
```

Venue names are `MEXC`, `Biconomy` or `NonKYC`. All prices and quantities are positive decimal strings on the fixture increments. Time may tie but never regress. Supply at most one snapshot per venue per millisecond. Each book is a complete external snapshot with a strictly increasing per-venue sequence, independent of underlying exchange delta numbers. An unhealthy snapshot has a ladder unavailable for pricing, `healthy: false` and one of `disconnect`, `gap` or `throttled`. Trade side names the aggressor. Other event types, duplicate fields and extra fields are rejected. Use local files on a local volume, away from cloud-sync and network mounts.

The following command creates 500 synthetic events at a new local path, with explicit permission for these fixtures. It refuses to overwrite an existing file.

```sh
python -c "from itertools import islice; from firomm.venues import demo, record; record('paper.jsonl', islice(demo(), 500), permitted=True)"
```

The demo starts at 0.5500 USDT, publishes three snapshots per second and supplies periodic aggressive prints. These sparse prints deliberately stress fills between snapshots. They do not model the entire intervening order flow. The cross-venue price difference appears at seconds 20 and 50 of each 120-second cycle, with opposite directions. NonKYC disconnects from seconds 90 through 93. Profit and execution statistics on this tape carry no forecast value.
