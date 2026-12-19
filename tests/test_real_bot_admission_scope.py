from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import real_accounting_health
import real_wallet_reconciliation as reconciliation
import real_trading_config as cfg
from tools import real_buy_pipeline


def _evidence(now=None):
    now = now or datetime.now(UTC)
    token = "0x" + "1" * 40
    tx = "0x" + "2" * 64
    generated = now.isoformat()
    snapshot = {
        "schema_version": 1,
        "chain_id": 97453,
        "wallet": "0x" + "c" * 40,
        "generated_at": generated,
        "pagination_exhausted": True,
        "bot_reconciliation_status": "COMPLETE",
        "bot_unresolved_transactions": [],
        "bot_portfolio_value_lower_bound": True,
        "open_positions": [{
            "token": token, "symbol": "TEST", "quantity": "1",
            "decimals": 18, "cost_basis_sda": "30", "buy_tx": tx,
        }],
        "buy_transactions": [{
            "tx": tx, "contract": token, "invested_sda": "30", "quantity": "1",
        }],
        "validation": {
            "all_pagination_exhausted": True,
            "detail_fetch_errors": {},
            "log_fetch_errors": {},
            "unmatched_sell_count": 0,
            "router_evidence_verified": True,
            "cash_reconciliation_zero": True,
            "ledger_loaded": True,
            "native_balance_verified": True,
            "bot_wallet_balances_verified": True,
        },
        "wallet_valuation": {
            "wallet_assets": [{
                "contract": token, "category": "BOT", "quantity": "1",
                "bot_owned_quantity": "1", "decimals": 18,
                "balance_verified": True, "decimals_verified": True,
                "onchain_balance_raw": "1000000000000000000",
            }],
        },
        "blockchain_range": {"latest_block": 12345},
    }
    digest = real_accounting_health.snapshot_digest(snapshot)
    health = {
        "schema_version": 1, "status": "DEGRADED",
        "bot_reconciliation_status": "COMPLETE",
        "full_wallet_reconciliation_status": "INCOMPLETE",
        "latest_rebuild_status": "IN_PROGRESS",
        "latest_rebuild_unresolved_transactions": [],
        "snapshot_sha256": digest,
        "snapshot_generated_at": generated,
        "last_verified_generated_at": generated,
        "last_verified_block": 12345,
        "updated_at": generated,
    }
    worker = {
        "accounting_sync_health_version": 1, "enabled": True, "dry_run": False,
        "worker_code_approval": "APPROVED", "code_integrity": "OK",
        "worker_code_sha": "a" * 40, "worker_head_sha": "b" * 40,
        "worker_pinned_fingerprint": "c" * 64, "worker_run_id": "12345",
        "lastWorkerHeartbeat": generated,
        "syncStatus": "DEGRADED",
        "lastSyncError": "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE",
        "lastSuccessfulBotWalletSync": generated,
        "lastBlockchainSnapshotGeneratedAt": generated,
        "lastBlockchainSnapshotSha256": digest,
        "lastBlockchainSnapshotBlock": 12345,
    }
    runtime = {"positions": {
        token: {
            "token": token, "remaining_quantity": 10**18,
            "remaining_cost_basis": "30", "decimals": 18,
        },
    }, "pending_buys": {}}
    return snapshot, health, worker, runtime, token


def test_bot_admission_accepts_fresh_verified_bot_scope_when_full_wallet_is_partial():
    snapshot, health, worker, runtime, _ = _evidence()
    ok, reason = reconciliation.bot_admission_health(
        snapshot, health, worker, datetime.now(UTC))
    assert ok, reason
    matched, reason = reconciliation.bot_positions_match_snapshot(runtime, snapshot)
    assert matched, reason


def test_bot_admission_rejects_stale_bot_checkpoint():
    snapshot, health, worker, _, _ = _evidence()
    worker["lastSuccessfulBotWalletSync"] = (
        datetime.now(UTC) - timedelta(hours=1)
    ).isoformat()
    ok, reason = reconciliation.bot_admission_health(
        snapshot, health, worker, datetime.now(UTC))
    assert not ok
    assert "CHECKPOINT_STALE" in reason


def test_bot_admission_rejects_snapshot_identity_mismatch():
    snapshot, health, worker, _, _ = _evidence()
    worker["lastBlockchainSnapshotSha256"] = "0" * 64
    ok, reason = reconciliation.bot_admission_health(
        snapshot, health, worker, datetime.now(UTC))
    assert not ok
    assert "IDENTITY_MISMATCH" in reason


def test_bot_position_count_is_unverified_when_runtime_sell_position_is_missing():
    snapshot, _, _, runtime, token = _evidence()
    runtime["positions"].pop(token)
    matched, reason = reconciliation.bot_positions_match_snapshot(runtime, snapshot)
    assert not matched
    assert reason == "BOT_RUNTIME_POSITION_SET_MISMATCH"


def test_bot_position_count_requires_each_token_balance_to_match():
    snapshot, _, _, runtime, _ = _evidence()
    snapshot["wallet_valuation"]["wallet_assets"][0]["bot_owned_quantity"] = "0.9"
    matched, reason = reconciliation.bot_positions_match_snapshot(runtime, snapshot)
    assert not matched
    assert "BOT_TOKEN_BALANCE_MISMATCH" in reason


def test_generic_degraded_worker_does_not_inherit_bot_admission_exception():
    snapshot, health, worker, _, _ = _evidence()
    worker["lastSyncError"] = "RPC_READ_TIMEOUT"
    ok, reason = reconciliation.bot_admission_health(
        snapshot, health, worker, datetime.now(UTC))
    assert not ok
    assert reason == "REAL_BOT_SYNC_DEGRADED"


def test_real_buy_capacity_uses_live_sell_coverage_and_native_balance():
    snapshot, health, worker, runtime, _ = _evidence()
    trace = _sell_trace(worker, runtime)
    with patch.object(cfg, "MAX_OPEN_POSITIONS", 15), \
         patch.object(cfg, "TRADING_WALLET_CAPITAL_SDA", 450.0), \
         patch.object(real_buy_pipeline.real_trader, "load_json", return_value=trace), \
         patch.object(real_buy_pipeline.real_trader, "wallet_address", return_value="0x" + "c" * 40), \
         patch.object(real_buy_pipeline.real_trader, "native_balance", return_value=244139402682833557872):
        ok, reason, details = real_buy_pipeline._capacity(runtime, health, snapshot, worker)
    assert ok, reason
    assert details["positions"] == 1
    assert details["max_positions"] == 15
    assert details["capital_cap_sda"] == 450.0
    assert details["wallet_balance_sda"] == 244.13940268283356


def test_real_buy_capacity_fails_closed_when_runtime_position_is_missing():
    snapshot, health, worker, runtime, token = _evidence()
    trace = _sell_trace(worker, runtime)
    runtime["positions"].pop(token)
    with patch.object(cfg, "MAX_OPEN_POSITIONS", 15), \
         patch.object(cfg, "TRADING_WALLET_CAPITAL_SDA", 450.0), \
         patch.object(real_buy_pipeline.real_trader, "load_json", return_value=trace), \
         patch.object(real_buy_pipeline.real_trader, "wallet_address", return_value="0x" + "c" * 40), \
         patch.object(real_buy_pipeline.real_trader, "native_balance", return_value=244 * 10**18):
        ok, reason, _ = real_buy_pipeline._capacity(runtime, health, snapshot, worker)
    assert not ok
    assert reason == "REAL_SELL_COVERAGE_UNVERIFIED:SELL_RUNTIME_POSITION_SET_MISMATCH"



def _sell_trace(worker, runtime, now=None):
    now = now or datetime.now(UTC)
    stamp = now.isoformat()
    worker["lastWorkerHeartbeat"] = stamp
    worker["last_real_sell_evaluation_at"] = stamp
    worker["real_positions_total"] = len(runtime["positions"])
    worker["real_positions_evaluated"] = len(runtime["positions"])
    worker["real_max_open_positions"] = 15
    worker["real_capital_cap_sda"] = 450
    worker["real_buy_size_sda"] = 30
    evidence = {}
    for token in runtime["positions"]:
        evidence[token] = {
            "failure_category": None, "status": "NO_THRESHOLD",
            "wallet_verification_status": "UNCHANGED",
            "last_successful_evaluation": stamp, "timestamp": stamp,
            "price_age_seconds": 0,
        }
    return {
        "updated_at": stamp,
        "current": {
            "cycle_id": stamp, "worker_sha": worker["worker_code_sha"],
            "worker_head_sha": worker["worker_head_sha"],
            "sell_stage_completion": stamp, "sell_stage_exit_code": 0,
            "positions_total": len(evidence), "positions_evaluated": len(evidence),
            "positions_skipped": 0, "rpc_failures": 0, "pending_intents": 0,
            "sell_health": "ACTIVE", "position_evidence": evidence,
        },
    }


def test_live_sell_coverage_verifies_position_count_without_complete_accounting():
    _, _, worker, runtime, _ = _evidence()
    trace = _sell_trace(worker, runtime)
    ok, count, reason = reconciliation.verified_sell_position_count(
        runtime, worker, trace, datetime.now(UTC))
    assert ok, reason
    assert count == 1


def test_live_sell_coverage_rejects_runtime_position_mismatch():
    _, _, worker, runtime, token = _evidence()
    trace = _sell_trace(worker, runtime)
    runtime["positions"].pop(token)
    ok, count, reason = reconciliation.verified_sell_position_count(
        runtime, worker, trace, datetime.now(UTC))
    assert not ok
    assert count == 0
    assert reason == "SELL_RUNTIME_POSITION_SET_MISMATCH"


def test_live_sell_coverage_rejects_stale_cycle():
    _, _, worker, runtime, _ = _evidence()
    old = datetime.now(UTC) - timedelta(minutes=13)
    trace = _sell_trace(worker, runtime, old)
    # Keep worker liveness fresh so this test isolates stale SELL-cycle evidence.
    worker["lastWorkerHeartbeat"] = datetime.now(UTC).isoformat()
    ok, count, reason = reconciliation.verified_sell_position_count(
        runtime, worker, trace, datetime.now(UTC))
    assert not ok
    assert reason == "SELL_CYCLE_EVIDENCE_STALE"



def test_real_buy_capacity_fails_closed_after_twenty_minute_stale_snapshot():
    snapshot, health, worker, runtime, _ = _evidence()
    worker["syncStatus"] = "STALE"
    worker["lastSyncError"] = "stale blockchain snapshot (1282s old)"
    trace = _sell_trace(worker, runtime)
    with patch.object(cfg, "MAX_OPEN_POSITIONS", 15), \
         patch.object(cfg, "TRADING_WALLET_CAPITAL_SDA", 450.0), \
         patch.object(real_buy_pipeline.real_trader, "load_json", return_value=trace), \
         patch.object(real_buy_pipeline.real_trader, "wallet_address", return_value="0x" + "c" * 40), \
         patch.object(real_buy_pipeline.real_trader, "native_balance", return_value=244 * 10**18):
        ok, reason, _ = real_buy_pipeline._capacity(runtime, health, snapshot, worker)
    assert not ok
    assert reason == "REAL_WALLET_SYNC_STALE"


def test_real_buy_capacity_fails_closed_while_buy_intent_is_pending():
    snapshot, health, worker, runtime, _ = _evidence()
    trace = _sell_trace(worker, runtime)
    runtime["pending_buys"]["0x" + "3" * 40] = {"position_sda": 30}
    with patch.object(cfg, "MAX_OPEN_POSITIONS", 15), \
         patch.object(cfg, "TRADING_WALLET_CAPITAL_SDA", 450.0), \
         patch.object(real_buy_pipeline.real_trader, "load_json", return_value=trace):
        ok, reason, _ = real_buy_pipeline._capacity(runtime, health, snapshot, worker)
    assert not ok
    assert reason == "REAL_PENDING_BUY_INTENT"
