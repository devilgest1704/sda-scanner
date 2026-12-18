# REAL capacity expansion: staged 15 x 30 SDA profile

## Scope and activation boundary

The code supports the requested target profile:

- Maximum REAL BOT positions: **15**
- Standard REAL BUY size: **30 SDA**
- Aggregate REAL BOT capital cap: **450 SDA**

This is a staged configuration, not a production activation. The production
worker workflow explicitly sets `REAL_CAPACITY_EXPANSION_ENABLED: "false"`.
Merging this implementation therefore keeps the approved 10 positions /
30 SDA / 300 SDA profile active.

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

## Activation procedure — requires separate explicit approval

Do not perform these steps as part of this implementation.

1. Obtain explicit approval to raise the REAL risk cap from 300 to 450 SDA.
2. Before activation, inspect the latest `main` SHA and confirm its
   `real-bridge-tests.yml` run on a push to main completed successfully.
3. Confirm `real_worker_status.json` reports the approved code SHA,
   `code_integrity=OK`, `worker_code_approval=APPROVED`, and exactly one
   active scanner workflow run. Do not manually restart or run a second
   executor.
4. Confirm a fresh wallet sync and matching blockchain snapshot hash;
   accounting health and BOT reconciliation must be verified, not degraded.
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
   ok, reason, details = _capacity(state, health)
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
7. In a separate activation PR, change only
   `REAL_CAPACITY_EXPANSION_ENABLED: "false"` to `"true"` in the scanner
   workflow. Run the full blocking Ubuntu REAL CI and merge only after all
   required checks are green. The existing worker-code pin and watchdog are
   the only rollout path. Do not dispatch a second worker or force a restart.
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

- Production activation is **NOT PERFORMED** by the implementation PR.
- The scanner workflow explicitly pins the expansion flag OFF.
- The default configuration remains 10 / 300 / 30.
- The opt-in profile is exactly 15 / 450 / 30.
- Existing cost-basis accounting, pending reservations, ownership isolation,
  BUY strategy, SELL V2, signing, and transaction execution are unchanged.
- Tests use mocked/in-memory state only. No test sends a blockchain
  transaction.
