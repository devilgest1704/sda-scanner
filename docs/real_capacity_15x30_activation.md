# REAL capacity expansion: staged 15 x 30 SDA profile

## Scope and activation boundary

The code supports the requested target profile:

- Maximum REAL BOT positions: **15**
- Standard REAL BUY size: **30 SDA**
- Aggregate REAL BOT capital cap: **450 SDA**

This change activates the requested 15-position production profile after the
blocking REAL CI passes and the watchdog replaces the pinned worker. The
workflow sets `REAL_CAPACITY_EXPANSION_ENABLED: "true"`; the runtime profile
resolves to 15 positions / 30 SDA / 450 SDA. The current worker remains on its
old approved SHA until the controlled rollout completes.

The only activation switch is the environment entry
`REAL_CAPACITY_EXPANSION_ENABLED` in
`.github/workflows/scanner_v18.yml`. It must remain `"false"` until the user
gives separate explicit approval for the 450 SDA risk limit. When enabled,
the config resolves to exactly 15 positions and 450 SDA, regardless of the
legacy `REAL_MAX_OPEN_POSITIONS` and `REAL_TRADING_CAPITAL_SDA` workflow
values. BUY size and all other limits remain unchanged.

## Current production baseline at implementation time

Read-only main/worker evidence:

| Parameter | Active value |
|---|---:|
| Maximum positions | 10 |
| BUY size | 30 SDA |
| Capital cap | 300 SDA |
| Open REAL BOT positions | 10 |
| Pending ledger BUY reservations | 0 |
| Remaining position cost basis | 280 SDA |
| Nominal cap headroom before native-balance gate | 20 SDA |
| Free position slots | 0 |
| SELL V2 protection | ACTIVE |
| Wallet/accounting sync | DEGRADED |

The 280 SDA figure is the sum of remaining position cost basis
(20 + 20 + eight positions at 30), not position count multiplied by BUY size.
Admission also includes pending BUY reservations. Native SDA and all wallet
reconciliation requirements remain independent safety gates. Because the
current wallet/accounting sync is DEGRADED, nominal headroom is not a verified
BUY allowance and REAL BUY must remain fail-closed.

## Admission semantics

The existing admission path remains authoritative:

- Open REAL BOT positions plus pending BUY reservations must be below the
  configured position maximum before a new position is considered.
- Remaining cost basis of open BOT positions plus pending BUY reservations
  plus the proposed 30 SDA BUY must not exceed the configured capital cap.
- Pending reservations consume both position and capital capacity.
- The existing verified wallet reconciliation, fresh qualifying signal,
  valid lane, market freshness, executable quote, sufficient native SDA,
  duplicate-token prevention, idempotency, claim fencing, and execution checks
  are unchanged.
- Manual/external assets are not counted as BOT deployed capital.
- Indicative marks do not authorize BUY or SELL.
- No historical signal is replayed after recovery.

The SELL V2 loop iterates the complete open-position mapping and has no
10-position slice. SELL thresholds, intents, signing and execution are not
changed.

## Activation and production rollout

1. Inspect the latest `main` SHA and confirm its
   `real-bridge-tests.yml` run on a push to main completed successfully.
2. Confirm `real_worker_status.json` reports the approved code SHA,
   `code_integrity=OK`, `worker_code_approval=APPROVED`, and exactly one
   active scanner workflow run. Do not manually restart or run a second
   executor.
3. Confirm a fresh, approved SELL cycle trace that matches the worker SHA
   and runtime position set. Require 100% evaluation coverage, zero skipped
   positions, zero RPC failures, no pending SELL intent, and successful
   per-position wallet-balance verification. The SELL trace is the live
   position proof; an accounting snapshot mismatch cannot manufacture an
   open position or invalidate a separately verified SELL cycle.
4. Confirm a fresh direct RPC native SDA balance, exact remaining cost basis
   for every open runtime position, pending BUY reserves, and cap headroom.
   A known FULL WALLET-only degradation or an unresolved proceeds amount for
   an already-closed manual disposal may leave accounting/valuation DEGRADED,
   but must not block admission when live SELL coverage and native SDA proof
   are complete. Stale blockchain snapshots may support BUY admission only
   while their age is at most 20 minutes; older snapshots fail closed. Generic
   RPC failures, stale SELL evidence, unresolved SELL intents, or any
   open-position balance mismatch also remain fail-closed.
5. Confirm the verified REAL BOT position count, remaining cost basis,
   pending BUY reservations/claims, native SDA balance, no conflicting BUY
   or SELL intent, and active SELL V2 protection.
6. Run the following read-only local preflight in the pinned worker checkout.
   It reads ledger/sync files and performs the existing read-only native SDA
   balance check; it does not prepare, sign, or broadcast a transaction:

   ```bash
   python - <<'PY'
   import json
   import real_trader
   import real_trading_config as cfg
   from tools.real_buy_pipeline import _capacity
   state = real_trader.load_state()
   health = json.load(open("real_accounting_sync_health.json", encoding="utf-8"))
   snapshot = json.load(open("real_accounting_state.json", encoding="utf-8"))
   worker = json.load(open("real_worker_status.json", encoding="utf-8"))
   ok, reason, details = _capacity(state, health, snapshot, worker)
   print({
       "max_positions": cfg.MAX_OPEN_POSITIONS,
       "buy_size_sda": cfg.position_sda(),
       "capital_cap_sda": cfg.TRADING_WALLET_CAPITAL_SDA,
       "positions": len(state.get("positions", {})),
       "pending_buy_reservations": len(state.get("pending_buys", {})),
       "deployed_cost_basis_sda": str(real_trader.deployed_cost_basis(state)),
       "capacity_preflight": reason,
       "details": details,
   })
   assert cfg.REAL_CAPACITY_EXPANSION_ENABLED is True
   assert cfg.MAX_OPEN_POSITIONS == 15
   assert cfg.TRADING_WALLET_CAPITAL_SDA == 450
   assert cfg.position_sda() == 30
   assert ok, reason
   PY
   ```

   A successful capacity preflight is not a BUY authorization; the normal
   signal, quote, market, lane, and execution gates still apply.
6. This PR changes only the activation switch plus the scoped BOT evidence
   checks and their regression tests. Run the full blocking Ubuntu REAL CI and
   merge only after all required checks are green. The existing worker-code
   pin and watchdog are the only rollout path. Do not dispatch a second worker
   or force a restart.
8. Verify the new worker reports 15 / 450 / 30 and the approved SHA. Telegram
   should then show REAL positions as X/15, REAL capital as verified
   deployed / 450 SDA, available capital after pending reservations and
   native-balance limits, and next BUY 30 SDA. Admission must still display
   UNVERIFIED / DATA STALE / POSITION LIMIT / CAPITAL LIMIT / NO QUALIFYING
   SIGNAL as applicable; do not infer READY from capacity alone.

## Rollback

1. Revert the activation workflow value to
   `REAL_CAPACITY_EXPANSION_ENABLED: "false"` in a separate rollback PR.
2. Require the same full blocking Ubuntu REAL CI gate to pass.
3. Let the existing watchdog observe the approved code SHA change and perform
   its normal single-worker controlled replacement. Do not force-restart or
   launch a second executor.
4. Verify worker status reports 10 positions / 300 SDA / 30 SDA and check
   Telegram capacity/admission status. Existing positions above 10, if any,
   remain managed by SELL V2; rollback does not liquidate or modify them.

## Safety assertions

- Production activation is requested and enabled by this PR; rollout is gated by full REAL CI and the existing watchdog.
- The scanner workflow explicitly enables the 15 / 450 / 30 profile.
- The legacy fallback remains 10 / 300 / 30 when the switch is disabled.
- The active target profile is exactly 15 / 450 / 30.
- Existing cost-basis accounting, pending reservations, ownership isolation,
  BUY strategy, SELL V2, signing, and transaction execution are unchanged.
- Tests use mocked/in-memory state only. No test sends a blockchain
  transaction.
