import fcntl
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import real_accounting_health
import real_wallet_reconciliation as reconciliation


WALLET = "0x9e3643f2ac15c91ee83aa2814015f15b18d573f2"
TOKEN = "0xe91cac00c1092611eb598b284a87a623a35af9b7"
TX = "0x" + "a" * 64


class FakeTrader:
    def __init__(self):
        self.state = {"positions": {}, "trades": [], "pending_buys": {}}
        self.saved = 0

    def wallet_address(self):
        return WALLET

    def chain_id(self):
        return 97453

    def load_state(self):
        return self.state

    def save_state(self, state):
        self.state = state
        self.saved += 1

    def token_decimals(self, token):
        assert token == TOKEN
        return 18

    def token_balance(self, token, owner):
        assert token == TOKEN and owner == WALLET
        return 1_250 * 10**18

    def rpc(self, method, params):
        assert params == [TX]
        if method == "eth_getTransactionReceipt":
            return {"status": "0x1", "gasUsed": "0x5208",
                    "effectiveGasPrice": "0x3b9aca00"}
        if method == "eth_getTransactionByHash":
            token_in = "0" * 24 + "e4095a910209d7be03b55d02f40d4554b1666182"
            token_out = "0" * 24 + TOKEN[2:]
            return {"from": WALLET,
                    "input": "0x414bf389" + token_in + token_out + f"{10000:064x}"}
        raise AssertionError(method)


def snapshot(at=None):
    at = at or datetime.now(timezone.utc)
    return {
        "schema_version": 1,
        "generated_at": at.isoformat(),
        "chain_id": 97453,
        "wallet": WALLET,
        "pagination_exhausted": True,
        "bot_reconciliation_status": "COMPLETE",
        "bot_unresolved_transactions": [],
        "bot_portfolio_value_complete": True,
        "bot_portfolio_value_lower_bound": True,
        "wallet_value_complete": True,
        "validation": {"all_pagination_exhausted": True, "detail_fetch_errors": {},
                       "router_evidence_verified": True, "log_fetch_errors": {},
                       "unmatched_sell_count": 0,
                       "cash_reconciliation_zero": True, "ledger_loaded": True,
                       "native_balance_verified": True,
                       "open_positions_valued": True,
                       "wallet_balances_verified": True,
                       "bot_wallet_balances_verified": True},
        "blockchain_range": {"latest_timestamp": at.isoformat(), "latest_block": 12345},
        "buy_transactions": [{
            "tx": TX, "contract": TOKEN, "symbol": "RIDE",
            "at": at.isoformat(), "invested_sda": "20",
            "quantity": "1000",
        }],
        "open_positions": [{
            "token": TOKEN, "symbol": "RIDE", "buy_tx": TX,
            "at": at.isoformat(), "quantity": "1000", "decimals": 18,
            "cost_basis_sda": "20.00087134388836",
            "value_sda": "19.0",
        }],
    }


def matching_health(source):
    return {"schema_version": 1, "status": "COMPLETE", "bot_reconciliation_status": "COMPLETE",
            "full_wallet_reconciliation_status": "INCOMPLETE",
            "latest_rebuild_unresolved_transactions": [],
            "latest_rebuild_status": "COMPLETE",
            "last_verified_block": source["blockchain_range"]["latest_block"],
            "last_verified_generated_at": source["generated_at"],
            "updated_at": source["generated_at"],
            "snapshot_generated_at": source["generated_at"],
            "snapshot_sha256": real_accounting_health.snapshot_digest(source)}


@pytest.fixture(autouse=True)
def local_sync_health(monkeypatch, tmp_path):
    load = reconciliation._load_sync_health
    monkeypatch.setattr(reconciliation, "LOCK_FILE", tmp_path / "reconciliation.lock")

    def health_for_path(path):
        if path is None:
            return load(path)
        return matching_health(json.loads(Path(path).read_text(encoding="utf-8")))

    monkeypatch.setattr(reconciliation, "_load_sync_health", health_for_path)


def test_manual_buy_discovery_and_cost_basis(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = snapshot()
    (tmp_path / "real_accounting_state.json").write_text(json.dumps(source))
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=tmp_path / "real_accounting_state.json")
    assert result["ok"] is True
    assert len(result["imported"]) == 1
    position = trader.state["positions"][TOKEN]
    assert position["source"] == "MANUAL"
    assert position["sellManagementEnabled"] is True
    assert position["swap_fee_tier"] == 10000
    assert position["swap_fee_rate_pct"] == "1"
    assert position["buy_tx"] == TX
    assert position["remaining_quantity"] == 1000 * 10**18
    assert Decimal(position["remaining_cost_basis"]) == Decimal("20.00087134388836")
    assert trader.state["trades"][0]["action"] == "MANUAL_BUY"
    assert trader.state["trades"][0]["network_fee_sda"] == "0.000021"
    assert trader.state["trades"][0]["swap_fee_tier"] == 10000
    assert trader.saved == 1


def test_repeated_reconciliation_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "real_accounting_state.json").write_text(json.dumps(snapshot()))
    trader = FakeTrader()
    first = reconciliation.reconcile_manual_buys(trader, snapshot_path=tmp_path / "real_accounting_state.json")
    second = reconciliation.reconcile_manual_buys(trader, snapshot_path=tmp_path / "real_accounting_state.json")
    assert len(first["imported"]) == 1
    assert second["imported"] == []
    assert len(trader.state["positions"]) == 1
    assert len([x for x in trader.state["trades"] if x["action"] == "MANUAL_BUY"]) == 1


def test_stale_snapshot_blocks_import_and_reports_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    old = datetime.now(timezone.utc) - timedelta(minutes=30)
    (tmp_path / "real_accounting_state.json").write_text(json.dumps(snapshot(old)))
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=tmp_path / "real_accounting_state.json")
    assert result["ok"] is False
    assert result["syncStatus"] == "STALE"
    assert "stale blockchain snapshot" in result["syncError"]
    assert trader.state["positions"] == {}


def test_incomplete_pagination_fails_closed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = snapshot()
    data["pagination_exhausted"] = False
    (tmp_path / "real_accounting_state.json").write_text(json.dumps(data))
    result = reconciliation.reconcile_manual_buys(FakeTrader(), snapshot_path=tmp_path / "real_accounting_state.json")
    assert result["ok"] is False
    assert "pagination incomplete" in result["syncError"]


def test_wallet_balance_must_cover_snapshot_open_lot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "real_accounting_state.json").write_text(json.dumps(snapshot()))
    trader = FakeTrader()
    trader.token_balance = lambda *_: 1
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=tmp_path / "real_accounting_state.json")
    assert result["ok"] is False
    assert "wallet balance below" in result["syncError"]
    assert trader.state["positions"] == {}


def test_stale_snapshot_recovers_without_restart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "real_accounting_state.json"
    old = datetime.now(timezone.utc) - timedelta(minutes=30)
    path.write_text(json.dumps(snapshot(old)))
    trader = FakeTrader()
    stale = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert stale["ok"] is False
    path.write_text(json.dumps(snapshot()))
    fresh = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert fresh["ok"] is True
    assert len(trader.state["positions"]) == 1


def test_parallel_wallet_sync_is_rejected_by_lock(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(reconciliation, "LOCK_FILE", tmp_path / ".real_wallet_reconciliation.lock")
    (tmp_path / "real_accounting_state.json").write_text(json.dumps(snapshot()))
    with (tmp_path / ".real_wallet_reconciliation.lock").open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = reconciliation.reconcile_manual_buys(FakeTrader(), snapshot_path=tmp_path / "real_accounting_state.json")
        assert result["ok"] is False
        assert result["syncStatus"] == "IN_PROGRESS"
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)



def test_missing_runtime_position_for_known_auto_buy_stays_bot_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "real_accounting_state.json").write_text(json.dumps(snapshot()))
    trader = FakeTrader()
    trader.state["trades"] = [{
        "action": "BUY", "source": "BOT", "token": TOKEN, "tx": TX,
        "amount_sda": 20,
    }]
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=tmp_path / "real_accounting_state.json")
    assert result["ok"] is True
    assert trader.state["positions"][TOKEN]["source"] == "BOT"
    assert trader.state["positions"][TOKEN]["sellManagementEnabled"] is True
    assert len(trader.state["trades"]) == 1
    assert trader.state["manual_imports"] == []


def test_confirmed_pending_auto_buy_is_recovered_and_pending_intent_cleared(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "real_accounting_state.json").write_text(json.dumps(snapshot()))
    trader = FakeTrader()
    trader.state["pending_buys"][TOKEN] = {"tx_hash": TX, "stage": "broadcasting"}
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=tmp_path / "real_accounting_state.json")
    assert result["ok"] is True
    assert trader.state["positions"][TOKEN]["source"] == "BOT"
    assert TOKEN not in trader.state["pending_buys"]
    assert trader.state["trades"][0]["action"] == "BUY_RECONCILED"



def test_default_snapshot_fetch_reads_latest_github_state(monkeypatch, tmp_path):
    source = snapshot()
    seen = {}
    class Response:
        def raise_for_status(self):
            return None
        def json(self):
            return source
    def get(url, **kwargs):
        seen.setdefault("urls", []).append(url)
        seen["kwargs"] = kwargs
        response = Response()
        response.json = lambda: matching_health(source) if url == real_accounting_health.HEALTH_URL else source
        return response
    monkeypatch.setenv("GH_TOKEN", "test-github-token")
    monkeypatch.setattr(real_accounting_health.requests, "get", get)
    monkeypatch.setattr(reconciliation, "LOCK_FILE", tmp_path / "remote.lock")
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader)
    assert result["ok"] is True
    assert seen["urls"] == [reconciliation.ACCOUNTING_URL, real_accounting_health.HEALTH_URL]
    assert seen["kwargs"]["params"]["ref"] == "main"
    assert seen["kwargs"]["headers"]["Accept"] == "application/vnd.github.raw"
    assert seen["kwargs"]["headers"]["Authorization"] == "Bearer test-github-token"
    assert seen["kwargs"]["headers"]["Cache-Control"] == "no-cache"
    assert len(trader.state["positions"]) == 1


def test_github_contents_envelope_is_decoded(monkeypatch, tmp_path):
    import base64

    source = snapshot()
    class Response:
        def __init__(self, value):
            self.value = value
        def raise_for_status(self):
            return None
        def json(self):
            payload = base64.b64encode(json.dumps(self.value).encode("utf-8")).decode("ascii")
            return {"encoding": "base64", "content": payload}
    monkeypatch.setattr(real_accounting_health.requests, "get",
                        lambda url, **_kwargs: Response(matching_health(source) if url == real_accounting_health.HEALTH_URL else source))
    monkeypatch.setattr(reconciliation, "LOCK_FILE", tmp_path / "base64.lock")
    result = reconciliation.reconcile_manual_buys(FakeTrader())
    assert result["ok"] is True


def test_degraded_health_with_verified_bot_reconciliation_allows_sync(tmp_path, monkeypatch):
    source = snapshot()
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    monkeypatch.setattr(reconciliation, "_load_sync_health", lambda _: {
        **matching_health(source), "status": "DEGRADED",
        "latest_rebuild_status": "IN_PROGRESS",
        "wallet_value_complete": False,
    })
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is True
    assert result["syncStatus"] == "FRESH"
    assert result["valuationStatus"] == "COMPLETE"
    assert trader.state["syncStatus"] == "FRESH"


def test_degraded_health_with_incomplete_bot_reconciliation_fails_closed(tmp_path, monkeypatch):
    source = snapshot()
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    monkeypatch.setattr(reconciliation, "_load_sync_health", lambda _: {
        **matching_health(source), "status": "DEGRADED",
        "latest_rebuild_status": "IN_PROGRESS",
        "bot_reconciliation_status": "INCOMPLETE",
    })
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert not result["ok"]
    assert "BOT blockchain reconciliation incomplete" in result["syncError"]
    assert trader.saved == 0


def test_verified_block_mismatch_fails_closed(tmp_path, monkeypatch):
    source = snapshot()
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    health = matching_health(source)
    health["last_verified_block"] += 1
    monkeypatch.setattr(reconciliation, "_load_sync_health", lambda _: health)
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is False
    assert "verified block does not match" in result["syncError"]
    assert trader.saved == 0


def test_unverified_bot_token_balances_fail_closed(tmp_path, monkeypatch):
    source = snapshot()
    source["validation"]["wallet_balances_verified"] = False
    source["validation"]["bot_wallet_balances_verified"] = False
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is False
    assert "BOT wallet token balances are not verified" in result["syncError"]
    assert trader.saved == 0


def test_legacy_snapshot_without_bot_scope_keeps_strict_all_wallet_check(tmp_path, monkeypatch):
    source = snapshot()
    source["validation"].pop("bot_wallet_balances_verified")
    source["validation"]["wallet_balances_verified"] = False
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is False
    assert "BOT wallet token balances are not verified" in result["syncError"]
    assert trader.saved == 0


def test_external_wallet_balance_mismatch_does_not_degrade_verified_bot_sync(tmp_path, monkeypatch):
    source = snapshot()
    source["validation"]["wallet_balances_verified"] = False
    source["validation"]["bot_wallet_balances_verified"] = True
    source["wallet_value_complete"] = False
    source["bot_portfolio_value_complete"] = False
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is True
    assert result["syncStatus"] == "DEGRADED"
    assert result["syncError"] == "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE"
    assert result["botWalletSyncStatus"] == "FRESH"
    assert result["botWalletSyncError"] is None
    assert result["fullWalletSyncStatus"] == "DEGRADED"
    assert result["fullWalletSyncError"] == "FULL_WALLET_BALANCE_VERIFICATION_INCOMPLETE"
    assert result["valuationStatus"] == "PARTIAL"
    assert result["lastSuccessfulWalletSync"] is None
    assert result["lastSuccessfulBotWalletSync"] is not None
    assert trader.state["botWalletSyncStatus"] == "FRESH"
    assert trader.state["fullWalletSyncStatus"] == "DEGRADED"
    assert len(result["imported"]) == 1
    assert trader.saved == 1


def test_price_only_partial_valuation_does_not_degrade_verified_wallet_sync(tmp_path, monkeypatch):
    source = snapshot()
    source["validation"]["wallet_balances_verified"] = True
    source["validation"]["bot_wallet_balances_verified"] = True
    source["wallet_value_complete"] = False
    source["bot_portfolio_value_complete"] = False
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is True
    assert result["syncStatus"] == "FRESH"
    assert result["valuationStatus"] == "PARTIAL"
    assert result["lastSuccessfulWalletSync"] is not None
    assert result["lastSuccessfulBotWalletSync"] is not None
    assert trader.saved == 1


@pytest.mark.parametrize("failure", ["missing", "mismatch", "stale"])
def test_invalid_sync_health_fails_closed(tmp_path, monkeypatch, failure):
    source = snapshot()
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    health = matching_health(source)
    if failure == "mismatch":
        health["snapshot_sha256"] = "incorrect"
    elif failure == "stale":
        health["updated_at"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    else:
        health = None
    monkeypatch.setattr(reconciliation, "_load_sync_health", lambda _: health)
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert not result["ok"]
    assert trader.saved == 0



def test_rpc_read_failures_never_import_from_snapshot_without_live_balance_proof(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = snapshot()
    source["wallet_valuation"] = {"wallet_assets": [{
        "contract": TOKEN, "category": "BOT", "quantity": "1250",
        "bot_owned_quantity": "1000", "decimals": 18,
        "balance_verified": True, "decimals_verified": True,
        "onchain_balance_raw": str(1250 * 10**18),
    }]}
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source))
    trader = FakeTrader()
    trader.token_balance = lambda *_: (_ for _ in ()).throw(TimeoutError("balance RPC timeout"))
    trader.rpc = lambda *_: (_ for _ in ()).throw(TimeoutError("receipt RPC timeout"))

    failed = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)

    assert failed["ok"] is False
    assert failed["skipped"]
    assert trader.state["positions"] == {}
    assert trader.saved == 1


def test_rpc_timeout_fails_closed_and_retries_on_next_worker_cycle(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(snapshot()))
    trader = FakeTrader()
    trader.rpc = lambda *_: (_ for _ in ()).throw(TimeoutError("RPC timeout"))
    failed = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert failed["ok"] is False
    assert "RPC timeout" in failed["syncError"]
    assert trader.state["positions"] == {}
    trader.rpc = lambda method, *_: (
        {"status": "0x1", "gasUsed": "0x5208", "effectiveGasPrice": "0x3b9aca00"}
        if method == "eth_getTransactionReceipt" else
        {"from": WALLET, "input": "0x414bf389" + ("0" * 24 + "e4095a910209d7be03b55d02f40d4554b1666182")
         + ("0" * 24 + TOKEN[2:]) + f"{10000:064x}"})
    recovered = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert recovered["ok"] is True
    assert len(trader.state["positions"]) == 1


def test_restart_reloads_manual_buy_without_duplicate(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "real_accounting_state.json"
    state_path = tmp_path / "real_trade_state.json"
    path.write_text(json.dumps(snapshot()))

    class FileBackedTrader(FakeTrader):
        def __init__(self):
            super().__init__()
            if state_path.exists():
                self.state = json.loads(state_path.read_text())
        def save_state(self, state):
            self.state = state
            state_path.write_text(json.dumps(state))
            self.saved += 1

    first_worker = FileBackedTrader()
    first = reconciliation.reconcile_manual_buys(first_worker, snapshot_path=path)
    restarted_worker = FileBackedTrader()
    second = reconciliation.reconcile_manual_buys(restarted_worker, snapshot_path=path)
    assert len(first["imported"]) == 1
    assert second["imported"] == []
    assert len(restarted_worker.state["positions"]) == 1
    assert len(restarted_worker.state["trades"]) == 1



def test_missing_open_position_price_keeps_accounting_fresh_and_valuation_partial(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = snapshot()
    data["validation"]["open_positions_valued"] = False
    data["bot_portfolio_value_complete"] = False
    data["bot_portfolio_value_lower_bound"] = True
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(data))
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is True
    assert result["syncStatus"] == "FRESH"
    assert result["valuationStatus"] == "PARTIAL"
    assert result["syncError"] is None
    assert result["lastSuccessfulWalletSync"] == result["lastSyncAttemptAt"]
    assert trader.state["lastBlockchainSnapshotSha256"] == real_accounting_health.snapshot_digest(data)
    assert trader.state["lastSyncValuationStatus"] == "PARTIAL"
    assert trader.state["positions"][TOKEN]["source"] == "MANUAL"



def test_transaction_sender_must_match_real_wallet(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(snapshot()))
    trader = FakeTrader()
    original_rpc = trader.rpc
    def wrong_sender(method, params):
        result = original_rpc(method, params)
        if method == "eth_getTransactionByHash":
            result["from"] = "0x" + "f" * 40
        return result
    trader.rpc = wrong_sender
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is False
    assert "sender does not match" in result["syncError"]
    assert trader.state["positions"] == {}



def test_wallet_transfer_without_router_open_lot_is_not_imported_as_buy(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = snapshot()
    data["open_positions"] = []
    data["buy_transactions"] = []
    data["wallet_transfers"] = [{
        "token": TOKEN, "symbol": "RIDE", "quantity": "1000",
        "tx": TX, "direction": "IN",
    }]
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(data))
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is True
    assert result["imported"] == []
    assert trader.state["positions"] == {}
    assert trader.state["trades"] == []


def test_multiple_confirmed_open_lots_for_one_token_are_aggregated_idempotently(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "real_accounting_state.json"
    data = snapshot()
    path.write_text(json.dumps(data))
    trader = FakeTrader()
    first = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert first["ok"] is True

    tx2 = "0x" + "b" * 64
    data["buy_transactions"].append({
        "tx": tx2, "contract": TOKEN, "symbol": "RIDE",
        "at": datetime.now(timezone.utc).isoformat(),
        "invested_sda": "4", "quantity": "200",
    })
    data["open_positions"].append({
        "token": TOKEN, "symbol": "RIDE", "buy_tx": tx2,
        "at": datetime.now(timezone.utc).isoformat(), "quantity": "200",
        "decimals": 18, "cost_basis_sda": "4", "value_sda": "3.8",
    })
    path.write_text(json.dumps(data))

    original_rpc = trader.rpc
    def rpc(method, params):
        if params == [tx2]:
            return original_rpc(method, [TX])
        return original_rpc(method, params)
    trader.rpc = rpc

    merged = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    position = trader.state["positions"][TOKEN]
    assert merged["ok"] is True
    assert len(merged["imported"]) == 1
    assert position["position_id"] == TX
    assert position["buy_tx"] == TX
    assert set(position["buy_txs"]) == {TX, tx2}
    assert len(position["buy_lots"]) == 2
    assert position["initial_quantity"] == 1_200 * 10**18
    assert position["remaining_quantity"] == 1_200 * 10**18
    assert Decimal(position["initial_cost_basis"]) == Decimal("24.00087134388836")
    assert Decimal(position["remaining_cost_basis"]) == Decimal("24.00087134388836")
    assert len(trader.state["trades"]) == 2
    assert len(trader.state["manual_imports"]) == 2

    repeated = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert repeated["ok"] is True
    assert repeated["imported"] == []
    assert position["remaining_quantity"] == 1_200 * 10**18
    assert len(trader.state["trades"]) == 2


def test_additional_open_lot_cannot_overstate_wallet_balance(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "real_accounting_state.json"
    data = snapshot()
    path.write_text(json.dumps(data))
    trader = FakeTrader()
    first = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert first["ok"] is True

    tx2 = "0x" + "c" * 64
    data["buy_transactions"].append({
        "tx": tx2, "contract": TOKEN, "symbol": "RIDE",
        "at": datetime.now(timezone.utc).isoformat(),
        "invested_sda": "6", "quantity": "300",
    })
    data["open_positions"].append({
        "token": TOKEN, "symbol": "RIDE", "buy_tx": tx2,
        "at": datetime.now(timezone.utc).isoformat(), "quantity": "300",
        "decimals": 18, "cost_basis_sda": "6", "value_sda": "5.7",
    })
    path.write_text(json.dumps(data))
    original_rpc = trader.rpc
    trader.rpc = lambda method, params: original_rpc(method, [TX]) if params == [tx2] else original_rpc(method, params)

    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is False
    assert "wallet balance below aggregate REAL open-lot quantity" in result["syncError"]
    position = trader.state["positions"][TOKEN]
    assert position["remaining_quantity"] == 1_000 * 10**18
    assert Decimal(position["remaining_cost_basis"]) == Decimal("20.00087134388836")
    assert len(trader.state["trades"]) == 1


def test_worker_accepts_last_verified_snapshot_while_rebuild_is_in_progress(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = snapshot()
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    health = matching_health(source)
    health.update({
        "status": "DEGRADED",
        "latest_rebuild_status": "IN_PROGRESS",
        "last_verified_generated_at": source["generated_at"],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })
    monkeypatch.setattr(reconciliation, "_load_sync_health", lambda _path: health)

    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)

    assert result["ok"] is True
    assert result["syncStatus"] == "FRESH"
    assert len(result["imported"]) == 1
    assert trader.state["positions"][TOKEN]["sellManagementEnabled"] is True


def test_full_wallet_valuation_incomplete_does_not_block_complete_bot_sync(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = snapshot()
    source["wallet_value_complete"] = False
    source["full_wallet_reconciliation_status"] = "INCOMPLETE"
    source["validation"]["wallet_balances_verified"] = True
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is True
    assert result["syncStatus"] == "FRESH"
    assert len(result["imported"]) == 1
    assert trader.state["lastBlockchainSnapshotSha256"] == real_accounting_health.snapshot_digest(source)


def test_partial_bot_valuation_consumes_verified_snapshot_and_keeps_buy_gates_separate(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = snapshot()
    source["bot_portfolio_value_complete"] = False
    source["bot_portfolio_value_lower_bound"] = True
    source["wallet_value_complete"] = False
    source["full_wallet_reconciliation_status"] = "INCOMPLETE"
    source["validation"]["open_positions_valued"] = False
    source["validation"]["wallet_balances_verified"] = True
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is True
    assert result["syncStatus"] == "FRESH"
    assert result["valuationStatus"] == "PARTIAL"
    assert result["syncError"] is None
    assert result["lastSuccessfulWalletSync"] == result["lastSyncAttemptAt"]
    assert trader.state["lastBlockchainSnapshotGeneratedAt"] == source["generated_at"]
    assert trader.state["lastBlockchainSnapshotSha256"] == real_accounting_health.snapshot_digest(source)
    assert trader.state["lastSyncValuationStatus"] == "PARTIAL"
    assert trader.state["positions"][TOKEN]["source"] == "MANUAL"
    assert trader.saved == 1


def test_unverified_bot_balance_lower_bound_still_fails_closed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = snapshot()
    source["bot_portfolio_value_lower_bound"] = False
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is False
    assert result["syncStatus"] == "FAILED"
    assert "verified BOT wallet-balance lower bound missing" in result["syncError"]
    assert trader.state["positions"] == {}
    assert trader.saved == 0


def test_missing_router_logs_block_bot_snapshot_consumption(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = snapshot()
    source["validation"]["log_fetch_errors"] = {"0x" + "1" * 64: "HTTP 429"}
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is False
    assert result["syncStatus"] == "FAILED"
    assert "blockchain transaction log evidence incomplete" in result["syncError"]
    assert trader.state["positions"] == {}
    assert trader.saved == 0


def test_unmatched_bot_sell_blocks_bot_snapshot_consumption(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = snapshot()
    source["validation"]["unmatched_sell_count"] = 1
    path = tmp_path / "real_accounting_state.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    trader = FakeTrader()
    result = reconciliation.reconcile_manual_buys(trader, snapshot_path=path)
    assert result["ok"] is False
    assert result["syncStatus"] == "FAILED"
    assert "unmatched SELL transactions" in result["syncError"]
    assert trader.state["positions"] == {}
    assert trader.saved == 0


