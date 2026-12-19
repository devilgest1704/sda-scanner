"""Idempotent import of blockchain-confirmed manual REAL BUYs.

The accounting snapshot is read-only evidence. This module never signs or sends
transactions; it verifies the wallet, chain, snapshot freshness, transaction
receipt and current token balance before adding a missing position.
"""
from __future__ import annotations

import fcntl
import json
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

import real_accounting_health

ACCOUNTING_FILE = Path("real_accounting_state.json")
ACCOUNTING_URL = "https://api.github.com/repos/devilgest1704/sda-scanner/contents/real_accounting_state.json"
LOCK_FILE = Path("/tmp/sda-real-wallet-reconciliation.lock")
MAX_SNAPSHOT_AGE_SECONDS = 20 * 60
CHAIN_ID = 97453


def _stamp(value):
    try:
        result = datetime.fromisoformat(str(value))
        if result.tzinfo is None:
            return None
        return result.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def snapshot_health(snapshot, now=None, max_age=MAX_SNAPSHOT_AGE_SECONDS):
    now = now or datetime.now(UTC)
    if not isinstance(snapshot, dict) or snapshot.get("schema_version") != 1:
        return False, "accounting snapshot missing or unsupported"
    generated = _stamp(snapshot.get("generated_at"))
    if generated is None:
        return False, "accounting snapshot generated_at missing or invalid"
    age = (now - generated).total_seconds()
    if age < 0:
        return False, "accounting snapshot timestamp is in the future"
    if age > max_age:
        return False, f"stale blockchain snapshot ({int(age)}s old)"
    if int(snapshot.get("chain_id") or 0) != CHAIN_ID:
        return False, "accounting snapshot chain mismatch"
    if not snapshot.get("wallet"):
        return False, "accounting snapshot wallet missing"
    if snapshot.get("pagination_exhausted") is not True:
        return False, "blockchain history pagination incomplete"
    if str(snapshot.get("bot_reconciliation_status") or "").upper() != "COMPLETE":
        return False, "blockchain reconciliation incomplete"
    if snapshot.get("bot_unresolved_transactions"):
        return False, "unresolved blockchain transactions remain"
    validation = snapshot.get("validation")
    if not isinstance(validation, dict):
        return False, "blockchain accounting validation missing"
    if validation.get("all_pagination_exhausted") is not True:
        return False, "blockchain history pagination incomplete"
    if validation.get("detail_fetch_errors"):
        return False, "blockchain transaction detail fetch errors"
    if validation.get("log_fetch_errors") != {}:
        return False, "blockchain transaction log evidence incomplete"
    if validation.get("unmatched_sell_count") != 0:
        return False, "BOT accounting has unmatched SELL transactions"
    if validation.get("router_evidence_verified") is not True:
        return False, "blockchain transaction evidence unverified"
    if validation.get("cash_reconciliation_zero") is not True:
        return False, "wallet cash reconciliation mismatch"
    if validation.get("ledger_loaded") is not True:
        return False, "REAL accounting ledger not loaded"
    if validation.get("native_balance_verified") is not True:
        return False, "native wallet balance is not verified"
    # BOT admission/reconciliation depends on verified BOT-owned token quantities.
    # A separately classified EXTERNAL/MANUAL/DUST balance mismatch keeps FULL
    # WALLET valuation unverified, but must not invalidate an otherwise complete
    # BOT ledger. Legacy snapshots without the scoped field retain the strict
    # all-wallet check for backwards compatibility.
    bot_balances_verified = validation.get("bot_wallet_balances_verified")
    if bot_balances_verified is None:
        bot_balances_verified = validation.get("wallet_balances_verified") is True
    if bot_balances_verified is not True:
        return False, "BOT wallet token balances are not verified"
    # BOT accounting/balance evidence is independent from token valuation.
    # A verified lower bound proves the BOT-owned balances; unpriced positions
    # keep capacity degraded but must not hide a valid accounting snapshot.
    if snapshot.get("bot_portfolio_value_lower_bound") is not True:
        return False, "verified BOT wallet-balance lower bound missing"
    if not isinstance(snapshot.get("open_positions"), list):
        return False, "blockchain open positions missing"
    if not isinstance(snapshot.get("buy_transactions"), list):
        return False, "confirmed BUY transaction list missing"
    return True, None


def bot_admission_health(snapshot, health, worker, now=None, max_age=MAX_SNAPSHOT_AGE_SECONDS):
    """Validate BOT-only admission evidence without requiring FULL WALLET completion."""
    now = now or datetime.now(UTC)
    healthy, reason = snapshot_health(snapshot, now=now, max_age=max_age)
    if not healthy:
        return False, "BOT_SNAPSHOT_INVALID:" + str(reason)
    healthy, reason = real_accounting_health.sync_health(snapshot, health, now, max_age)
    if not healthy:
        return False, "BOT_SYNC_INVALID:" + str(reason)
    if not real_accounting_health.worker_ready(worker, now, max_age=15 * 60):
        return False, "REAL_WORKER_NOT_APPROVED_OR_FRESH"
    sync_status = str(worker.get("botWalletSyncStatus") or worker.get("syncStatus") or "").upper()
    sync_error = (worker.get("botWalletSyncError") if worker.get("botWalletSyncStatus")
                  else worker.get("lastSyncError"))
    if sync_status == "DEGRADED":
        # Legacy workers may only expose aggregate syncStatus. Accept its known
        # FULL WALLET-only degradation, never a BOT-scope balance/evidence error.
        if (sync_error != "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE"
                or health.get("full_wallet_reconciliation_status") != "INCOMPLETE"
                or health.get("bot_reconciliation_status") != "COMPLETE"):
            return False, "REAL_BOT_SYNC_DEGRADED"
    elif sync_status != "FRESH":
        return False, "REAL_BOT_SYNC_NOT_FRESH"
    generated = _stamp(snapshot.get("generated_at"))
    bot_synced = _stamp(worker.get("lastSuccessfulBotWalletSync"))
    if (generated is None or bot_synced is None or bot_synced < generated
            or not 0 <= (now - bot_synced).total_seconds() <= max_age):
        return False, "REAL_BOT_WALLET_CHECKPOINT_STALE"
    expected_sha = real_accounting_health.snapshot_digest(snapshot)
    block = (snapshot.get("blockchain_range") or {}).get("latest_block")
    try:
        block = int(block, 0) if isinstance(block, str) else int(block)
        consumed_block = int(worker.get("lastBlockchainSnapshotBlock"))
    except (TypeError, ValueError, OverflowError):
        return False, "REAL_BOT_SNAPSHOT_BLOCK_INVALID"
    if (worker.get("lastBlockchainSnapshotSha256") != expected_sha
            or worker.get("lastBlockchainSnapshotGeneratedAt") != snapshot.get("generated_at")
            or consumed_block != block):
        return False, "REAL_BOT_SNAPSHOT_IDENTITY_MISMATCH"
    return True, None


def bot_positions_match_snapshot(real_state, snapshot):
    """Require one runtime SELL position for every verified BOT-owned open token."""
    if not isinstance(real_state, dict) or not isinstance(snapshot, dict):
        return False, "BOT_POSITION_EVIDENCE_MISSING"
    runtime = real_state.get("positions")
    rows = snapshot.get("open_positions")
    validation = snapshot.get("validation") if isinstance(snapshot.get("validation"), dict) else {}
    if not isinstance(runtime, dict) or not isinstance(rows, list):
        return False, "BOT_POSITION_STATE_INVALID"
    if validation.get("bot_wallet_balances_verified") is not True:
        return False, "BOT_WALLET_BALANCES_UNVERIFIED"
    expected = {}
    decimals_by_token = {}
    for row in rows:
        if not isinstance(row, dict):
            return False, "BOT_SNAPSHOT_POSITION_INVALID"
        token = str(row.get("token") or "").lower()
        try:
            quantity = Decimal(str(row.get("quantity")))
            decimals = int(row.get("decimals"))
        except (TypeError, ValueError, ArithmeticError):
            return False, "BOT_SNAPSHOT_POSITION_INVALID"
        if not token.startswith("0x") or not quantity.is_finite() or quantity <= 0 or not 0 <= decimals <= 36:
            return False, "BOT_SNAPSHOT_POSITION_INVALID"
        expected[token] = expected.get(token, Decimal(0)) + quantity
        decimals_by_token[token] = decimals
    actual = {}
    for key, position in runtime.items():
        if not isinstance(position, dict):
            return False, "BOT_RUNTIME_POSITION_INVALID"
        token = str(position.get("token") or key).lower()
        try:
            raw = position.get("remaining_quantity")
            if raw is None:
                raw = position.get("token_amount_raw")
            raw = Decimal(str(raw))
            decimals = decimals_by_token.get(token, int(position.get("decimals", 18)))
        except (TypeError, ValueError, ArithmeticError):
            return False, "BOT_RUNTIME_POSITION_INVALID"
        if not raw.is_finite() or raw < 0:
            return False, "BOT_RUNTIME_POSITION_INVALID"
        if raw == 0:
            continue
        actual[token] = actual.get(token, Decimal(0)) + raw / (Decimal(10) ** decimals)
    if set(actual) != set(expected):
        return False, "BOT_RUNTIME_POSITION_SET_MISMATCH"
    assets = (snapshot.get("wallet_valuation") or {}).get("wallet_assets")
    if not isinstance(assets, list):
        return False, "BOT_WALLET_ASSET_EVIDENCE_MISSING"
    assets_by_token = {str(item.get("contract") or "").lower(): item
                       for item in assets if isinstance(item, dict)}
    tolerance = Decimal("0.000000001")
    for token, quantity in expected.items():
        if abs(actual[token] - quantity) > tolerance:
            return False, "BOT_RUNTIME_POSITION_QUANTITY_MISMATCH:" + token
        asset = assets_by_token.get(token)
        if (not isinstance(asset, dict) or asset.get("balance_verified") is not True
                or asset.get("decimals_verified") is not True
                or asset.get("category") not in {"BOT", "MIXED"}):
            return False, "BOT_TOKEN_BALANCE_UNVERIFIED:" + token
        try:
            owned = Decimal(str(asset.get("bot_owned_quantity")))
        except (TypeError, ValueError, ArithmeticError):
            return False, "BOT_TOKEN_BALANCE_INVALID:" + token
        if not owned.is_finite() or abs(owned - quantity) > tolerance:
            return False, "BOT_TOKEN_BALANCE_MISMATCH:" + token
    return True, None


def verified_sell_position_count(real_state, worker, trace, now=None, max_age=14 * 60):
    """Verify SELL-first evidence through a bounded worker restart/warm-up cycle.

    The first SELL reconciliation after a worker rotation can consume the full
    five-minute stage timeout. Fourteen minutes keeps the previous successful
    proof valid during that bounded restart while remaining strictly below
    the worker's 15-minute liveness limit.
    """
    now = now or datetime.now(UTC)
    if not real_accounting_health.worker_ready(worker, now, max_age=15 * 60):
        return False, 0, "REAL_WORKER_NOT_APPROVED_OR_FRESH"
    heartbeat=_stamp(worker.get("lastWorkerHeartbeat"))
    if heartbeat is None or not 0 <= (now-heartbeat).total_seconds() <= max_age:
        return False, 0, "REAL_WORKER_HEARTBEAT_STALE"
    if not isinstance(real_state, dict) or not isinstance(trace, dict):
        return False, 0, "SELL_POSITION_EVIDENCE_MISSING"
    current = trace.get("current")
    if not isinstance(current, dict):
        return False, 0, "SELL_CYCLE_TRACE_MISSING"
    updated = _stamp(trace.get("updated_at"))
    completed = _stamp(current.get("sell_stage_completion"))
    worker_sell = _stamp(worker.get("last_real_sell_evaluation_at"))
    if any(x is None for x in (updated, completed, worker_sell)):
        return False, 0, "SELL_CYCLE_TIMESTAMP_INVALID"
    if any(not 0 <= (now - x).total_seconds() <= max_age for x in (updated, completed, worker_sell)):
        return False, 0, "SELL_CYCLE_EVIDENCE_STALE"
    if abs((worker_sell - completed).total_seconds()) > 60:
        return False, 0, "SELL_CYCLE_CHECKPOINT_MISMATCH"
    if (current.get("worker_sha") != worker.get("worker_code_sha")
            or current.get("worker_head_sha") != worker.get("worker_head_sha")):
        return False, 0, "SELL_CYCLE_WORKER_IDENTITY_MISMATCH"
    if current.get("sell_stage_exit_code") != 0 or current.get("sell_health") != "ACTIVE":
        return False, 0, "SELL_CYCLE_NOT_HEALTHY"
    try:
        total = int(current.get("positions_total"))
        evaluated = int(current.get("positions_evaluated"))
        skipped = int(current.get("positions_skipped"))
        rpc_failures = int(current.get("rpc_failures"))
        pending_intents = int(current.get("pending_intents") or 0)
        worker_total = int(worker.get("real_positions_total"))
        worker_evaluated = int(worker.get("real_positions_evaluated"))
    except (TypeError, ValueError, OverflowError):
        return False, 0, "SELL_CYCLE_COVERAGE_INVALID"
    if (total <= 0 or evaluated != total or skipped != 0 or rpc_failures != 0
            or pending_intents != 0 or worker_total != total or worker_evaluated != evaluated):
        return False, 0, "SELL_CYCLE_COVERAGE_INCOMPLETE"
    evidence = current.get("position_evidence")
    positions = real_state.get("positions")
    if not isinstance(evidence, dict) or not isinstance(positions, dict):
        return False, 0, "SELL_POSITION_ROWS_MISSING"
    runtime_tokens = set()
    for key, position in positions.items():
        if not isinstance(position, dict):
            return False, 0, "SELL_RUNTIME_POSITION_INVALID"
        token = str(position.get("token") or key).lower()
        raw = position.get("remaining_quantity")
        if raw is None:
            raw = position.get("token_amount_raw")
        try:
            quantity=Decimal(str(raw))
            cost=Decimal(str(position.get("remaining_cost_basis")
                             or position.get("amount_sda") or position.get("cost_sda") or "0"))
            if not quantity.is_finite() or not cost.is_finite() or quantity<0 or cost<0:
                return False, 0, "SELL_RUNTIME_POSITION_INVALID"
            if quantity>0 and cost>Decimal("0.1"):
                runtime_tokens.add(token)
        except (TypeError, ValueError, ArithmeticError):
            return False, 0, "SELL_RUNTIME_POSITION_INVALID"
    evidence_tokens = {str(token).lower() for token in evidence}
    if runtime_tokens != evidence_tokens or len(evidence_tokens) != evaluated:
        return False, 0, "SELL_RUNTIME_POSITION_SET_MISMATCH"
    for token, row in evidence.items():
        if not isinstance(row, dict):
            return False, 0, "SELL_POSITION_EVIDENCE_INVALID"
        if (row.get("failure_category") is not None
                or row.get("status") not in {"NO_THRESHOLD", "HOLD", "TRAILING_HOLD"}
                or row.get("wallet_verification_status") not in {"UNCHANGED", "WALLET_EXCESS_IGNORED"}):
            return False, 0, "SELL_POSITION_NOT_VERIFIED:" + str(token).lower()
        evaluated_at = _stamp(row.get("last_successful_evaluation") or row.get("timestamp"))
        if evaluated_at is None or not 0 <= (now - evaluated_at).total_seconds() <= max_age:
            return False, 0, "SELL_POSITION_EVIDENCE_STALE:" + str(token).lower()
    return True, total, None


def _load_sync_health(snapshot_path):
    if snapshot_path is not None:
        return json.loads(Path(snapshot_path).with_name("real_accounting_sync_health.json").read_text(encoding="utf-8"))
    return real_accounting_health.remote_json(real_accounting_health.HEALTH_URL)


def _pool_fee_tier(transaction):
    """Read the Uniswap-V3 exactInputSingle fee tier from transaction calldata."""
    if not isinstance(transaction, dict):
        return None
    data = str(transaction.get("input") or transaction.get("data") or "").lower()
    selector = "0x414bf389"
    offset = data.find(selector)
    if offset < 0:
        return None
    start = offset + len(selector) + 64 * 2
    raw_fee = data[start:start + 64]
    if len(raw_fee) != 64:
        return None
    try:
        return int(raw_fee, 16)
    except ValueError:
        return None


def _quantity_raw(quantity, decimals):
    value = Decimal(str(quantity))
    if not value.is_finite() or value <= 0 or decimals < 0 or decimals > 36:
        raise ValueError("invalid token quantity or decimals")
    raw = value * (Decimal(10) ** decimals)
    integral = raw.to_integral_value(rounding=ROUND_DOWN)
    if raw != integral:
        raise ValueError("token quantity exceeds supported decimals")
    return int(integral)


def reconcile_manual_buys(real_trader, *, snapshot_path=None,
                          now=None, max_age=MAX_SNAPSHOT_AGE_SECONDS):
    """Import missing confirmed BUY lots; return a fail-closed health record."""
    now = now or datetime.now(UTC)
    attempted = now.astimezone(UTC).isoformat()
    try:
        lock_handle = LOCK_FILE.open("a+", encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "syncStatus": "FAILED", "syncError": f"lock open failed: {exc}",
                "lastSyncAttemptAt": attempted, "imported": []}
    with lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_handle.close()
            return {"ok": False, "syncStatus": "IN_PROGRESS",
                    "syncError": "wallet reconciliation already running",
                    "lastSyncAttemptAt": attempted, "imported": []}
        try:
            try:
                if snapshot_path is not None:
                    snapshot = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
                    snapshot_source = str(snapshot_path)
                else:
                    snapshot = real_accounting_health.remote_json(ACCOUNTING_URL)
                    snapshot_source = ACCOUNTING_URL
            except Exception as exc:  # noqa: BLE001 - surface provider/network failures to the health state
                return {"ok": False, "syncStatus": "FAILED",
                        "syncError": f"blockchain snapshot fetch failed: {type(exc).__name__}: {exc}",
                        "lastSyncAttemptAt": attempted, "imported": []}
            healthy, reason = snapshot_health(snapshot, now=now, max_age=max_age)
            if not healthy:
                return {"ok": False, "syncStatus": "STALE" if reason and "stale" in reason else "FAILED",
                        "syncError": reason, "lastSyncAttemptAt": attempted, "imported": []}
            try:
                sync = _load_sync_health(snapshot_path)
                healthy, reason = real_accounting_health.sync_health(snapshot, sync, now, max_age)
            except Exception as exc:  # noqa: BLE001 - provider errors must fail closed
                return {"ok": False, "syncStatus": "FAILED",
                        "syncError": f"blockchain sync health fetch failed: {type(exc).__name__}: {exc}",
                        "lastSyncAttemptAt": attempted, "imported": []}
            if not healthy:
                return {"ok": False, "syncStatus": "STALE" if reason and "stale" in reason else "FAILED",
                        "syncError": reason, "lastSyncAttemptAt": attempted, "imported": []}

            wallet = str(real_trader.wallet_address() or "").lower()
            snapshot_wallet = str(snapshot.get("wallet") or "").lower()
            if not wallet or wallet != snapshot_wallet:
                return {"ok": False, "syncStatus": "FAILED",
                        "syncError": "REAL wallet does not match blockchain snapshot",
                        "lastSyncAttemptAt": attempted, "imported": []}
            if int(real_trader.chain_id()) != CHAIN_ID:
                return {"ok": False, "syncStatus": "FAILED", "syncError": "REAL chain ID mismatch",
                        "lastSyncAttemptAt": attempted, "imported": []}

            buys = {}
            for row in snapshot.get("buy_transactions", []):
                if not isinstance(row, dict):
                    continue
                tx = str(row.get("tx") or "").lower()
                token = str(row.get("contract") or "").lower()
                if tx.startswith("0x") and token.startswith("0x"):
                    buys[(tx, token)] = row

            state = real_trader.load_state()
            positions = state.setdefault("positions", {})
            trades = state.setdefault("trades", [])
            imports = state.setdefault("manual_imports", [])
            pending_buys = state.setdefault("pending_buys", {})
            imported = []
            skipped = []
            for row in snapshot.get("open_positions", []):
                if not isinstance(row, dict):
                    continue
                token = str(row.get("token") or "").lower()
                tx = str(row.get("buy_tx") or "").lower()
                buy = buys.get((tx, token))
                if not buy:
                    continue
                if any(str(p.get("buy_tx") or "").lower() == tx
                       for p in positions.values() if isinstance(p, dict)):
                    continue
                already_imported = any(str(item.get("tx") or "").lower() == tx and
                                        str(item.get("token") or "").lower() == token
                                        for item in imports if isinstance(item, dict))
                existing_position = positions.get(token)
                if token in positions and not isinstance(existing_position, dict):
                    skipped.append({"token": token, "tx": tx,
                                    "reason": "existing REAL position record is invalid"})
                    continue
                known_buy_txs = set()
                if isinstance(existing_position, dict):
                    known_buy_txs.add(str(existing_position.get("buy_tx") or "").lower())
                    known_buy_txs.update(str(value or "").lower()
                                         for value in existing_position.get("buy_txs", [])
                                         if value)
                if tx in known_buy_txs or (already_imported and isinstance(existing_position, dict)):
                    continue
                try:
                    decimals = int(row.get("decimals") if row.get("decimals") is not None
                                   else real_trader.token_decimals(token))
                    raw_quantity = _quantity_raw(row.get("quantity"), decimals)
                    wallet_quantity = int(real_trader.token_balance(token, wallet))
                    if wallet_quantity < raw_quantity:
                        raise ValueError("wallet balance below blockchain open-lot quantity")
                    receipt = real_trader.rpc("eth_getTransactionReceipt", [tx])
                    if not isinstance(receipt, dict) or int(receipt.get("status", "0x0"), 16) != 1:
                        raise ValueError("BUY transaction receipt missing or unsuccessful")
                    transaction = real_trader.rpc("eth_getTransactionByHash", [tx])
                    if not isinstance(transaction, dict):
                        raise TypeError("BUY transaction data unavailable")
                    if str(transaction.get("from") or "").lower() != wallet:
                        raise ValueError("BUY transaction sender does not match REAL wallet")
                    pool_fee_tier = _pool_fee_tier(transaction)
                    cost = Decimal(str(row.get("cost_basis_sda") or buy.get("invested_sda")))
                    invested = Decimal(str(buy.get("invested_sda") or cost))
                    if not cost.is_finite() or cost <= 0 or invested <= 0:
                        raise ValueError("invalid blockchain cost basis")
                    opened = row.get("at") or buy.get("at")
                    price = invested / Decimal(str(row.get("quantity")))
                    existing_trade = next((trade for trade in trades
                                           if isinstance(trade, dict)
                                           and str(trade.get("tx") or trade.get("tx_hash") or "").lower() == tx
                                           and str(trade.get("token") or "").lower() == token
                                           and str(trade.get("action") or "").upper() in {"BUY", "MANUAL_BUY", "BUY_RECONCILED"}), None)
                    pending_intent = pending_buys.get(token) if isinstance(pending_buys, dict) else None
                    pending_match = (isinstance(pending_intent, dict)
                                     and str(pending_intent.get("tx_hash") or "").lower() == tx)
                    source = "MANUAL"
                    if existing_trade or pending_match:
                        existing_source = str((existing_trade or {}).get("source") or "BOT").upper()
                        existing_action = str((existing_trade or {}).get("action") or "").upper()
                        source = "MANUAL" if existing_source.startswith("MANUAL") or existing_action == "MANUAL_BUY" else "BOT"

                    receipt_fee = None
                    try:
                        gas_used = int(receipt.get("gasUsed", "0x0"), 16)
                        gas_price = int(receipt.get("effectiveGasPrice") or receipt.get("gasPrice") or "0x0", 16)
                        receipt_fee = str(Decimal(gas_used * gas_price) / Decimal(10 ** 18))
                    except (TypeError, ValueError):
                        pass
                    accounting_identity = f"{CHAIN_ID}:{wallet}:{tx}:{token}"
                    if isinstance(existing_position, dict):
                        # One REAL position is managed per token, but the wallet may
                        # contain several independently verified open BUY lots for it.
                        # Aggregate quantity and weighted cost basis without changing
                        # the stable SELL V2 position identity or its policy flags.
                        old_initial_qty = int(existing_position.get(
                            "initial_quantity", existing_position.get("token_amount_raw", 0)) or 0)
                        old_remaining_qty = int(existing_position.get(
                            "remaining_quantity", existing_position.get("token_amount_raw", 0)) or 0)
                        old_initial_cost = Decimal(str(existing_position.get(
                            "initial_cost_basis", existing_position.get("amount_sda", 0))))
                        old_remaining_cost = Decimal(str(existing_position.get(
                            "remaining_cost_basis", existing_position.get("amount_sda", 0))))
                        if old_initial_qty <= 0 or old_remaining_qty <= 0:
                            raise ValueError("existing REAL position has no valid remaining quantity")
                        if old_initial_cost <= 0 or old_remaining_cost <= 0:
                            raise ValueError("existing REAL position has no valid cost basis")
                        new_initial_qty = old_initial_qty + raw_quantity
                        new_remaining_qty = old_remaining_qty + raw_quantity
                        if new_remaining_qty > wallet_quantity:
                            raise ValueError("wallet balance below aggregate REAL open-lot quantity")
                        new_initial_cost = old_initial_cost + cost
                        new_remaining_cost = old_remaining_cost + cost
                        lots = existing_position.get("buy_lots")
                        if not isinstance(lots, list):
                            lots = [{
                                "tx": str(existing_position.get("buy_tx") or ""),
                                "quantity_raw": str(old_initial_qty),
                                "cost_basis_sda": str(old_initial_cost),
                                "source": str(existing_position.get("source") or "BOT"),
                                "at": existing_position.get("opened_at"),
                                "accounting_identity": existing_position.get("accounting_identity"),
                            }]
                        lots.append({
                            "tx": tx, "quantity_raw": str(raw_quantity),
                            "cost_basis_sda": str(cost),
                            "source": source, "at": opened, "decimals": decimals,
                            "accounting_identity": accounting_identity,
                            "network_fee_sda": receipt_fee,
                            "swap_fee_tier": pool_fee_tier,
                        })
                        existing_position["buy_lots"] = lots
                        existing_position["buy_txs"] = sorted(known_buy_txs | {tx})
                        existing_position["initial_quantity"] = new_initial_qty
                        existing_position["remaining_quantity"] = new_remaining_qty
                        existing_position["token_amount_raw"] = new_remaining_qty
                        existing_position["initial_cost_basis"] = str(new_initial_cost)
                        existing_position["remaining_cost_basis"] = str(new_remaining_cost)
                        existing_position["amount_sda"] = float(new_initial_cost)
                        existing_position["wallet_available_quantity"] = wallet_quantity
                        average_cost = new_initial_cost / (Decimal(new_initial_qty) / (Decimal(10) ** decimals))
                        existing_position["execution_price_sda"] = str(average_cost)
                        existing_position["all_in_cost_price_sda"] = str(average_cost)
                        existing_position["updated_at"] = attempted
                        position = existing_position
                    else:
                        position = {
                            "symbol": str(row.get("symbol") or buy.get("symbol") or token[:8]),
                            "token": token,
                            "status": "OPEN",
                            "amount_sda": float(cost),
                            "quoted_out_raw": raw_quantity,
                            "minimum_out_raw": raw_quantity,
                            "token_amount_raw": raw_quantity,
                            "opened_at": opened,
                            "buy_tx": tx,
                            "buy_txs": [tx],
                            "buy_lots": [{
                                "tx": tx, "quantity_raw": str(raw_quantity),
                                "remaining_quantity_raw": str(raw_quantity),
                                "cost_basis_sda": str(cost),
                                "remaining_cost_basis_sda": str(cost),
                                "source": source, "at": opened, "decimals": decimals,
                                "accounting_identity": accounting_identity,
                            }],
                            "position_id": tx,
                            "initial_quantity": raw_quantity,
                            "remaining_quantity": raw_quantity,
                            "confirmed_sold_quantity": 0,
                            "initial_cost_basis": str(cost),
                            "remaining_cost_basis": str(cost),
                            "sold_cost_basis": "0",
                            "realized_proceeds": "0",
                            "realized_pnl": "0",
                            "wallet_available_quantity": wallet_quantity,
                            "source": source,
                            "sellManagementEnabled": True,
                            "manual_imported": source == "MANUAL",
                            "manual_imported_at": attempted if source == "MANUAL" else None,
                            "accounting_identity": accounting_identity,
                            "execution_price_sda": str(price),
                            "last_market_price": str(Decimal(str(row.get("value_sda") or invested)) /
                                                     Decimal(str(row.get("quantity")))),
                            "profit_partial_done": False,
                            "trailing_armed": False,
                        }
                        positions[token] = position
                    position.setdefault("buy_txs", [str(position.get("buy_tx") or tx)])
                    position["network_fee_sda"] = position.get("network_fee_sda") or receipt_fee
                    position["swap_fee_sda"] = position.get("swap_fee_sda")
                    position["swap_fee_tier"] = position.get("swap_fee_tier", pool_fee_tier)
                    position["swap_fee_rate_pct"] = position.get(
                        "swap_fee_rate_pct",
                        str(Decimal(pool_fee_tier) / Decimal(10000)) if pool_fee_tier is not None else None)
                    position["swap_fee_status"] = position.get(
                        "swap_fee_status",
                        "pool fee tier recorded; exact fee amount not separately itemized"
                        if pool_fee_tier is not None else
                        "embedded in swap execution; not separately itemized")
                    record = {
                        "action": "MANUAL_BUY" if source == "MANUAL" else "BUY_RECONCILED",
                        "source": source, "status": "OPEN",
                        "token": token, "symbol": position["symbol"], "tx": tx,
                        "at": opened, "quantity": str(row.get("quantity")),
                        "quantity_raw": raw_quantity, "decimals": decimals,
                        "invested_sda": str(invested), "cost_basis_sda": str(cost),
                        "execution_price_sda": str(price),
                        "network_fee_sda": receipt_fee,
                        "swap_fee_sda": None,
                        "swap_fee_tier": pool_fee_tier,
                        "swap_fee_rate_pct": (str(Decimal(pool_fee_tier) / Decimal(10000))
                                              if pool_fee_tier is not None else None),
                        "swap_fee_included_in_execution_price": True,
                        "all_in_cost_price_sda": str(cost / Decimal(str(row.get("quantity")))),
                        "accounting_identity": accounting_identity,
                        "sellManagementEnabled": True,
                    }
                    if pending_match:
                        pending_buys.pop(token, None)
                    if not existing_trade:
                        trades.append(record)
                    if source == "MANUAL" and not already_imported:
                        imports.append({"tx": tx, "token": token, "at": opened,
                                        "accounting_identity": accounting_identity})
                    imported.append({"token": token, "symbol": position["symbol"], "tx": tx,
                                     "source": source, "quantity_raw": raw_quantity,
                                     "cost_basis_sda": str(cost)})
                except Exception as exc:  # noqa: BLE001 - record unexpected per-position RPC failures
                    skipped.append({"token": token, "tx": tx,
                                    "reason": f"{type(exc).__name__}: {str(exc)[:240]}"})

            if imported:
                state["updated_at"] = attempted
            snapshot_validation = snapshot.get("validation") if isinstance(snapshot.get("validation"), dict) else {}
            full_wallet_balances_verified = snapshot_validation.get("wallet_balances_verified") is True
            bot_wallet_balances_verified = snapshot_validation.get("bot_wallet_balances_verified")
            if bot_wallet_balances_verified is None:
                bot_wallet_balances_verified = full_wallet_balances_verified
            state["lastSyncAttemptAt"] = attempted
            if bot_wallet_balances_verified and not skipped:
                state["lastSuccessfulBotWalletSync"] = attempted
            if full_wallet_balances_verified and not skipped:
                state["lastSuccessfulWalletSync"] = attempted
            state["lastBlockchainSnapshotGeneratedAt"] = snapshot.get("generated_at")
            state["lastBlockchainSnapshotSha256"] = real_accounting_health.snapshot_digest(snapshot)
            raw_snapshot_block = (snapshot.get("blockchain_range") or {}).get("latest_block")
            state["lastBlockchainSnapshotBlock"] = (
                int(raw_snapshot_block, 0) if isinstance(raw_snapshot_block, str)
                else int(raw_snapshot_block)
            )
            state["lastBlockchainDataAt"] = (snapshot.get("blockchain_range") or {}).get("latest_timestamp")
            state["ledgerUpdatedAt"] = attempted if imported else state.get("ledgerUpdatedAt")
            # Reconciliation status describes verified wallet/ledger evidence.
            # BOT valuation is reported independently and cannot make verified
            # balances stale merely because an executable price is unavailable.
            bot_valuation_complete = snapshot.get("bot_portfolio_value_complete") is True
            # REAL BUY/SELL admission consumes the BOT-owned scope. An unrelated
            # external wallet token mismatch must remain visible as FULL WALLET
            # degradation, but must not stale a fully verified BOT checkpoint.
            if skipped:
                bot_sync_error = "; ".join(item["reason"] for item in skipped)
                full_wallet_sync_error = bot_sync_error
            elif not bot_wallet_balances_verified:
                bot_sync_error = "BOT_WALLET_BALANCE_VERIFICATION_INCOMPLETE"
                full_wallet_sync_error = "BOT_WALLET_BALANCE_VERIFICATION_INCOMPLETE"
            else:
                bot_sync_error = None
                full_wallet_sync_error = (None if full_wallet_balances_verified
                    else "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE")
            bot_sync_status = ("FRESH" if not skipped and bot_wallet_balances_verified
                               else "DEGRADED")
            full_wallet_sync_status = ("FRESH" if full_wallet_balances_verified and not skipped
                                       else "DEGRADED")
            # Legacy syncStatus remains the aggregate FULL WALLET result. Trading
            # admission consumes the independent BOT scope and its own checkpoint.
            sync_status = ("FRESH" if bot_sync_status == "FRESH"
                           and full_wallet_sync_status == "FRESH" else "DEGRADED")
            sync_error = full_wallet_sync_error or bot_sync_error
            state["syncStatus"] = sync_status
            state["lastSyncError"] = sync_error
            state["botWalletSyncStatus"] = bot_sync_status
            state["botWalletSyncError"] = bot_sync_error
            state["fullWalletSyncStatus"] = full_wallet_sync_status
            state["fullWalletSyncError"] = full_wallet_sync_error
            state["lastSyncValuationStatus"] = "COMPLETE" if bot_valuation_complete else "PARTIAL"
            state["walletSyncSource"] = snapshot_source
            real_trader.save_state(state)
            return {"ok": bot_sync_status == "FRESH", "syncStatus": state["syncStatus"],
                    "syncError": state["lastSyncError"],
                    "botWalletSyncStatus": bot_sync_status,
                    "botWalletSyncError": bot_sync_error,
                    "fullWalletSyncStatus": full_wallet_sync_status,
                    "fullWalletSyncError": full_wallet_sync_error,
                    "valuationStatus": state["lastSyncValuationStatus"],
                    "lastSyncAttemptAt": attempted,
                    "lastSuccessfulWalletSync": state.get("lastSuccessfulWalletSync"),
                    "lastSuccessfulBotWalletSync": state.get("lastSuccessfulBotWalletSync"),
                    "botWalletBalancesVerified": bot_wallet_balances_verified is True,
                    "fullWalletBalancesVerified": full_wallet_balances_verified,
                    "lastBlockchainSnapshotGeneratedAt": state["lastBlockchainSnapshotGeneratedAt"],
                    "lastBlockchainSnapshotSha256": state["lastBlockchainSnapshotSha256"],
                    "lastBlockchainSnapshotBlock": state["lastBlockchainSnapshotBlock"],
                    "lastSuccessfulReconciliation": state.get("lastSuccessfulReconciliation"),
                    "lastBlockchainDataAt": state["lastBlockchainDataAt"],
                    "ledgerUpdatedAt": state["ledgerUpdatedAt"],
                    "imported": imported, "skipped": skipped}
        finally:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            finally:
                lock_handle.close()
