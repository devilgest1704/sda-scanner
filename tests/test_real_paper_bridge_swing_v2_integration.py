"""Production bridge -> Swing SELL V2 integration tests; never broadcast transactions."""
import copy
import json
import os
import tempfile
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from requests.exceptions import ReadTimeout

import real_market_price as market_prices
import real_paper_bridge as bridge
import real_wallet_reconciliation
import real_swing_sell_executor as executor
import real_trader
import real_trading_config as cfg
import swing_sell_v2 as policy

TOKEN = "0x" + "a" * 40
TOKEN2 = "0x" + "b" * 40
WALLET = "0x" + "c" * 40


def _snapshot(price):
    stamp = datetime.now(timezone.utc).isoformat()
    return {"updated_at": stamp, "tokens": {
        TOKEN: {"price_in_sda": str(price), "last_transaction": stamp}
    }}


def _run_case(price=None, unavailable=False, buy_data_available=True, paper_open=False,
              paper_unavailable=False, wallet_sync_exception=False,
              ledger_write_exception=False, wallet_sync_incomplete=False,
              missing_cost_basis=False, second_position=False,
              first_position_read_timeout=False):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        paper_file = root / "positions.json"
        bridge_state_file = root / "bridge_state.json"
        events_file = root / "bridge_events.json"
        executor_state_file = root / "real_trade_state.json"
        paper_positions = {}
        if paper_open:
            paper_positions[TOKEN] = {"symbol": "TEST", "opened_at": datetime.now(timezone.utc).isoformat()}
        paper_file.write_text(json.dumps({"positions": paper_positions}), encoding="utf-8")
        if paper_unavailable:
            paper_file.write_text("{malformed", encoding="utf-8")
        bridge_state_file.write_text(json.dumps({
            "initialized": True, "paper_positions": [] if paper_open else [TOKEN],
            "pending_buy": [], "pending_sell": [],
        }), encoding="utf-8")

        real_state = {
            "sell_strategy_version": policy.STRATEGY_VERSION,
            "positions": {TOKEN: {
                "token": TOKEN, "symbol": "TEST", "buy_tx": "buy-fixture",
                "token_amount_raw": 1000, "remaining_quantity": 1000,
                "amount_sda": 0 if missing_cost_basis else 20,
                "remaining_cost_basis": "0" if missing_cost_basis else "20",
                "cost_basis_status": "UNKNOWN" if missing_cost_basis else "VERIFIED",
                "wallet_available_quantity": 1000,
                "source": "MANUAL", "sellManagementEnabled": True,
            }},
            "pending_buys": {}, "pending_sells": {},
            "sell_intents": {}, "sell_intent_counters": {}, "trades": [],
            "lastSuccessfulWalletSync": "previous-success",
        }
        if second_position:
            real_state["positions"][TOKEN2] = {
                "token": TOKEN2, "symbol": "TEST2", "buy_tx": "buy-fixture-2",
                "token_amount_raw": 1000, "remaining_quantity": 1000,
                "amount_sda": 20, "remaining_cost_basis": "20",
                "cost_basis_status": "VERIFIED", "wallet_available_quantity": 1000,
                "source": "MANUAL", "sellManagementEnabled": True,
            }
        snapshot = ({"updated_at": "2020-01-01T00:00:00Z", "tokens": {}}
                    if unavailable else _snapshot(price))
        if second_position and not unavailable:
            second_stamp = datetime.now(timezone.utc).isoformat()
            snapshot["tokens"][TOKEN2] = {
                "price_in_sda": str(price), "last_transaction": second_stamp
            }

        def load_state():
            return real_state

        def save_state(value):
            saved = copy.deepcopy(value)
            real_state.clear()
            real_state.update(saved)

        write_failed = {"value": False}
        def save_state_with_optional_failure(value):
            if ledger_write_exception and not write_failed["value"]:
                write_failed["value"] = True
                raise RuntimeError("REAL ledger write failed")
            return save_state(value)

        send_transaction = Mock(side_effect=AssertionError("transaction broadcast attempted"))
        execute_buy = Mock(side_effect=AssertionError("REAL BUY attempted with unavailable data"))
        def reconcile_wallet(token):
            if first_position_read_timeout and str(token).lower() == TOKEN:
                raise ReadTimeout("RPC read timeout")
            return {"status": "UNCHANGED"}
        wallet_reconcile = Mock(side_effect=reconcile_wallet)
        wallet_sync = Mock(return_value={"ok": True, "syncStatus": "FRESH", "imported": [],
                                           "botWalletBalancesVerified": True,
                                           "fullWalletBalancesVerified": True,
                                           "lastSuccessfulWalletSync": datetime.now(timezone.utc).isoformat(),
                                           "lastSuccessfulBotWalletSync": datetime.now(timezone.utc).isoformat(),
                                           "lastSuccessfulReconciliation": datetime.now(timezone.utc).isoformat()})
        if wallet_sync_exception:
            wallet_sync.side_effect = RuntimeError("wallet snapshot persistence failed")
        if wallet_sync_incomplete:
            wallet_sync.return_value = {"ok": False, "syncStatus": "DEGRADED",
                                        "syncError": "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE",
                                        "botWalletBalancesVerified": True,
                                        "fullWalletBalancesVerified": False, "imported": []}
        with ExitStack() as stack:
            stack.enter_context(patch.object(bridge, "STATE_FILE", bridge_state_file))
            stack.enter_context(patch.object(bridge, "EVENTS_FILE", events_file))
            stack.enter_context(patch.object(real_wallet_reconciliation, "reconcile_manual_buys",
                side_effect=wallet_sync))
            stack.enter_context(patch.object(market_prices, "load_market_snapshot", return_value=snapshot))
            stack.enter_context(patch.object(market_prices, "load_token_metadata", return_value={}))
            stack.enter_context(patch.object(market_prices, "newest_supabase_price", return_value=None))
            stack.enter_context(patch.object(real_trader, "load_state", side_effect=load_state))
            stack.enter_context(patch.object(
                real_trader, "save_state", side_effect=save_state_with_optional_failure))
            stack.enter_context(patch.object(real_trader, "execute_buy", execute_buy))
            stack.enter_context(patch.object(real_trader, "token_decimals", return_value=0))
            stack.enter_context(patch.object(real_trader, "wallet_address", return_value=WALLET))
            stack.enter_context(patch.object(real_trader, "send_transaction", send_transaction))
            stack.enter_context(patch.object(real_trader, "token_balance",
                                             side_effect=AssertionError("unexpected wallet RPC")))
            stack.enter_context(patch.object(executor, "reconcile_position_wallet",
                                             wallet_reconcile))
            stack.enter_context(patch.object(cfg, "REAL_TRADING_ENABLED", True))
            # Bridge enters live mode; executor is separately forced into dry-run.
            stack.enter_context(patch.object(cfg, "REAL_TRADING_DRY_RUN", True))
            stack.enter_context(patch.object(cfg, "STATE_FILE", str(executor_state_file)))
            stack.enter_context(patch.dict(os.environ, {
                "REAL_TRADING_ENABLED": "true",
                "REAL_TRADING_DRY_RUN": "false",
                "GH_TOKEN": "",
            }))
            resolver = stack.enter_context(patch.object(
                market_prices, "resolve_market_price", wraps=market_prices.resolve_market_price))
            evaluate = stack.enter_context(patch.object(
                executor, "evaluate_position", wraps=executor.evaluate_position))
            decide = stack.enter_context(patch.object(
                policy, "decide", wraps=policy.decide))
            result = bridge.reconcile()

        # migrate_if_needed() is not mocked: persisted V2 state makes this a
        # real post-migration reconciliation and allows the SELL loop to run.
        assert real_state["sell_strategy_version"] == policy.STRATEGY_VERSION
        sell_rows = [x for x in result["actions"] if x.get("action") == "SELL_DECISION"]
        expected_rows = 2 if second_position else 1
        assert len(sell_rows) == expected_rows, f"bridge_result={result!r}; real_state={real_state!r}"
        assert resolver.call_count == (1 if first_position_read_timeout else expected_rows)
        assert send_transaction.call_count == 0
        return (sell_rows if second_position else sell_rows[0], real_state, evaluate.call_count, decide.call_count,
            wallet_reconcile.call_count, execute_buy.call_count)


def test_fresh_normal_pnl_reaches_executor_and_policy_then_holds():
    row, state, evaluate_calls, decide_calls, _wallet_calls, _buy_calls = _run_case("0.0202")
    assert row["decision_price"] == 0.0202
    assert row["action"] == "SELL_DECISION"
    assert row["decision_action"] == "HOLD"
    assert evaluate_calls == 1
    assert decide_calls == 1
    assert state["pending_sells"] == {}
    assert state["syncStatus"] == "FRESH"
    assert row["failure_category"] is None
    assert row["wallet_verification_status"] == "UNCHANGED"
    assert row["timestamp"] == row["at"]
    assert row["last_successful_evaluation"] == row["at"]


def test_minus_50_percent_creates_full_sell_decision_without_broadcast():
    row, state, evaluate_calls, decide_calls, _wallet_calls, _buy_calls = _run_case("0.01")
    assert row["action"] == "SELL_DECISION"
    assert row["decision_action"] == "SELL"
    assert row["status"] == "DRY_RUN"
    assert evaluate_calls == 1
    assert decide_calls == 1
    intent = state["pending_sells"][TOKEN]
    assert intent["sell_reason"] == "STOP_LOSS"
    assert intent["requested_percentage"] == 100.0


def test_plus_25_percent_creates_one_20_percent_partial_without_broadcast():
    row, state, evaluate_calls, decide_calls, _wallet_calls, _buy_calls = _run_case("0.025")
    assert row["action"] == "SELL_DECISION"
    assert row["decision_action"] == "SELL"
    assert row["status"] == "DRY_RUN"
    assert evaluate_calls == 1
    assert decide_calls == 1
    intent = state["pending_sells"][TOKEN]
    assert intent["sell_reason"] == "PROFIT_PARTIAL_25"
    assert intent["requested_percentage"] == 20.0


def test_plus_50_percent_creates_full_sell_decision_without_broadcast():
    row, state, evaluate_calls, decide_calls, _wallet_calls, _buy_calls = _run_case("0.03")
    assert row["action"] == "SELL_DECISION"
    assert row["decision_action"] == "SELL"
    assert row["status"] == "DRY_RUN"
    assert evaluate_calls == 1
    assert decide_calls == 1
    intent = state["pending_sells"][TOKEN]
    assert intent["sell_reason"] == "HARD_TP"
    assert intent["requested_percentage"] == 100.0


def test_price_unavailable_holds_without_executor_or_transaction():
    row, state, evaluate_calls, decide_calls, _wallet_calls, _buy_calls = _run_case(unavailable=True)
    assert row["status"] == "PRICE_UNAVAILABLE"
    assert row["failure_category"] == "MARKET_PRICE_UNAVAILABLE"
    assert row["wallet_verification_status"] == "UNCHANGED"
    assert row["timestamp"] == row["at"]
    assert row["last_successful_evaluation"] is None
    assert row["price_age_seconds"] is None
    health = bridge.sell_health([row], {TOKEN: {"symbol": "TEST"}})
    assert health["protection_status"] == "DEGRADED"
    assert health["evaluated"] == 0
    assert health["positions_skipped"] == 1
    assert evaluate_calls == 0
    assert decide_calls == 0
    assert state["pending_sells"] == {}


def test_one_position_rpc_timeout_does_not_skip_other_position_evaluation():
    rows, state, evaluate_calls, decide_calls, wallet_calls, buy_calls = _run_case(
        "0.0202", second_position=True, first_position_read_timeout=True)
    by_token = {row["token"]: row for row in rows}
    failed = by_token[TOKEN]
    healthy = by_token[TOKEN2]
    assert failed["status"] == "ERROR"
    assert failed["failure_category"] == "RPC_READ_TIMEOUT"
    assert failed["wallet_verification_status"] == "UNKNOWN"
    assert healthy["status"] == "NO_THRESHOLD"
    assert healthy["wallet_verification_status"] == "UNCHANGED"
    assert healthy["last_successful_evaluation"] == healthy["at"]
    assert evaluate_calls == 1
    assert decide_calls == 1
    # The SELL loop owns the single ordered wallet check for each position.
    assert wallet_calls == 2
    assert state["syncStatus"] == "DEGRADED"
    assert buy_calls == 0
    assert state["pending_sells"] == {}
    health = bridge.sell_health(rows, state["positions"])
    assert health["evaluated"] == 1
    assert health["attempted"] == 2
    assert health["positions_skipped"] == 1
    assert health["protection_status"] == "UNVERIFIED"


def test_missing_cost_basis_is_unverified_and_never_creates_sell_intent():
    row, state, evaluate_calls, decide_calls, _wallet_calls, _buy_calls = _run_case(
        "0.0202", missing_cost_basis=True)
    assert row["status"] == "INVALID_POSITION_BASIS"
    assert row["failure_category"] == "COST_BASIS_UNVERIFIED"
    assert row["wallet_verification_status"] == "UNCHANGED"
    assert row["last_successful_evaluation"] is None
    health = bridge.sell_health([row], {TOKEN: {"symbol": "TEST"}})
    assert health["protection_status"] == "UNVERIFIED"
    assert health["evaluated"] == 0
    assert health["positions_skipped"] == 1
    assert evaluate_calls == 1
    assert decide_calls == 0
    assert state["pending_sells"] == {}


def test_buy_data_outage_skips_real_buy_but_keeps_sell_and_wallet_reconciliation():
    row, state, evaluate_calls, decide_calls, wallet_calls, buy_calls = _run_case(
        "0.0202", buy_data_available=False, paper_open=True)
    assert row["decision_action"] == "HOLD"
    assert evaluate_calls == 1
    assert decide_calls == 1
    assert wallet_calls == 1
    assert buy_calls == 0


def test_paper_ledger_failure_keeps_real_sell_and_wallet_reconciliation():
    row, state, evaluate_calls, decide_calls, wallet_calls, buy_calls = _run_case(
        "0.0202", paper_unavailable=True)
    assert row["decision_action"] == "HOLD"
    assert evaluate_calls == 1
    assert decide_calls == 1
    assert wallet_calls == 1
    assert buy_calls == 0



def test_wallet_sync_storage_failure_does_not_block_existing_position_sell_evaluation():
    row, _state, evaluate_calls, decide_calls, _wallet_calls, buy_calls = _run_case(
        "0.0202", wallet_sync_exception=True)
    assert row["decision_action"] == "HOLD"
    assert evaluate_calls == 1
    assert decide_calls == 1
    assert buy_calls == 0


def test_incomplete_blockchain_sync_keeps_sell_evaluation_independent():
    row, state, evaluate_calls, decide_calls, _wallet_calls, buy_calls = _run_case(
        "0.0202", wallet_sync_incomplete=True)
    assert row["decision_action"] == "HOLD"
    assert evaluate_calls == decide_calls == 1
    assert state["syncStatus"] == "DEGRADED"
    assert state["lastSyncError"] == "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE"
    assert state["lastSuccessfulWalletSync"] == "previous-success"
    assert buy_calls == 0



def test_real_ledger_write_failure_does_not_block_existing_position_sell_evaluation():
    row, _state, evaluate_calls, decide_calls, _wallet_calls, buy_calls = _run_case(
        "0.0202", ledger_write_exception=True)
    assert row["decision_action"] == "HOLD"
    assert evaluate_calls == 1
    assert decide_calls == 1
    assert buy_calls == 0


def test_broadcast_preparation_failure_is_degraded_but_decision_evaluation_is_counted():
    token = "0xbe7360fe473e65a4afee06c776440ec2e807182f"
    failure = bridge._sell_failure_category(
        "BROADCAST_PREPARATION_FAILED",
        "approval signing failed: invalid EIP-55 destination",
    )
    row = {
        "action": "SELL_DECISION",
        "token": token,
        "status": "BROADCAST_PREPARATION_FAILED",
        "failure_category": failure,
        "wallet_verification_status": "UNCHANGED",
        "decision_action": "SELL",
    }

    health = bridge.sell_health([row], {token: {"symbol": "TEST"}})
    assert failure == "SELL_EXECUTION_PREPARATION_FAILED"
    assert health["protection_status"] == "DEGRADED"
    assert health["evaluated"] == 1
    assert health["positions_skipped"] == 0
