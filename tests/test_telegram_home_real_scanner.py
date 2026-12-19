"""Dedicated BUY Scanner screen retains independent REAL signal and capacity diagnostics."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import real_accounting_health
import real_bot_menu as rb
import real_trader
import real_trading_config as cfg
import telegram_home

ROOT = Path(__file__).resolve().parents[1]
XEN = "0x53167ff5810ff1886fc554e672994c232126383e"


def _row(symbol, status, score=70, blocked=True, phase="WATCH", address=None):
    return {"address": address or "0x" + symbol.lower().ljust(40, "0")[:40], "symbol": symbol, "status": status,
            "decision": {"pump_score": score, "m15": 16.6, "net_1h": 1879,
                         "pump_phase": phase, "real_buy_ready": status == "BUY",
                         "data_age_sec": 30}}


def _rows(*rows, age_seconds=30):
    result = telegram_home.ScannerRows(rows)
    result.updated_at = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
    return result


def _position(cost, raw=10**20):
    return {"remaining_quantity": raw, "remaining_cost_basis": str(cost), "amount_sda": float(cost)}


def _state(count=8, cost=20, extra=None, pending=None):
    positions = {"0x" + f"{i + 1:040x}": _position(cost) for i in range(count)}
    positions.update(extra or {})
    return {"positions": positions, "pending_buys": pending or {}}


def _set_state(env, state):
    env.state = state
    env.files["real_trade_state.json"] = state
    rows = []
    for token, position in state.get("positions", {}).items():
        try:
            raw = Decimal(str(position.get("remaining_quantity", position.get("token_amount_raw", 0))))
            cost = Decimal(str(position.get("remaining_cost_basis", position.get("amount_sda", 0))))
            if raw <= 0 or cost <= Decimal("0.1"):
                continue
            rows.append({"token": token, "symbol": token[:8],
                         "quantity": str(raw / Decimal(10**18)), "decimals": 18,
                         "cost_basis_sda": str(cost), "value_sda": str(cost)})
        except Exception:
            continue
    generated = datetime.now(timezone.utc).isoformat()
    wallet_assets = [{
        "contract": row["token"], "token": row["symbol"], "quantity": row["quantity"],
        "bot_owned_quantity": row["quantity"], "onchain_balance_raw": str(int(Decimal(row["quantity"]) * Decimal(10**18))),
        "decimals": 18, "category": "BOT", "balance_verified": True, "decimals_verified": True,
    } for row in rows]
    env.files["real_accounting_state.json"] = {
        "schema_version": 1, "chain_id": 97453, "wallet": rb.BOT_WALLET_ADDRESS,
        "pagination_exhausted": True, "bot_reconciliation_status": "COMPLETE",
        "bot_unresolved_transactions": [], "bot_portfolio_value_lower_bound": True,
        "generated_at": generated,
        "blockchain_range": {"latest_block": 12345, "latest_timestamp": generated},
        "validation": {"router_evidence_verified": True, "wallet_balances_verified": True,
                       "bot_wallet_balances_verified": True, "native_balance_verified": True,
                       "all_pagination_exhausted": True, "detail_fetch_errors": {},
                       "log_fetch_errors": {}, "unmatched_sell_count": 0,
                       "cash_reconciliation_zero": True, "ledger_loaded": True},
        "wallet_valuation": {"wallet_assets": wallet_assets},
        "buy_transactions": [], "native_balance_sda": "1000", "open_positions": rows,
    }
    accounting = env.files["real_accounting_state.json"]
    env.files["real_accounting_sync_health.json"] = {
        "schema_version": 1, "status": "COMPLETE", "bot_reconciliation_status": "COMPLETE",
        "latest_rebuild_status": "COMPLETE", "latest_rebuild_unresolved_transactions": [],
        "full_wallet_reconciliation_status": "INCOMPLETE",
        "updated_at": accounting["generated_at"],
        "snapshot_generated_at": accounting["generated_at"],
        "last_verified_generated_at": accounting["generated_at"],
        "last_verified_block": accounting["blockchain_range"]["latest_block"],
        "snapshot_sha256": real_accounting_health.snapshot_digest(accounting),
    }
    env.worker["lastSuccessfulBotWalletSync"] = accounting["generated_at"]
    env.worker["lastSyncError"] = None
    env.worker["lastBlockchainSnapshotGeneratedAt"] = accounting["generated_at"]
    env.worker["lastBlockchainSnapshotSha256"] = real_accounting_health.snapshot_digest(accounting)
    env.worker["lastBlockchainSnapshotBlock"] = accounting["blockchain_range"]["latest_block"]
    env.worker["real_max_open_positions"] = cfg.MAX_OPEN_POSITIONS
    env.worker["real_capital_cap_sda"] = cfg.TRADING_WALLET_CAPITAL_SDA
    env.worker["real_buy_size_sda"] = cfg.position_sda()
    env.worker["lastWorkerHeartbeat"] = accounting["generated_at"]
    env.worker["last_real_sell_evaluation_at"] = accounting["generated_at"]
    material_positions = {}
    for token, position in state.get("positions", {}).items():
        raw = Decimal(str(position.get("remaining_quantity", position.get("token_amount_raw", 0))))
        cost = Decimal(str(position.get("remaining_cost_basis", position.get("amount_sda", position.get("cost_sda", 0)))))
        if raw > 0 and cost > Decimal("0.1"):
            material_positions[token] = position
    env.worker["real_positions_total"] = len(material_positions)
    env.worker["real_positions_evaluated"] = len(material_positions)
    evidence = {
        token: {
            "failure_category": None, "status": "NO_THRESHOLD",
            "wallet_verification_status": "UNCHANGED",
            "last_successful_evaluation": accounting["generated_at"],
            "timestamp": accounting["generated_at"], "price_age_seconds": 0,
        }
        for token in material_positions
    }
    env.files["real_sell_cycle_trace.json"] = {
        "updated_at": accounting["generated_at"],
        "current": {
            "cycle_id": accounting["generated_at"],
            "worker_sha": env.worker["worker_code_sha"],
            "worker_head_sha": env.worker["worker_head_sha"],
            "sell_stage_completion": accounting["generated_at"],
            "sell_stage_exit_code": 0,
            "positions_total": len(evidence), "positions_evaluated": len(evidence),
            "positions_skipped": 0, "rpc_failures": 0, "pending_intents": 0,
            "sell_health": "ACTIVE", "position_evidence": evidence,
        },
    }


@pytest.fixture
def env(monkeypatch):
    forbidden = Mock(side_effect=AssertionError("blockchain/trading call from Telegram"))
    for name in ("send_transaction", "private_account", "quote_best_live_fee", "execute_buy", "rpc",
                 "persist_real_intent_before_broadcast"):
        monkeypatch.setattr(real_trader, name, forbidden)
    monkeypatch.setattr(real_trader, "wallet_address", lambda: "0x" + "c" * 40)
    monkeypatch.setattr(real_trader, "native_balance", lambda _wallet: 1000 * 10**18)
    files = {"token_metadata.json": {XEN: {"symbol": "XEN", "decimals": 18}},
             "real_accounting_state.json": {
                 "schema_version": 1, "bot_reconciliation_status": "COMPLETE",
                 "generated_at": datetime.now(timezone.utc).isoformat(),
                 "native_balance_sda": "1000", "open_positions": []},
             "positions.json": {"positions": {}},
             "market_source_state.json": {
                 "source_health": "HEALTHY",
                 "last_successful_market_at": datetime.now(timezone.utc).isoformat()},
             "whale_state.json": {"updated_at": datetime.now(timezone.utc).isoformat(),
                                  "last_successful_whale_at": datetime.now(timezone.utc).isoformat(),
                                  "whale_source_health": "HEALTHY"}}
    holder = SimpleNamespace(state=_state(), worker={"accounting_sync_health_version": 1,
                             "enabled": True, "dry_run": False, "worker_code_approval": "APPROVED",
                             "code_integrity": "OK", "worker_code_sha": "a" * 40,
                             "worker_head_sha": "b" * 40, "worker_pinned_fingerprint": "c" * 64,
                             "worker_run_id": "12345", "syncStatus": "FRESH",
                             "lastWorkerHeartbeat": datetime.now(timezone.utc).isoformat(),
                             "lastSuccessfulWalletSync": datetime.now(timezone.utc).isoformat(),
                             "updated_at": datetime.now(timezone.utc).isoformat(),
                             "last_successful_scan_at": datetime.now(timezone.utc).isoformat()}, files=files,
                             forbidden=forbidden)
    monkeypatch.setattr(rb, "_state", lambda _d: holder.state)
    monkeypatch.setattr(rb, "_load_worker_status", lambda _d: holder.worker)
    monkeypatch.setattr(rb, "_remote_json", lambda _d, path: files.get(path, {}))
    holder.dashboard = SimpleNamespace(load=lambda path, default: files.get(path, default))
    _set_state(holder, holder.state)
    return holder


def _set_signals(env, rows):
    ready = {}
    for row in rows:
        is_ready = row["status"] == "BUY"
        ready[row["address"].lower()] = {"ready": is_ready,
            "reason": "READY" if is_ready else "NO_SIGNAL"}
    env.files["real_buy_signal_state.json"] = {
        "schema_version": 1, "updated_at": datetime.now(timezone.utc).isoformat(),
        "history": {}, "temporal_history": {}, "cooldowns": {}, "risk_circuit": {},
        "buy_ready": ready, "consumed_signal_ids": [], "market_data_status": "OK",
    }


def _home(env, monkeypatch, rows):
    _set_signals(env, rows)
    monkeypatch.setattr(telegram_home, "scanner_candidates", lambda _d, signal_state=None: rows)
    monkeypatch.setattr(telegram_home.real_bot_views, "_get_data", lambda _d: None)
    text = telegram_home.buy_scanner_text(env.dashboard)
    env.forbidden.assert_not_called()
    return text


def test_worker_snapshot_digest_mismatch_does_not_invalidate_live_sell_admission(env):
    env.worker["lastBlockchainSnapshotSha256"] = "0" * 64
    real = telegram_home.real_capacity(env.dashboard)
    assert real is not None
    assert real["positions_verified"] is True
    assert real["admission_verified"] is True


def test_worker_snapshot_block_mismatch_does_not_invalidate_live_sell_admission(env):
    env.worker["lastBlockchainSnapshotBlock"] += 1
    real = telegram_home.real_capacity(env.dashboard)
    assert real is not None
    assert real["positions_verified"] is True
    assert real["admission_verified"] is True


def test_bot_accounting_degradation_does_not_hide_live_sell_verified_admission(env, monkeypatch):
    env.files["real_accounting_sync_health.json"]["status"] = "DEGRADED"
    env.files["real_accounting_sync_health.json"]["full_wallet_reconciliation_status"] = "COMPLETE"
    text = _home(env, monkeypatch, _rows(_row("XEN", "BUY")))
    real = telegram_home.real_capacity(env.dashboard)
    assert real is not None
    assert real["positions_verified"] is True
    assert real["admission_verified"] is True
    scanner_rows, real, diagnostics = telegram_home._scanner_inputs(env.dashboard)
    assert diagnostics["buy_data"] == "FRESH"
    assert diagnostics["admission"] == "AVAILABLE"
    assert diagnostics["bot_accounting"] == "STALE"
    assert "REAL BUY: 🟢 READY" in text


def test_full_wallet_degradation_does_not_hide_verified_bot_admission(env):
    # A fresh BOT checkpoint is sufficient for BOT admission; unrelated
    # FULL WALLET incompleteness remains a separate valuation status.
    env.worker = {
        **env.worker,
        "syncStatus": "DEGRADED",
        "lastSuccessfulWalletSync": (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat(),
        "lastSuccessfulBotWalletSync": datetime.now(timezone.utc).isoformat(),
        "lastSyncError": "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE",
    }
    real = telegram_home.real_capacity(env.dashboard)
    assert real is not None
    assert real["positions"] == 8
    assert real["admission_verified"] is True
    assert telegram_home.real_gate(real, XEN) == ("READY", None)


def test_verified_snapshot_native_balance_is_used_when_telegram_rpc_is_unavailable(env, monkeypatch):
    stamp = datetime.now(timezone.utc).isoformat()
    _set_state(env, _state(count=9, cost=30))
    snapshot = env.files["real_accounting_state.json"]
    snapshot.update({
        "native_balance_sda": "276.452531573728801913",
        "validation": {
            "native_balance_verified": True,
            "native_balance_index_verified": True,
            "native_balance_index_lag_zero": True,
            "all_pagination_exhausted": True,
        },
    })
    env.files["real_accounting_sync_health.json"] = {"status": "COMPLETE"}
    env.worker.update({
        "real_capacity_expansion_enabled": True,
        "real_max_open_positions": 15,
        "real_capital_cap_sda": 450,
        "real_buy_size_sda": 30,
        "syncStatus": "DEGRADED",
        "lastSyncError": "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE",
        "lastSuccessfulBotWalletSync": stamp,
    })
    monkeypatch.setattr(telegram_home.wallet_reconciliation, "bot_admission_health", lambda *args: (True, None))
    monkeypatch.setattr(real_trader, "native_balance", lambda _wallet: None)
    real = telegram_home.real_capacity(env.dashboard)
    assert real is not None
    assert real["native_balance_source"] == "VERIFIED_ACCOUNTING_SNAPSHOT"
    assert real["native_available"] == pytest.approx(276.4525315737)
    assert real["capacity_values_verified"] is True
    assert real["admission_verified"] is True


def test_approved_15_position_worker_profile_is_verified_by_telegram(env):
    stamp = datetime.now(timezone.utc).isoformat()
    _set_state(env, _state(count=9, cost=30))
    env.worker.update({
        "real_capacity_expansion_enabled": True,
        "real_max_open_positions": cfg.REAL_CAPACITY_TARGET_MAX_POSITIONS,
        "real_capital_cap_sda": cfg.REAL_CAPACITY_TARGET_CAPITAL_SDA,
        "real_buy_size_sda": cfg.position_sda(),
        "syncStatus": "DEGRADED",
        "lastSyncError": "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE",
        "lastSuccessfulBotWalletSync": stamp,
        "lastWorkerHeartbeat": stamp,
        "last_real_sell_evaluation_at": stamp,
    })
    real = telegram_home.real_capacity(env.dashboard)
    assert real is not None
    assert real["max_positions"] == 15
    assert real["cap"] == 450.0
    assert real["positions"] == 9
    assert real["admission_verified"] is True


def test_verified_full_position_limit_wins_over_degraded_buy_admission(env):
    _set_state(env, _state(count=10, cost=1))
    env.worker = {**env.worker, "syncStatus": "DEGRADED"}
    real = telegram_home.real_capacity(env.dashboard)
    assert real is not None
    assert real["positions"] == 10
    assert real["admission_verified"] is False
    state, reason, _ = telegram_home.real_buy_status([], real, "FRESH")
    assert (state, reason) == ("BLOCKED", "Position limit")
    assert telegram_home._buy_label(state, reason) == "BLOCKED — POSITION LIMIT"


def test_indicative_marks_never_change_real_buy_capacity_or_gate(env):
    _set_state(env, _state(count=8, cost=20))
    before = telegram_home.real_capacity(env.dashboard)
    accounting = env.files["real_accounting_state.json"]
    accounting["wallet_valuation"] = {"wallet_assets": [{
        "contract": XEN, "token": "XEN", "category": "BOT", "quantity": "100",
        "balance_verified": True, "decimals_verified": True,
        "spot_mark_price_sda": "999999999", "spot_mark_value_sda": "99999999900",
    }]}
    env.files["real_accounting_sync_health.json"]["snapshot_sha256"] = (
        real_accounting_health.snapshot_digest(accounting))
    env.worker["lastBlockchainSnapshotSha256"] = real_accounting_health.snapshot_digest(accounting)
    after = telegram_home.real_capacity(env.dashboard)
    assert before["positions"] == after["positions"] == 8
    assert before["deployed"] == after["deployed"]
    assert before["available"] == after["available"]
    assert telegram_home.real_gate(before, XEN) == telegram_home.real_gate(after, XEN)


def test_capacity_counts_only_material_positions_and_actual_basis(env):
    dust = {"remaining_quantity": 55649068659320, "remaining_cost_basis": "0.0000035", "last_market_price": "0.068"}
    closed = {"remaining_quantity": 0, "remaining_cost_basis": "0"}
    _set_state(env, _state(count=6, cost=20, extra={XEN: dust, "0x" + "c" * 40: closed,
                                               "0x" + "d" * 40: _position(30), "0x" + "e" * 40: _position(24)}))
    real = telegram_home.real_capacity(env.dashboard)
    assert real["positions"] == 8
    assert real["deployed"] == pytest.approx(174.0)
    assert real["available"] == pytest.approx(126.0)
    assert real["cap"] == cfg.TRADING_WALLET_CAPITAL_SDA


def test_next_buy_and_cap_follow_running_worker_config_not_hardcoded(env, monkeypatch):
    env.worker = {**env.worker, "real_buy_size_sda": 25.0, "real_capital_cap_sda": 250.0,
                  "real_max_open_positions": 9}
    real = telegram_home.real_capacity(env.dashboard)
    assert (real["next_buy"], real["cap"], real["max_positions"]) == (25.0, 250.0, 9)
    env.worker = {**env.worker, "enabled": True, "dry_run": False, "real_buy_size_sda": None}
    monkeypatch.setattr(cfg, "POSITION_DEFAULT_SDA", 20.0)
    monkeypatch.setattr(cfg, "POSITION_MAX_SDA", 20.0)
    assert telegram_home.real_capacity(env.dashboard)["next_buy"] == 20.0
    source = (ROOT / "telegram_home.py").read_text(encoding="utf-8")
    assert not re.search(r"\b(30|300|20|200)(\.0)?\b", source.replace("V30", ""))


def test_buy_scanner_screen_shows_real_signals_without_paper_summary(env, monkeypatch):
    text = _home(env, monkeypatch, _rows(_row("IDM", "WATCH", 77), _row("AGFU", "NO", 52, phase="NO")))
    assert "🔥 REAL BUY SCANNER" in text
    assert "BUY-ready: 0 | WATCH: 1" in text
    assert "Available capital: 140 SDA" in text
    assert "Next BUY: 30 SDA" in text
    assert "REAL BUY: 🟡 NO QUALIFYING SIGNAL" in text
    assert "🧪 PAPER" not in text and "🎯" not in text and "IDM" in text
    assert "PAPER" in [b["callback_data"] for row in telegram_home.home_keyboard()["inline_keyboard"] for b in row]


def test_ready_signal_with_capacity_shows_best_candidate(env, monkeypatch):
    rows = _rows(_row("ACV", "BUY", 89, blocked=False, phase="CONFIRMATION"), _row("IDM", "WATCH", 77))
    text = _home(env, monkeypatch, rows)
    assert "BUY-ready: 1" in text and "WATCH: 1" in text
    assert "REAL BUY: 🟢 READY" in text
    assert "1. IDM — 77/100" in text
    assert "debug gate text" not in text


def test_ready_signal_blocked_by_position_limit(env, monkeypatch):
    _set_state(env, _state(count=10, cost=1))
    text = _home(env, monkeypatch, _rows(_row("ACV", "BUY", 89, blocked=False, phase="CONFIRMATION")))
    assert "REAL BUY: 🟡 BLOCKED — POSITION LIMIT" in text
    assert telegram_home.real_capacity(env.dashboard)["positions"] == 10


def test_ready_signal_blocked_by_capital(env, monkeypatch):
    _set_state(env, _state(count=8, cost=35))  # 280 + 30 > 300
    text = _home(env, monkeypatch, _rows(_row("ACV", "BUY", 89, blocked=False, phase="CONFIRMATION")))
    assert "REAL BUY: 🟡 BLOCKED — CAPITAL LIMIT" in text
    assert "Available capital: 20 SDA" in text


def test_real_held_token_blocks_but_paper_capacity_is_irrelevant(env, monkeypatch):
    held = "0x" + "f" * 40
    _set_state(env, _state(count=7, extra={held: _position(20)}))
    rows = _rows(_row("HELD", "BUY", 90, blocked=False, phase="IGNITION", address=held))
    assert "REAL BUY: 🟡 BLOCKED — ALREADY HELD" in _home(env, monkeypatch, rows)
    _set_state(env, _state(count=7))
    env.files["positions.json"] = {"positions": {f"p{i}": {} for i in range(10)}}
    assert "REAL BUY: 🟢 READY" in _home(env, monkeypatch, rows)


def test_pending_buy_is_pending(env, monkeypatch):
    _set_state(env, _state(count=8, pending={"0x" + "a" * 40: {"position_sda": 30.0}}))
    text = _home(env, monkeypatch, _rows(_row("IDM", "WATCH", 77)))
    assert "REAL BUY: ⚪ UNVERIFIED" in text
    assert "Available capital: 110 SDA" in text
    capacity = telegram_home.real_capacity(env.dashboard)
    assert capacity["positions"] == 8
    assert capacity["reserved_positions"] == 9


def test_stale_scanner_shows_data_stale_without_counts_or_candidate(env, monkeypatch):
    rows = _rows(_row("ACV", "BUY", 89, blocked=False, phase="CONFIRMATION"), age_seconds=3600)
    _set_signals(env, rows)
    env.files["real_buy_signal_state.json"]["updated_at"] = (
        datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    monkeypatch.setattr(telegram_home, "scanner_candidates", lambda _d, signal_state=None: rows)
    monkeypatch.setattr(telegram_home.real_bot_views, "_get_data", lambda _d: None)
    text = telegram_home.buy_scanner_text(env.dashboard)
    scanner_rows, _real, diagnostics = telegram_home._scanner_inputs(env.dashboard)
    assert diagnostics["buy_data"] == "STALE"
    assert "BUY-ready:" not in text and "ACV" not in text
    assert "REAL BUY: 🟡 DATA STALE" in text
    unknown = telegram_home.ScannerRows([_row("ACV", "BUY", 89, blocked=False)])
    assert telegram_home._scanner_stale(unknown)


def test_whale_source_failure_fails_closed_and_recovers_automatically(env, monkeypatch):
    rows = _rows(_row("ACV", "BUY", 89, blocked=False, phase="CONFIRMATION"))
    env.files["whale_state.json"] = {
        "updated_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        "last_successful_whale_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        "whale_source_health": "SOURCE_UNAVAILABLE",
        "last_error_http_status": 521,
    }
    degraded = _home(env, monkeypatch, rows)
    scanner_rows, _real, diagnostics = telegram_home._scanner_inputs(env.dashboard)
    assert diagnostics["buy_data"] == "UNAVAILABLE"
    assert "REAL BUY: ⚪ UNVERIFIED" in degraded
    assert "BUY-ready:" not in degraded

    env.files["whale_state.json"] = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "last_successful_whale_at": datetime.now(timezone.utc).isoformat(),
        "whale_source_health": "HEALTHY",
    }
    recovered = _home(env, monkeypatch, rows)
    assert "REAL BUY: 🟢 READY" in recovered

    env.files.pop("market_source_state.json")
    env.worker = {**env.worker, "market_source_health": "STALE"}
    worker_degraded = _home(env, monkeypatch, rows)
    assert "REAL BUY: 🟡 DATA STALE" in worker_degraded


def test_market_source_failure_fails_closed_and_recovers_automatically(env, monkeypatch):
    rows = _rows(_row("ACV", "BUY", 89, blocked=False, phase="CONFIRMATION"))
    env.files["market_source_state.json"] = {
        "source_health": "SOURCE_UNAVAILABLE",
        "last_successful_market_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
    }
    degraded = _home(env, monkeypatch, rows)
    assert "REAL BUY: ⚪ UNVERIFIED" in degraded
    assert "BUY-ready:" not in degraded

    env.files["market_source_state.json"] = {
        "source_health": "HEALTHY",
        "last_successful_market_at": datetime.now(timezone.utc).isoformat(),
    }
    recovered = _home(env, monkeypatch, rows)
    assert "REAL BUY: 🟢 READY" in recovered


def test_explicitly_stale_source_health_is_not_overridden_by_recent_timestamps(env, monkeypatch):
    rows = _rows(_row("ACV", "BUY", 89, blocked=False, phase="CONFIRMATION"))
    recent = datetime.now(timezone.utc).isoformat()
    env.files["market_source_state.json"] = {
        "source_health": "STALE", "last_successful_market_at": recent}
    market_stale = _home(env, monkeypatch, rows)
    assert "REAL BUY: 🟡 DATA STALE" in market_stale

    env.files["market_source_state.json"]["source_health"] = "HEALTHY"
    env.files["whale_state.json"]["whale_source_health"] = "STALE"
    whale_stale = _home(env, monkeypatch, rows)
    assert "REAL BUY: 🟡 DATA STALE" in whale_stale


def test_watch_is_never_counted_or_labelled_buy_ready(env, monkeypatch):
    rows = _rows(_row("IDM", "WATCH", 99, blocked=True, phase="WATCH"))
    assert telegram_home._counts(rows) == (0, 1)
    detail = _home(env, monkeypatch, rows)
    assert "1. IDM — 99/100" in detail and "BUY-ready: 0" in detail


def test_status_mirrors_shared_engine_buy_decision():
    assert telegram_home._status({"real_buy_ready": True, "pump_phase": "WATCH"}) == "BUY"
    assert telegram_home._status({"real_buy_ready": False, "pump_phase": "CONFIRMATION"}) == "NO"
    assert telegram_home._status({"real_buy_ready": False, "pump_phase": "WATCH"}) == "WATCH"


def test_buy_scanner_detail_shows_real_gate_per_ready_signal(env, monkeypatch):
    _set_state(env, _state(count=8, cost=35))
    rows = _rows(_row("ACV", "BUY", 89, blocked=False, phase="CONFIRMATION"), _row("IDM", "WATCH", 77))
    text = _home(env, monkeypatch, rows)
    assert "REAL BUY: 🟡 BLOCKED — CAPITAL LIMIT" in text
    assert "1. IDM — 77/100" in text
    detail = telegram_home.buy_scanner_text(env.dashboard, detail=True)
    assert detail.startswith("🔍 REAL BUY SCANNER • DETAIL")
    assert "ACV" in detail and "CAPITAL LIMIT" in detail
    env.forbidden.assert_not_called()


def test_trading_strategy_modules_unchanged_by_presentation():
    import swing_sell_v2 as policy
    from decimal import Decimal
    assert (policy.LOSS_EXIT_PNL, policy.PARTIAL_TRIGGER_PNL, policy.HARD_TP_PNL) == (
        Decimal("-0.50"), Decimal("0.25"), Decimal("0.50"))
    source = (ROOT / "telegram_home.py").read_text(encoding="utf-8")
    for forbidden in ("execute_buy", "send_transaction", "evaluate_position", "paper_champion_config"):
        assert forbidden not in source



def test_stale_worker_heartbeat_blocks_buy_even_with_fresh_wallet_snapshot(env, monkeypatch):
    stale = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    _set_state(env, _state(count=8))
    env.worker["updated_at"] = stale
    env.worker["lastWorkerHeartbeat"] = stale
    rows = _rows(_row("XEN", "WATCH"))
    _set_signals(env, rows)
    monkeypatch.setattr(telegram_home, "scanner_candidates", lambda _d, signal_state=None: rows)
    scanner_rows, real, diagnostics = telegram_home._scanner_inputs(env.dashboard)
    assert scanner_rows == rows
    assert real is None
    assert diagnostics["buy_data"] == "FRESH"
    assert diagnostics["admission"] == "UNVERIFIED"


def test_naive_wallet_and_sell_timestamps_are_unverified(env):
    naive_stamp=datetime.now().replace(tzinfo=None).isoformat()
    env.worker = {**env.worker,
                  "lastSuccessfulWalletSync": naive_stamp,
                  "lastSuccessfulBotWalletSync": naive_stamp,
                  "real_sell_protection": "ACTIVE",
                  "last_real_sell_evaluation_at": datetime.now().replace(tzinfo=None).isoformat(),
                  "code_integrity": "OK"}
    scanner_rows, _real, diagnostics = telegram_home._scanner_inputs(env.dashboard)
    assert diagnostics["wallet_sync"] == "UNVERIFIED"
    assert diagnostics["real_sell"] == "UNVERIFIED"


def test_stale_token_quotes_are_separate_from_fresh_scan_and_capacity(env, monkeypatch):
    row = _row("ACV", "WATCH")
    row["decision"]["data_age_sec"] = 301
    env.worker = {**env.worker, "real_sell_protection": "ACTIVE",
                  "last_real_sell_evaluation_at": datetime.now(timezone.utc).isoformat(),
                  "real_positions_total": 8, "real_positions_evaluated": 8,
                  "code_integrity": "OK"}
    text = _home(env, monkeypatch, _rows(row))
    scanner_rows, _real, diagnostics = telegram_home._scanner_inputs(env.dashboard)
    assert diagnostics["buy_data"] == "FRESH"
    assert diagnostics["fresh_quotes"] == 0
    assert diagnostics["buy_signal"] == "NO QUALIFYING SIGNAL"
    assert "REAL BUY: 🟡 NO QUALIFYING SIGNAL" in text


def test_partial_external_wallet_does_not_hide_bot_capacity(env, monkeypatch):
    _set_state(env, _state(count=10, cost=1))
    accounting = env.files["real_accounting_state.json"]
    accounting["wallet_value_complete"] = False
    accounting["wallet_valuation"] = {"unpriced_assets": [
        {"token": "JOINIT"}, {"token": "NXS"}]}
    env.files["real_accounting_sync_health.json"]["snapshot_sha256"] = (
        real_accounting_health.snapshot_digest(accounting))
    env.worker["lastBlockchainSnapshotSha256"] = real_accounting_health.snapshot_digest(accounting)
    env.worker = {**env.worker, "real_sell_protection": "ACTIVE",
                  "last_real_sell_evaluation_at": datetime.now(timezone.utc).isoformat(),
                  "real_positions_total": 10, "real_positions_evaluated": 10,
                  "code_integrity": "OK"}
    text = _home(env, monkeypatch, _rows(_row("ACV", "WATCH")))
    scanner_rows, _real, diagnostics = telegram_home._scanner_inputs(env.dashboard)
    assert diagnostics["positions"] == "10/10 (verified)"
    assert diagnostics["admission"] == "POSITION LIMIT"
    assert diagnostics["bot_accounting"] == "CURRENT"
    assert diagnostics["full_wallet_reconciliation"] == "INCOMPLETE"
    assert diagnostics["unpriced_names"] == ["JOINIT", "NXS"]
    assert "REAL BUY: 🟡 BLOCKED — POSITION LIMIT" in text


def test_fresh_sell_coverage_verifies_position_limit_even_when_accounting_is_degraded(env, monkeypatch):
    _set_state(env, _state(count=10, cost=1))
    env.files["real_accounting_sync_health.json"]["status"] = "DEGRADED"
    env.worker = {**env.worker, "real_positions_total": 10, "real_max_open_positions": 10}
    text = _home(env, monkeypatch, _rows(_row("ACV", "BUY", 89, blocked=False)))
    scanner_rows, real, diagnostics = telegram_home._scanner_inputs(env.dashboard)
    assert real is not None
    assert real["positions_verified"] is True
    assert diagnostics["positions"] == "10/10 (verified)"
    assert diagnostics["admission"] == "POSITION LIMIT"
    assert "REAL BUY: 🟡 BLOCKED — POSITION LIMIT" in text
    assert telegram_home.real_capacity(env.dashboard)["positions"] == 10



def test_fresh_scanner_with_no_fresh_token_quotes_is_not_data_stale(env, monkeypatch):
    # The scanner and both upstream sources are current, but the latest
    # on-chain transaction/quote is old. This is NO SIGNAL, not API outage.
    rows = _rows(_row("OLD", "NO", 42, phase="NO"))
    rows[0]["decision"]["data_age_sec"] = 900
    text = _home(env, monkeypatch, rows)
    scanner_rows, _real, diagnostics = telegram_home._scanner_inputs(env.dashboard)
    assert diagnostics["market_source"] == "HEALTHY"
    assert diagnostics["buy_data"] == "FRESH"
    assert diagnostics["buy_signal"] == "NO QUALIFYING SIGNAL"
    assert "REAL BUY: 🟡 NO QUALIFYING SIGNAL" in text
    assert "DATA STALE" not in text


def test_naive_or_future_scanner_cycle_is_stale(env, monkeypatch):
    rows = _rows(_row("OLD", "NO", 42, phase="NO"))
    rows.updated_at = "2026-12-16T23:59:59"
    assert telegram_home._scanner_stale(rows)
    rows.updated_at = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
    assert telegram_home._scanner_stale(rows)



def test_qualifying_buy_signal_remains_visible_when_real_capacity_is_full(env, monkeypatch):
    _set_state(env, _state(count=10, cost=1))
    rows = _rows(_row("ACV", "NO", 89, blocked=True, phase="CONFIRMATION"))
    _set_signals(env, rows)
    signal = env.files["real_buy_signal_state.json"]["buy_ready"][rows[0]["address"].lower()]
    signal.update(ready=False, signal_qualifying=True, reason="REAL_POSITION_LIMIT")
    monkeypatch.setattr(telegram_home, "scanner_candidates", lambda _d, signal_state=None: rows)
    monkeypatch.setattr(telegram_home.real_bot_views, "_get_data", lambda _d: None)
    text = telegram_home.buy_scanner_text(env.dashboard)
    scanner_rows, _real, diagnostics = telegram_home._scanner_inputs(env.dashboard)
    assert diagnostics["buy_signal"] == "QUALIFYING"
    assert diagnostics["admission"] == "POSITION LIMIT"
    assert "REAL BUY: 🟡 BLOCKED — POSITION LIMIT" in text



def test_positions_remain_verified_from_live_sell_trace_when_bot_accounting_is_incomplete(env):
    _set_state(env, _state(count=9))
    now = datetime.now(timezone.utc)
    stamp = now.isoformat()
    accounting = env.files["real_accounting_state.json"]
    accounting["bot_reconciliation_status"] = "INCOMPLETE"
    health = env.files["real_accounting_sync_health.json"]
    health["status"] = "DEGRADED"
    health["bot_reconciliation_status"] = "INCOMPLETE"
    health["full_wallet_reconciliation_status"] = "INCOMPLETE"
    worker = env.worker
    worker.update({
        "syncStatus": "DEGRADED",
        "lastSyncError": "BOT_WALLET_BALANCE_VERIFICATION_INCOMPLETE",
        "real_max_open_positions": 15,
        "real_capital_cap_sda": 450,
        "lastWorkerHeartbeat": stamp,
        "last_real_sell_evaluation_at": stamp,
        "real_positions_total": 9,
        "real_positions_evaluated": 9,
    })
    state = env.files["real_trade_state.json"]
    evidence = {
        token: {
            "failure_category": None, "status": "NO_THRESHOLD",
            "wallet_verification_status": "UNCHANGED",
            "last_successful_evaluation": stamp, "timestamp": stamp,
            "price_age_seconds": 0,
        }
        for token in state["positions"]
    }
    env.files["real_sell_cycle_trace.json"] = {
        "updated_at": stamp,
        "current": {
            "cycle_id": stamp, "worker_sha": worker["worker_code_sha"],
            "worker_head_sha": worker["worker_head_sha"],
            "sell_stage_completion": stamp, "sell_stage_exit_code": 0,
            "positions_total": 9, "positions_evaluated": 9,
            "positions_skipped": 0, "rpc_failures": 0,
            "pending_intents": 0, "sell_health": "ACTIVE",
            "position_evidence": evidence,
        },
    }

    real = telegram_home.real_capacity(env.dashboard)

    assert real is not None
    assert real["positions"] == 9
    assert real["positions_verified"] is True
    assert real["max_positions"] == 15
    assert real["admission_verified"] is False
    assert real["native_available"] == 1000.0



def test_stale_accounting_snapshot_does_not_block_fresh_sell_and_native_admission(env):
    env.worker["syncStatus"] = "STALE"
    env.worker["lastSyncError"] = "stale blockchain snapshot (1282s old)"
    real = telegram_home.real_capacity(env.dashboard)
    assert real is not None
    assert real["positions_verified"] is True
    assert real["admission_verified"] is False
    assert real["available"] == 140.0
    assert telegram_home.real_gate(real, "0x" + "1" * 40) == (
        "UNVERIFIED", "wallet admission evidence degraded"
    )

def test_home_valuation_uses_authoritative_full_wallet_completeness(monkeypatch):
    data = {
        "source": "live",
        "positions": [],
        "max_positions": 15,
        "accounting_verified": True,
        "accounting_current": True,
        "accounting_bot_reconciliation_status": "COMPLETE",
        "full_wallet_complete": False,
        # Indicative marks may cover priced assets while the full wallet remains partial.
        "indicative_full_wallet_complete": True,
        "indicative_full_wallet_value": 504.701,
        "indicative_snapshot_current": True,
        "native_balance_verified": True,
        "indicative_native_sda": 276.4525,
        "real_sell_status": "ACTIVE",
        "market_status": "HEALTHY",
    }
    real = {
        "positions": 9, "max_positions": 15, "positions_verified": True,
        "admission_status": "READY", "native_available": 276.4525,
        "capacity_values_verified": True, "deployed_open": 250.0,
        "cap": 450.0, "pending_capital": 0.0, "available": 200.0,
        "next_buy": 30.0,
    }
    monkeypatch.setattr(telegram_home.real_bot_views, "_get_data", lambda _dashboard: data)
    monkeypatch.setattr(telegram_home, "_scanner_inputs",
                        lambda _dashboard, portfolio_data=None: ([], real, {"buy_data": {}}))
    monkeypatch.setattr(telegram_home, "real_buy_status",
                        lambda *_args: ("NO QUALIFYING SIGNAL", None, None))
    monkeypatch.setattr(telegram_home, "_buy_label", lambda *_args: "NO QUALIFYING SIGNAL")

    model = telegram_home.presentation_model(SimpleNamespace())
    rendered = telegram_home.real_trading_text(model)
    assert model["valuation_status"] == "PARTIAL"
    assert "Portfolio: 504.7010 SDA (partial)" in rendered
    assert "Valuation: 🟡 PARTIAL" in rendered

