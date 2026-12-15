SDA Scanner

<!-- vercel production deploy trigger 2026-09-23 08:xx; bounded CLI timeout -->

<!-- V30 state bridge: 2026-09-23 -->

## REAL blockchain accounting

The read-only accounting workflow compares every router transaction's explorer
logs with its canonical RPC receipt and block. Verified transaction evidence is
cached in GitHub Actions artifacts for at most 90 days; missing, expired,
corrupt, incomplete or reorganized evidence is refetched and reverified.
Incomplete evidence never implies zero proceeds.

The workflow publishes a new accounting snapshot only after both BOT and
wallet reconciliation are complete. Failed rebuilds leave the previous
snapshot intact, publish degraded sync health, and retain diagnostics as
workflow artifacts. The worker and REAL BUY admission require fresh matching
snapshot and sync health; Swing SELL V2 remains independent of that sync.
Telegram labels current versus last-verified stale accounting. A worker
heartbeat alone does not establish SELL protection.

The workflow waits for an approved worker supporting the health gate before
publishing, so the normal CI/watchdog rollout must complete first.

## REAL SELL V2: stagnant profit

`MAX_HOLD_STAGNANT_PROFIT` is a shadow observation, never a REAL exit.
Only Swing SELL V2 can initiate a normal automatic REAL sale. The
shadow signal requires a positive mark,
72 hours of age, and less than 1 percentage point of improvement over the
last 24 hours. At least 75% of the window must be covered by fresh samples;
gaps over 30 minutes do not count. The reference price and scanner trend
must be at most 300 seconds old. Missing required trend data, bullish
momentum or recovery, an active SELL intent, partial TP and armed trailing
all block the shadow signal.

The REAL position stores time-bounded price/PnL observations and the latest
64 shadow evaluations. No PAPER state is used. There is no history backfill:
existing positions start with no eligible history until the worker collects it.
The worker does not request an executable quote, approve, sign or broadcast
on a V2 HOLD. A historical pending max-hold intent requires separate
reconciliation; it is not replayed or cancelled. The separate read-only
preflight may explicitly request a diagnostic quote to estimate net proceeds.

For read-only diagnostics on Linux, run from a current state checkout:

```bash
REAL_TRADING_ENABLED=false REAL_TRADING_DRY_RUN=true python -m tools.real_max_hold_preflight
```

Each JSON line reports one REAL position's source, age, gross and estimated
NET exit PnL, history coverage, trend and decision blockers. A null value means
the corresponding data could not be established. This command never writes
state, signs or broadcasts transactions, or contacts Telegram.

## REAL BUY market-source outages

Both collectors use the PinetSwap Supabase `public.token_transactions` feed.
Transient failures use bounded retries with jitter. A long `Retry-After` is
honored across scans without blocking the scan loop. Failure diagnostics store
the response status, server, Ray ID and safe proxy/error codes, not raw bodies
or credentials. An HTTP success is not sufficient: the market collector must
see a valid recent trade before publishing healthy data. Each scan resets its
BUY availability flag; existing wallet, signal and capacity gates still apply.

### Independent fallback proposal (disabled)

Run a separate read-only indexer using confirmed PinetSwap pool `Swap` logs
from an independently operated Sidra RPC, with `https://node.sidrachain.com`
as an initial validation endpoint. Reuse the ABI decoding in the liquidity
scanner, discover and verify the covered pools and token decimals, and use
receipts and block timestamps to reconstruct `token_transactions` rows:
hash, token, direction, participants, SDA price, SDA volume and timestamp.
Do not treat router-level sender/recipient as user wallet addresses without
verifying receipt semantics. Preserve unique log identity, reconcile reorgs,
and handle duplicate, multi-pool, multi-hop and non-WSDA routes explicitly.

Before enabling BUY fallback, compare both feeds in shadow mode over an
overlapping production period. Verify coverage and lag against the confirmed
chain tip; compare per-swap values and both 1h/4h flow and whale aggregates;
check that admission decisions match. Test provider limits, gaps and outage
recovery. Unverified coverage, excessive lag, ambiguous mappings or mismatch
must keep REAL BUY closed. A SELL reference quote is not a transaction feed.
