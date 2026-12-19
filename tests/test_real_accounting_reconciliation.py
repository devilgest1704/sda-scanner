from collections import deque
import inspect
from decimal import Decimal
from pathlib import Path
import json

import pytest
import requests

from scripts import rebuild_real_accounting as accounting
from scripts.rebuild_real_accounting import (
    allocate_open_lot_value,
    active_open_contracts_from_lots,
    bot_open_contracts_from_lots,
    bot_owned_quantities_from_open_lots,
    verify_bot_wallet_balances,
    open_lot_ledger_diagnostics,
    consume_fifo_lots,
    router_buy_calldata_matches,
    native_cash_expected,
    native_cash_reconciliation_delta,
    native_cash_reconciliation_verified,
    native_balance_index_state,
    wsda_sell_proceeds,
    wsda_external_in_for_transaction,
    wallet_asset_valuations,
    is_user_confirmed_zero_value,
)



def test_native_cash_uses_latest_rpc_balance_while_index_lag_remains_separate():
    indexed = Decimal("276.560826090054999081")
    latest = Decimal("276.452531573728801913")
    expected = latest
    index_state = native_balance_index_state(
        int(indexed * Decimal(10**18)),
        int(latest * Decimal(10**18)),
        int(indexed * Decimal(10**18)),
    )
    assert index_state["index_lag_detected"] is True
    assert index_state["explorer_balance_matches"] is True
    assert native_cash_reconciliation_delta(latest, expected) == Decimal("0")
    assert native_cash_reconciliation_verified(latest, expected, True) is True
    assert native_cash_reconciliation_verified(latest, expected + Decimal("0.01"), True) is False
    assert native_cash_reconciliation_verified(latest, expected, False) is False


def test_native_cash_reconciliation_does_not_use_lagging_index_balance():
    indexed = Decimal("276.560826090054999081")
    latest = Decimal("276.452531573728801913")
    expected = latest
    delta = native_cash_reconciliation_delta(latest, expected)
    assert delta == Decimal("0")
    assert abs(indexed - expected) > Decimal("0.00000001")


def test_user_confirmed_external_assets_are_zero_value_without_masking_integrity_failures():
    zero_contract="0x67618a56c3f2be4dcc0965c9fb76ee586892b7c1"
    verified= {
        "contract":zero_contract,"symbol":"zilostart.com","quantity":"1000","decimals":18,
        "balance_verified":True,"decimals_verified":True,"exit_quote_sda":None,
        "exit_quote_error":"no executable sell quote","spot_value_sda":"0.0001",
    }
    assets=wallet_asset_valuations([verified],set(),set(),accounting.WSDA,
        "2026-12-17T18:00:00+00:00")
    assert assets[0]["valuation_status"]=="ZERO_VALUE_USER_CLASSIFIED"
    assert assets[0]["value_sda"]=="0"
    assert assets[0]["price_sda"] is None
    assert assets[0]["value_method"]=="USER_CONFIRMED_ZERO_VALUE"
    assert assets[0]["user_zero_value_classified"] is True
    assert is_user_confirmed_zero_value(verified) is True

    mismatch=dict(verified,contract="0xb961b0cbcf0301968f147af77f9ae013ff1c8b11",
        symbol="https://t.me/zilostart0",balance_verified=False,
        integrity_error="TOKEN_BALANCE_MISMATCH")
    mismatch_asset=wallet_asset_valuations([mismatch],set(),set(),accounting.WSDA,
        "2026-12-17T18:00:00+00:00")[0]
    assert mismatch_asset["valuation_status"]=="UNVERIFIED"
    assert mismatch_asset["value_sda"] is None
    assert is_user_confirmed_zero_value(mismatch) is False


def test_zero_value_override_is_scoped_to_the_confirmed_wallet_and_chain(monkeypatch):
    holding={"contract":"0x67618a56c3f2be4dcc0965c9fb76ee586892b7c1",
        "balance_verified":True,"decimals_verified":True}
    assert is_user_confirmed_zero_value(holding) is True
    monkeypatch.setattr(accounting,"WALLET","0x"+"1"*40)
    assert is_user_confirmed_zero_value(holding) is False


def test_active_open_contracts_are_defined_for_ledger_reconciliation():
    meaningful="0x"+"A"*40
    dust="0x"+"B"*40
    lots=[
        {"contract":meaningful,"quantity":"1"},
        {"contract":dust,"quantity":str(accounting.DUST_TOKEN_QUANTITY/Decimal("2"))},
    ]
    assert active_open_contracts_from_lots(lots)=={meaningful.lower()}


def test_bot_open_contracts_require_confirmed_bot_buy_evidence():
    bot="0x"+"A"*40
    manual="0x"+"B"*40
    dust="0x"+"C"*40
    lots=[
        {"contract":bot,"quantity":"2"},
        {"contract":manual,"quantity":"3"},
        {"contract":dust,"quantity":str(accounting.DUST_TOKEN_QUANTITY/Decimal("2"))},
    ]
    assert bot_open_contracts_from_lots(lots,{bot})=={bot.lower()}


def test_bot_balance_verification_ignores_external_mismatch_but_not_bot_mismatch():
    bot = "0x" + "a" * 40
    external = "0x" + "b" * 40
    bot_position = [{"token": bot, "quantity": "2"}]
    holdmap = {
        bot: {"balance_verified": True, "decimals_verified": True, "quantity": "2.5"},
        external: {"balance_verified": False, "decimals_verified": True, "quantity": "1000000"},
    }
    assert verify_bot_wallet_balances(holdmap, bot_position, {bot}) is True
    holdmap[bot]["balance_verified"] = False
    assert verify_bot_wallet_balances(holdmap, bot_position, {bot}) is False


def test_wallet_assets_are_initialized_before_full_report_serialization():
    source=inspect.getsource(accounting.main)
    assert source.index("wallet_assets=wallet_asset_valuations(") < source.index(
        '"wallet_asset_valuations":wallet_assets'
    )


def test_explorer_reads_are_serialized_to_avoid_concurrent_429_bursts():
    assert accounting.EXPLORER_HTTP_WORKERS == 1
    source = inspect.getsource(accounting.main)
    assert source.count("ThreadPoolExecutor(max_workers=EXPLORER_HTTP_WORKERS)") == 2


def test_missing_wsda_balance_is_reported_once_not_duplicated():
    source = inspect.getsource(accounting.main)
    assert source.count("if wsda_asset_for_value is None:") == 1


def test_accounting_watchdog_treats_cancellation_state_races_as_safe():
    workflow = Path(".github/workflows/real-accounting-publisher-watchdog.yml").read_text(
        encoding="utf-8"
    )
    assert "async function readRunSafely(runId)" in workflow
    assert '["queued", "in_progress"].includes(expectedStatus)' in workflow
    assert 'before.status !== expectedStatus' in workflow
    assert 'before.path !== ".github/workflows/real-accounting-readonly.yml"' in workflow
    assert "[404, 409, 422].includes(error.status)" in workflow
    assert 'final.status === "completed" && final.conclusion === "cancelled"' in workflow
    assert "latest.status" in workflow
    assert "core.info(" in workflow
    assert "cancel-in-progress: false" in workflow
    assert 'expectedStatus === "queued"' in workflow


def test_open_lot_ledger_diagnostics_preserve_both_sides_of_reconciliation():
    ledger={"0x"+"A"*40,"0x"+"B"*40}
    lots=[
        {"contract":"0x"+"A"*40,"quantity":"1"},
        {"contract":"0x"+"C"*40,"quantity":"2"},
    ]
    assert open_lot_ledger_diagnostics(ledger,lots)=={
        "ledger_positions_without_meaningful_open_lot":["0x"+"b"*40],
        "blockchain_open_lots_missing_from_ledger":["0x"+"c"*40],
    }

def test_router_log_null_is_unresolved_after_bounded_retries(monkeypatch):
    calls = []

    def null_response(*args, **kwargs):
        calls.append(args)
        return None

    monkeypatch.setattr(accounting, "get", null_response)
    monkeypatch.setattr(accounting.time, "sleep", lambda _: None)
    with pytest.raises(accounting.LogEvidenceError, match="LOG_FETCH_NULL"):
        accounting.fetch_router_logs("0xtransaction")
    assert len(calls) == accounting.LOG_FETCH_ATTEMPTS


def test_router_log_pagination_does_not_accept_a_null_second_page(monkeypatch):
    responses = iter([{"items": [{"index": 1}], "next_page_params": {"index": 2}}, None])
    monkeypatch.setattr(accounting, "get", lambda *args, **kwargs: next(responses, None))
    monkeypatch.setattr(accounting.time, "sleep", lambda _: None)
    with pytest.raises(accounting.LogEvidenceError, match="LOG_FETCH_INCOMPLETE"):
        accounting.fetch_router_logs("0xtransaction")


def test_router_log_retry_preserves_verified_entries(monkeypatch):
    responses = iter([None, {"items": [{"index": 1}], "next_page_params": None}])
    monkeypatch.setattr(accounting, "get", lambda *args, **kwargs: next(responses))
    monkeypatch.setattr(accounting.time, "sleep", lambda _: None)
    result = accounting.fetch_router_logs("0xtransaction")
    assert result == {"items": [{"index": 1}], "next_page_params": None}


def test_router_log_missing_cursor_is_incomplete(monkeypatch):
    monkeypatch.setattr(accounting, "get", lambda *args, **kwargs: {"items": []})
    monkeypatch.setattr(accounting.time, "sleep", lambda _: None)
    with pytest.raises(accounting.LogEvidenceError, match="LOG_FETCH_INCOMPLETE"):
        accounting.fetch_router_logs("0xtransaction")


def test_wallet_history_missing_pagination_marker_fails(monkeypatch):
    monkeypatch.setattr(accounting, "get", lambda *args, **kwargs: {"items": []})
    monkeypatch.setattr(accounting.time, "sleep", lambda _: None)
    with pytest.raises(RuntimeError, match="Unexpected paginated response"):
        accounting.paged("/addresses/example/transactions")


def test_wallet_asset_valuations_distinguish_verified_external_and_unpriced():
    wsda = "0x" + "1" * 40
    bot = "0x" + "2" * 40
    manual = "0x" + "3" * 40
    external = "0x" + "4" * 40
    dust = "0x" + "5" * 40
    priced = [
        {"contract": wsda, "symbol": "WSDA", "quantity": "12", "decimals": 18,
         "balance_verified": True, "decimals_verified": True,
         "spot_price_sda": 1, "spot_value_sda": 12},
        {"contract": bot, "symbol": "BOT", "quantity": "2", "decimals": 18,
         "balance_verified": True, "decimals_verified": True,
         "spot_price_sda": 3, "spot_value_sda": 6, "exit_quote_sda": "5.5"},
        {"contract": manual, "symbol": "MANUAL", "quantity": "1", "decimals": 18,
         "balance_verified": True, "decimals_verified": True,
         "spot_price_sda": 4, "spot_value_sda": 4, "exit_quote_sda": "3.5"},
        {"contract": external, "symbol": "EXT", "quantity": "1", "decimals": 18,
         "balance_verified": True, "decimals_verified": True,
         "spot_price_sda": 2, "spot_value_sda": 2,
         "exit_quote_sda": None, "exit_quote_error": "execution reverted"},
        {"contract": dust, "symbol": "DUST", "quantity": "0.0001", "decimals": 18,
         "balance_verified": True, "decimals_verified": True,
         "spot_price_sda": 1, "spot_value_sda": 0.0001, "exit_quote_sda": "0.00008"},
    ]
    result = accounting.wallet_asset_valuations(
        priced, {bot}, {manual}, wsda, "2026-12-16T09:00:00+00:00")
    by_contract = {item["contract"]: item for item in result}
    assert by_contract[wsda]["category"] == "WSDA"
    assert by_contract[wsda]["valuation_status"] == "VERIFIED"
    assert by_contract[bot]["category"] == "BOT"
    assert by_contract[bot]["value_sda"] == "5.5"
    assert by_contract[bot]["price_sda"] == "2.75"
    assert by_contract[bot]["spot_mark_value_sda"] == "6"
    assert by_contract[bot]["price_timestamp"] == "2026-12-16T09:00:00+00:00"
    assert by_contract[manual]["category"] == "MANUAL"
    assert by_contract[manual]["value_sda"] == "3.5"
    assert by_contract[external]["category"] == "EXTERNAL"
    assert by_contract[external]["valuation_status"] == "UNAVAILABLE"
    assert by_contract[external]["price_sda"] is None
    assert by_contract[external]["failure_reason"] == "execution reverted"
    assert by_contract[dust]["category"] == "DUST"
    assert by_contract[dust]["value_sda"] == "0.00008"


def test_transaction_detail_fetch_skips_complete_address_index_rows():
    complete = {
        "from": "0x" + "1" * 40,
        "to": "0x" + "2" * 40,
        "value": "0",
        "status": "ok",
        "result": "success",
        "fee": {"value": "123"},
        "method": "transfer",
    }
    incomplete = {**complete, "fee": None}
    txmap = {"complete": complete, "incomplete": incomplete}
    assert accounting.transaction_hashes_requiring_detail(
        ["complete", "missing", "incomplete"], txmap
    ) == ["missing", "incomplete"]


@pytest.mark.parametrize("onchain_decimals,onchain_balance,expected", [
    (18, 123456, (True, True, True)),
    (6, 123456, (False, True, True)),
    (18, 123455, (True, True, False)),
])
def test_token_balance_and_decimals_are_verified_against_rpc(monkeypatch, onchain_decimals, onchain_balance, expected):
    calls=[]
    def fake_rpc(method, params):
        calls.append((method,params))
        if params[0]["data"]=="0x313ce567":
            return hex(onchain_decimals)
        return hex(onchain_balance)
    monkeypatch.setattr(accounting,"rpc",fake_rpc)
    result=accounting.verify_token_balance(
        "0x"+"1"*40,"0x"+"2"*40,"123456",18)
    assert (result["decimals_verified"],result["balance_verified"],
            result["explorer_balance_matches"])==expected
    if not expected[2]:
        assert result["integrity_error"]=="EXPLORER_BALANCE_INDEX_MISMATCH"
    assert len(calls)==2
    assert calls[0][1][0]["data"]=="0x313ce567"
    assert calls[1][1][0]["data"]=="0x70a08231"+"0"*24+"2"*40


def test_explorer_balance_mismatch_uses_canonical_rpc_quantity(monkeypatch):
    monkeypatch.setattr(accounting, "rpc", lambda method, params:
        hex(18) if params[0]["data"] == "0x313ce567" else hex(10**18))
    holding = {"contract": "0x" + "1" * 40, "symbol": "SPAM",
               "quantity": "1000000", "amount_raw": str(10**24), "decimals": 18}
    proof = accounting.verify_token_balance(
        holding["contract"], "0x" + "2" * 40, holding["amount_raw"], holding["decimals"])
    result = accounting.apply_onchain_balance_proof(holding, proof)
    assert result["balance_verified"] is True
    assert result["explorer_balance_matches"] is False
    assert result["explorer_quantity"] == "1000000"
    assert result["quantity"] == "1"
    assert result["amount_raw"] == str(10**18)
    assert result["decimals"] == 18


def test_wallet_asset_valuation_splits_bot_lots_from_external_surplus_quantity():
    token="0x"+"a"*40
    lots=[
        {"contract":token,"quantity":"1.0"},
        {"contract":token,"quantity":"0.5"},
    ]
    bot_quantities=bot_owned_quantities_from_open_lots(lots,{token})
    assert bot_quantities=={token:Decimal("1.5")}
    asset=accounting.wallet_asset_valuations([{
        "contract":token,"symbol":"MIXED","quantity":"2","decimals":18,
        "balance_verified":True,"decimals_verified":True,"exit_quote_sda":"5.5",
    }],{token},set(),"0x"+"9"*40,"2026-12-17T08:00:00+00:00",
        bot_quantities,{token:Decimal("4.0")})[0]
    assert asset["category"]=="MIXED"
    assert asset["bot_owned_quantity"]=="1.5"
    assert asset["non_bot_quantity"]=="0.5"
    assert asset["non_bot_category"]=="EXTERNAL"
    assert Decimal(asset["bot_owned_value_sda"])==Decimal("4.125")
    assert Decimal(asset["non_bot_value_sda"])==Decimal("1.375")
    assert asset["bot_cost_basis_sda"]=="4.0"
    assert asset["non_bot_cost_basis_sda"] is None
    assert asset["value_sda"]=="5.5"


def test_wallet_value_does_not_fall_back_to_buy_mark_when_sell_quote_is_missing():
    token="0x"+"6"*40
    result=accounting.wallet_asset_valuations([{
        "contract":token,"symbol":"ILLIQUID","quantity":"10","decimals":18,
        "balance_verified":True,"decimals_verified":True,
        "spot_price_sda":"2","spot_value_sda":"20",
        "exit_quote_sda":None,"exit_quote_error":"no route",
    }],set(),set(),"0x"+"9"*40,"2026-12-17T08:00:00+00:00")[0]
    assert result["valuation_status"]=="UNAVAILABLE"
    assert result["value_sda"] is None
    assert result["spot_mark_value_sda"]=="20"
    assert result["failure_reason"]=="no route"


def test_wallet_asset_with_unverified_onchain_balance_is_never_valued():
    token="0x"+"7"*40
    result=accounting.wallet_asset_valuations([{
        "contract":token,"symbol":"MISMATCH","quantity":"10","decimals":18,
        "balance_verified":False,"decimals_verified":True,
        "integrity_error":"TOKEN_BALANCE_MISMATCH","exit_quote_sda":"25",
    }],set(),set(),"0x"+"9"*40,"2026-12-17T08:00:00+00:00")[0]
    assert result["valuation_status"]=="UNVERIFIED"
    assert result["value_sda"] is None
    assert result["failure_reason"]=="TOKEN_BALANCE_MISMATCH"


def test_duplicate_wallet_token_holdings_fail_closed():
    duplicate={"token":{"address_hash":"0x"+"1"*40}}
    with pytest.raises(RuntimeError,match="DUPLICATE_WALLET_TOKEN_HOLDING"):
        accounting.reject_duplicate_wallet_holdings([duplicate,duplicate])


@pytest.mark.parametrize("payload", [None, {"message": "temporary error"}, {"hash": "0xother"}])
def test_invalid_transaction_detail_is_not_silently_accepted(monkeypatch, payload):
    monkeypatch.setattr(accounting, "get", lambda *args, **kwargs: payload)
    monkeypatch.setattr(accounting.time, "sleep", lambda _: None)
    _, detail, error = accounting.fetch_transaction_detail("0xtransaction")
    assert detail == {}
    assert error


def test_router_log_empty_page_is_accepted_by_shape(monkeypatch):
    page = {"items": [], "next_page_params": None}
    monkeypatch.setattr(accounting, "get", lambda *args, **kwargs: page)
    assert accounting.fetch_router_logs("0xtransaction") == page


def test_router_log_http_error_is_explicit(monkeypatch):
    def fail(*args, **kwargs):
        raise requests.HTTPError("bad request")

    monkeypatch.setattr(accounting, "get", fail)
    with pytest.raises(accounting.LogEvidenceError, match="LOG_FETCH_FAILED"):
        accounting.fetch_router_logs("0xtransaction")


@pytest.mark.parametrize("failure", [429, 521, requests.Timeout()])
def test_explorer_transient_failures_retry_and_recover(monkeypatch, failure):
    calls = []

    def fake_get(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            if isinstance(failure, Exception):
                raise failure
            response = requests.Response()
            response.status_code = failure
            return response
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"items": [], "next_page_params": null}'
        return response

    monkeypatch.setattr(accounting.THREAD_STATE, "session", type("Session", (), {"get": staticmethod(fake_get)})(), raising=False)
    monkeypatch.setattr(accounting.time, "sleep", lambda _: None)
    assert accounting.get("/test") == {"items": [], "next_page_params": None}
    assert len(calls) == 2


def test_explorer_deterministic_http_error_is_not_retried(monkeypatch):
    calls = []

    def fake_get(*args, **kwargs):
        calls.append(args)
        response = requests.Response()
        response.status_code = 400
        return response

    monkeypatch.setattr(accounting.THREAD_STATE, "session", type("Session", (), {"get": staticmethod(fake_get)})(), raising=False)
    monkeypatch.setattr(accounting.time, "sleep", lambda _: None)
    with pytest.raises(requests.HTTPError):
        accounting.get("/test")
    assert len(calls) == 1


def test_explorer_rate_limit_retry_is_bounded(monkeypatch):
    calls = []

    def fake_get(*args, **kwargs):
        calls.append(args)
        response = requests.Response()
        response.status_code = 429
        return response

    monkeypatch.setattr(accounting.THREAD_STATE, "session", type("Session", (), {"get": staticmethod(fake_get)})(), raising=False)
    monkeypatch.setattr(accounting.time, "sleep", lambda _: None)
    with pytest.raises(requests.HTTPError):
        accounting.get("/test")
    assert len(calls) == accounting.EXPLORER_HTTP_MAX_ATTEMPTS


@pytest.mark.parametrize("eventually_succeeds", [True, False])
def test_rpc_null_response_is_retried_and_never_accepted(monkeypatch, eventually_succeeds):
    calls = []

    def fake_post(*args, **kwargs):
        calls.append(args)
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"result": {"status": "0x1"}}' if eventually_succeeds and len(calls) == 2 else b"null"
        return response

    monkeypatch.setattr(accounting.requests, "post", fake_post)
    monkeypatch.setattr(accounting.time, "sleep", lambda _: None)
    if eventually_succeeds:
        assert accounting.rpc("eth_getTransactionReceipt", ["0xtransaction"]) == {"status": "0x1"}
        assert len(calls) == 2
    else:
        with pytest.raises(RuntimeError, match="returned null after bounded retries"):
            accounting.rpc("eth_getTransactionReceipt", ["0xtransaction"])
        assert len(calls) == accounting.EXPLORER_HTTP_MAX_ATTEMPTS


def test_explorer_logs_must_match_canonical_receipt():
    tx = "0x" + "ab" * 32
    block_hash = "0x" + "cd" * 32
    topics = [accounting.TRANSFER_TOPIC, "0x" + "00" * 12 + "11" * 20,
              "0x" + "00" * 12 + "22" * 20]
    data = "0x" + format(123, "064x")
    receipt_log = {"address": accounting.WSDA, "topics": topics, "data": data,
                   "blockHash": block_hash, "transactionHash": tx, "logIndex": "0x0", "removed": False}
    receipt = {"transactionHash": tx, "blockHash": block_hash, "blockNumber": "0x2",
               "status": "0x1", "gasUsed": "0x5208", "effectiveGasPrice": "0x1", "logs": [receipt_log]}
    block = {"hash": block_hash, "number": "0x2"}
    explorer_log = {"address": {"hash": accounting.WSDA}, "topics": topics + [None],
                    "data": data, "block_hash": block_hash, "block_number": 2,
                    "transaction_hash": tx, "index": 0, "decoded": None}

    verified = accounting.verify_transaction_evidence(tx, receipt, block, [explorer_log])
    assert verified[0]["decoded"]["parameters"][2]["value"] == "123"
    with pytest.raises(accounting.LogEvidenceError, match="do not match receipt"):
        accounting.verify_transaction_evidence(tx, receipt, block, [])
    with pytest.raises(accounting.LogEvidenceError, match="noncanonical block"):
        accounting.verify_transaction_evidence(tx, receipt, {"hash": "0xother", "number": "0x2"}, [explorer_log])
    with pytest.raises(accounting.LogEvidenceError, match="do not match receipt"):
        accounting.verify_transaction_evidence(tx, receipt, block, [dict(explorer_log, data="0x" + format(124, "064x"))])


def test_empty_logs_require_an_empty_canonical_receipt():
    tx = "0x" + "ab" * 32
    block_hash = "0x" + "cd" * 32
    receipt = {"transactionHash": tx, "blockHash": block_hash, "blockNumber": "0x2",
               "status": "0x1", "gasUsed": "0x5208", "effectiveGasPrice": "0x1", "logs": []}
    assert accounting.verify_transaction_evidence(tx, receipt, {"hash": block_hash, "number": "0x2"}, []) == []


@pytest.mark.parametrize("cache_state", ["missing", "expired", "corrupt", "incomplete", "unverified", "reorg"])
def test_unusable_cache_is_refetched_and_verified(monkeypatch, tmp_path, cache_state):
    tx = "0x" + "ab" * 32
    block_hash = "0x" + "cd" * 32
    receipt = {"transactionHash": tx, "blockHash": block_hash, "blockNumber": "0x2",
               "status": "0x1", "gasUsed": "0x5208", "effectiveGasPrice": "0x1", "logs": []}
    block = {"hash": block_hash, "number": "0x2"}
    calls = []

    def fake_rpc(method, params):
        return receipt if method == "eth_getTransactionReceipt" else block

    def fake_fetch(transaction_hash):
        calls.append(transaction_hash)
        return {"items": [], "next_page_params": None}

    monkeypatch.setattr(accounting, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(accounting, "RESTORED_CACHE_DIR", tmp_path)
    monkeypatch.setattr(accounting, "rpc", fake_rpc)
    monkeypatch.setattr(accounting, "fetch_router_logs", fake_fetch)
    if cache_state != "missing":
        accounting.verified_router_logs(tx)
        path = tmp_path / str(accounting.CHAIN) / tx / (block_hash + ".json")
        if cache_state == "expired":
            cached = json.loads(path.read_text(encoding="utf-8"))
            cached["verified_at"] = "2000-01-01T00:00:00+00:00"
            path.write_text(json.dumps(cached), encoding="utf-8")
        elif cache_state == "corrupt":
            path.write_text("{", encoding="utf-8")
        elif cache_state == "incomplete":
            cached = json.loads(path.read_text(encoding="utf-8"))
            cached["explorer_logs"] = [{"address": accounting.WSDA}]
            path.write_text(json.dumps(cached), encoding="utf-8")
        elif cache_state == "unverified":
            cached = json.loads(path.read_text(encoding="utf-8"))
            cached["evidence_status"] = "INCOMPLETE"
            path.write_text(json.dumps(cached), encoding="utf-8")
        else:
            block["hash"] = receipt["blockHash"] = "0x" + "ef" * 32
        calls.clear()
    assert accounting.verified_router_logs(tx)["evidence_status"] == "VALID_EMPTY_LOGS"
    assert calls == [tx]
    calls.clear()
    assert accounting.verified_router_logs(tx)["items"] == []
    assert calls == []


def test_noncanonical_receipt_never_enters_cache(monkeypatch, tmp_path):
    tx = "0x" + "ab" * 32
    receipt = {"transactionHash": tx, "blockHash": "0x" + "cd" * 32,
               "blockNumber": "0x2", "status": "0x1", "gasUsed": "0x5208",
               "effectiveGasPrice": "0x1", "logs": []}
    monkeypatch.setattr(accounting, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(accounting, "RESTORED_CACHE_DIR", tmp_path)
    monkeypatch.setattr(accounting, "rpc", lambda method, params: receipt if method == "eth_getTransactionReceipt"
                        else {"hash": "0x" + "ef" * 32, "number": "0x2"})
    monkeypatch.setattr(accounting, "fetch_router_logs", lambda _: {"items": [], "next_page_params": None})
    with pytest.raises(accounting.LogEvidenceError, match="noncanonical block"):
        accounting.verified_router_logs(tx)
    assert not list(tmp_path.rglob("*.json"))


def test_router_fee_mismatch_is_unresolved(monkeypatch, tmp_path):
    tx = "0x" + "ab" * 32
    receipt = {"transactionHash": tx, "blockHash": "0x" + "cd" * 32, "blockNumber": "0x2",
               "status": "0x1", "gasUsed": "0x5208", "effectiveGasPrice": "0x1", "logs": []}
    monkeypatch.setattr(accounting, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(accounting, "rpc", lambda method, params: receipt)
    with pytest.raises(accounting.LogEvidenceError, match="gas disagree"):
        accounting.verified_router_logs(tx, True, "21001")
    assert not list(tmp_path.rglob("*.json"))


def test_historical_router_proceeds_require_complete_verified_logs(monkeypatch, tmp_path):
    block_hash = "0x" + "cd" * 32
    pool, router, wallet = "0x" + "11" * 20, accounting.ROUTER, accounting.WALLET
    block = {"hash": block_hash, "number": "0x2"}
    receipts, pages = {}, {}
    for index, amount in enumerate((Decimal("30.1745609478"), Decimal("8.7052919473")), 1):
        tx = "0x" + format(index, "064x")
        raw = int(amount * Decimal(10**18))
        logs, explorer = [], []
        for source, target in ((pool, router), (router, wallet)):
            topics = [accounting.TRANSFER_TOPIC, "0x" + "00"*12 + source[2:],
                      "0x" + "00"*12 + target[2:]]
            data = "0x" + format(raw, "064x")
            log_index = len(logs)
            logs.append({"address": accounting.WSDA, "topics": topics, "data": data,
                         "blockHash": block_hash, "transactionHash": tx,
                         "logIndex": hex(log_index), "removed": False})
            explorer.append({"address": {"hash": accounting.WSDA}, "topics": topics,
                             "data": data, "block_hash": block_hash, "block_number": 2,
                             "transaction_hash": tx, "index": log_index})
        receipts[tx] = {"transactionHash": tx, "blockHash": block_hash, "blockNumber": "0x2",
                        "status": "0x1", "gasUsed": "0x5208", "effectiveGasPrice": "0x1", "logs": logs}
        pages[tx] = {"items": explorer, "next_page_params": None}
    monkeypatch.setattr(accounting, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(accounting, "RESTORED_CACHE_DIR", tmp_path)
    monkeypatch.setattr(accounting, "rpc", lambda method, params: receipts[params[0]]
                        if method == "eth_getTransactionReceipt" else block)
    monkeypatch.setattr(accounting, "fetch_router_logs", lambda tx: pages[tx])
    proceeds = Decimal(0)
    for tx in receipts:
        verified = accounting.verified_router_logs(tx, True, "21000")["items"]
        flows = accounting.wsda_transfer_flows(verified)
        proceeds += wsda_sell_proceeds(flows, wallet, router, accounting.ZERO)
        with pytest.raises(accounting.LogEvidenceError, match="do not match receipt"):
            accounting.verify_transaction_evidence(tx, receipts[tx], block, pages[tx]["items"][:1])
    assert proceeds == Decimal("38.8798528951")
    zero = Decimal(0)
    expected_cash = native_cash_expected(zero, zero, zero, zero, zero, zero, zero,
                                         zero, proceeds, zero, zero)
    assert Decimal("38.8798528951") - expected_cash == zero


def test_nontransfer_wsda_event_cannot_fabricate_proceeds():
    event = {"address": {"hash": accounting.WSDA}, "data": "0x" + "00"*32,
             "topics": ["0x" + "ef"*32],
             "decoded": {"parameters": [{"name": "from", "value": "0xpool"},
                                         {"name": "to", "value": accounting.ROUTER},
                                         {"name": "value", "value": "1000000000000000000"}]}}
    assert accounting.wsda_transfer_flows([event]) == []


def _lot(buy_tx, quantity):
    value = Decimal(quantity)
    return {
        "buy_hash": buy_tx,
        "qty": value,
        "remaining": value,
        "cost": Decimal("20"),
        "buy_gas": Decimal("0.01"),
    }


def test_fifo_token_transfer_out_removes_oldest_lots_and_leaves_actual_balance():
    lots = deque([
        _lot("older-partial", "33.086381458051294933"),
        _lot("unresolved-buy", "83.958235908240956719"),
        _lot("next-buy", "60.289268908555882608"),
        _lot("current-buy", "82.3738641465379469"),
    ])
    transferred = Decimal("177.333886274848134260")
    matches, unmatched = consume_fifo_lots(lots, transferred)

    assert unmatched == 0
    assert [row["lot"]["buy_hash"] for row in matches] == [
        "older-partial", "unresolved-buy", "next-buy"
    ]
    assert len(lots) == 1
    assert lots[0]["buy_hash"] == "current-buy"
    assert lots[0]["remaining"] == Decimal("82.3738641465379469")


def test_fifo_transfer_out_remains_unresolved_when_it_exceeds_confirmed_lots():
    lots = deque([_lot("known-buy", "5")])
    matches, unmatched = consume_fifo_lots(lots, Decimal("7"))

    assert len(matches) == 1
    assert unmatched == Decimal("2")
    assert not lots


def test_native_cash_reconciliation_includes_opening_balance_and_internal_flows():
    expected = native_cash_expected(
        opening_balance=Decimal("100"),
        opening_wsda=Decimal("10"),
        native_in=Decimal("20"),
        native_out=Decimal("5"),
        router_buy_spend=Decimal("30"),
        wsda_external_in=Decimal("3"),
        wsda_external_out=Decimal("2"),
        wsda_router_spend=Decimal("4"),
        sell_proceeds=Decimal("12"),
        residual_wsda=Decimal("4"),
        wallet_fees=Decimal("0.5"),
    )
    assert expected == Decimal("99.5")


def test_native_balance_cash_reconciliation_uses_indexed_block_and_flags_latest_lag():
    state = native_balance_index_state(
        indexed_raw="247469594076294115599",
        latest_raw="247523847240327461306",
        explorer_raw="247469594076294115599",
    )
    assert state["indexed_balance_sda"] == Decimal("247.469594076294115599")
    assert state["latest_balance_sda"] == Decimal("247.523847240327461306")
    assert state["index_lag_sda"] == Decimal("0.054253164033345707")
    assert state["index_lag_detected"] is True
    assert state["explorer_balance_matches"] is True


def test_whole_wallet_quote_is_allocated_pro_rata_across_fifo_lots():
    first = allocate_open_lot_value("30", "40", "100")
    second = allocate_open_lot_value("30", "60", "100")

    assert first == Decimal("12")
    assert second == Decimal("18")
    assert first + second == Decimal("30")


def test_wsda_sell_proceeds_counts_router_hop_only_once():
    flows = [
        ("0xpool", "0xrouter", Decimal("20")),
        ("0xrouter", "0xwallet", Decimal("20")),
    ]
    assert wsda_sell_proceeds(flows, "0xwallet", "0xrouter", "0xzero") == Decimal("20")


def test_wsda_sell_proceeds_uses_router_fallback_without_wallet_receipt():
    flows = [("0xpool", "0xrouter", Decimal("7.5"))]
    assert wsda_sell_proceeds(flows, "0xwallet", "0xrouter", "0xzero") == Decimal("7.5")


def test_confirmed_sell_wsda_receipt_is_not_counted_again_as_external_inflow():
    flows = [("0xpool", "0xwallet", Decimal("112.089205424448730824"))]
    assert wsda_sell_proceeds(flows, "0xwallet", "0xrouter", "0xzero") == Decimal("112.089205424448730824")
    assert wsda_external_in_for_transaction(
        flows, "0xwallet", "0xrouter", confirmed_sell=True
    ) == Decimal("0")


def test_non_sell_external_wsda_inflow_remains_in_cash_reconciliation():
    flows = [("0xexternal", "0xwallet", Decimal("5.25"))]
    assert wsda_external_in_for_transaction(
        flows, "0xwallet", "0xrouter", confirmed_sell=False
    ) == Decimal("5.25")


def test_production_wallet_cash_reconciles_both_sell_settlement_paths():
    router_only = [("0xpool", "0xrouter", Decimal("388.034190138358737247"))]
    wallet_receipt = [("0xpool", "0xwallet", Decimal("112.089205424448730824"))]
    proceeds = (
        wsda_sell_proceeds(router_only, "0xwallet", "0xrouter", "0xzero")
        + wsda_sell_proceeds(wallet_receipt, "0xwallet", "0xrouter", "0xzero")
    )
    external_in = (
        wsda_external_in_for_transaction(
            router_only, "0xwallet", "0xrouter", confirmed_sell=True
        )
        + wsda_external_in_for_transaction(
            wallet_receipt, "0xwallet", "0xrouter", confirmed_sell=True
        )
    )
    expected_native = native_cash_expected(
        opening_balance=Decimal("0"),
        opening_wsda=Decimal("0"),
        native_in=Decimal("502.2"),
        native_out=Decimal("201.336831839026230645"),
        router_buy_spend=Decimal("526.5906"),
        wsda_external_in=external_in,
        wsda_external_out=Decimal("0"),
        wsda_router_spend=Decimal("0"),
        sell_proceeds=proceeds,
        residual_wsda=Decimal("0.842286993814061367"),
        wallet_fees=Decimal("0.938526920505734916"),
    )
    assert proceeds == Decimal("500.123395562807468071")
    assert external_in == Decimal("0")
    assert expected_native == Decimal("272.615149809461441143")


def _exact_input_single_data(token_in, token_out, recipient, amount_in):
    def address_word(address):
        return address.lower().replace("0x", "").rjust(64, "0")
    def number_word(value):
        return f"{int(value):064x}"
    return "0x414bf389" + "".join([
        address_word(token_in), address_word(token_out), number_word(3000),
        address_word(recipient), number_word(1795465557), number_word(amount_in),
        number_word(0), number_word(0),
    ])


def test_router_buy_is_verified_from_exact_input_single_calldata_without_logs():
    wallet = "0x9e3643f2ac15c91ee83aa2814015f15b18d573f2"
    wsda = "0xe4095a910209d7be03b55d02f40d4554b1666182"
    token = "0x29c6c953e7436170f79d3106639194d506d15d37"
    detail = {
        "raw_input": _exact_input_single_data(wsda, token, wallet, 30 * 10**18),
        "decoded_input": {"parameters": []},
    }
    assert router_buy_calldata_matches(
        detail, {}, token, Decimal("30"), wallet, wsda
    )


def test_router_buy_is_verified_from_multicall_inner_exact_input_single():
    wallet = "0x9e3643f2ac15c91ee83aa2814015f15b18d573f2"
    wsda = "0xe4095a910209d7be03b55d02f40d4554b1666182"
    token = "0x29c6c953e7436170f79d3106639194d506d15d37"
    inner = _exact_input_single_data(wsda, token, wallet, 30 * 10**18)
    detail = {
        "raw_input": "0xac9650d8",
        "decoded_input": {"parameters": [{"name": "arg0", "value": [inner]}]},
    }
    assert router_buy_calldata_matches(
        detail, {}, token, Decimal("30"), wallet, wsda
    )


def test_router_buy_calldata_fallback_rejects_sell_wrong_recipient_and_wrong_value():
    wallet = "0x9e3643f2ac15c91ee83aa2814015f15b18d573f2"
    other = "0x5c76fa70407c54243af0a86db23094bc38a4b6f1"
    wsda = "0xe4095a910209d7be03b55d02f40d4554b1666182"
    token = "0x29c6c953e7436170f79d3106639194d506d15d37"
    sell = {"raw_input": _exact_input_single_data(token, wsda, wallet, 0)}
    wrong_recipient = {"raw_input": _exact_input_single_data(wsda, token, other, 30 * 10**18)}
    valid = {"raw_input": _exact_input_single_data(wsda, token, wallet, 30 * 10**18)}
    assert not router_buy_calldata_matches(sell, {}, token, Decimal("30"), wallet, wsda)
    assert not router_buy_calldata_matches(wrong_recipient, {}, token, Decimal("30"), wallet, wsda)
    assert not router_buy_calldata_matches(valid, {}, token, Decimal("29"), wallet, wsda)



def test_explorer_honors_retry_after_with_a_hard_upper_bound(monkeypatch):
    calls = []
    delays = []

    def fake_get(*args, **kwargs):
        calls.append(args)
        response = requests.Response()
        if len(calls) == 1:
            response.status_code = 429
            response.headers["Retry-After"] = "120"
            return response
        response.status_code = 200
        response._content = b"{}"
        return response

    monkeypatch.setattr(
        accounting.THREAD_STATE, "session",
        type("Session", (), {"get": staticmethod(fake_get)})(), raising=False,
    )
    monkeypatch.setattr(accounting.time, "sleep", delays.append)
    assert accounting.get("/test") == {}
    assert len(calls) == 2
    assert delays == [120]



def test_receipt_block_hash_and_reorg_failures_have_distinct_categories():
    tx = "0x" + "ab" * 32
    block_hash = "0x" + "cd" * 32
    topics = [accounting.TRANSFER_TOPIC, "0x" + "00" * 12 + "11" * 20,
              "0x" + "00" * 12 + "22" * 20]
    data = "0x" + format(123, "064x")
    receipt_log = {"address": accounting.WSDA, "topics": topics, "data": data,
                   "blockHash": block_hash, "transactionHash": tx, "logIndex": "0x0", "removed": False}
    receipt = {"transactionHash": tx, "blockHash": block_hash, "blockNumber": "0x2",
               "status": "0x1", "gasUsed": "0x5208", "effectiveGasPrice": "0x1",
               "logs": [receipt_log]}
    block = {"hash": block_hash, "number": "0x2"}
    explorer = {"address": {"hash": accounting.WSDA}, "topics": topics,
                "data": data, "block_hash": block_hash, "block_number": 2,
                "transaction_hash": tx, "index": 0}

    with pytest.raises(accounting.LogEvidenceError, match="RECEIPT_MISMATCH"):
        accounting.verify_transaction_evidence("0x" + "ef" * 32, receipt, block, [explorer])
    with pytest.raises(accounting.LogEvidenceError, match="REORG_DETECTED"):
        accounting.verify_transaction_evidence(tx, receipt, {"hash": "0x" + "ef" * 32,
                                                              "number": "0x2"}, [explorer])
    with pytest.raises(accounting.LogEvidenceError, match="BLOCK_HASH_MISMATCH"):
        accounting.verify_transaction_evidence(tx, receipt, block,
            [dict(explorer, block_hash="0x" + "ef" * 32)])
    with pytest.raises(accounting.LogEvidenceError, match="log indices"):
        accounting.verify_transaction_evidence(tx, receipt, block, [dict(explorer, index=1)])


def test_explorer_rate_limit_retries_long_enough_to_recover(monkeypatch):
    calls = []
    sleeps = []

    def fake_get(*args, **kwargs):
        calls.append(args)
        response = requests.Response()
        if len(calls) < accounting.EXPLORER_HTTP_MAX_ATTEMPTS:
            response.status_code = 429
        else:
            response.status_code = 200
            response._content = b'{"ok": true}'
        return response

    monkeypatch.setattr(accounting.THREAD_STATE, "session", type("Session", (), {"get": staticmethod(fake_get)})(), raising=False)
    monkeypatch.setattr(accounting.time, "sleep", sleeps.append)
    assert accounting.get("/test") == {"ok": True}
    assert len(calls) == accounting.EXPLORER_HTTP_MAX_ATTEMPTS
    assert sleeps == [5, 10, 20, 40, 80, 160, 180]


def test_explorer_retry_after_is_honored_and_capped():
    response = requests.Response()
    response.headers["Retry-After"] = "90"
    assert accounting._retry_delay(response, 0) == 90
    response.headers["Retry-After"] = "999"
    assert accounting._retry_delay(response, 0) == accounting.EXPLORER_MAX_RETRY_DELAY_SECONDS


def test_explorer_retry_after_http_date_is_supported():
    response = requests.Response()
    response.headers["Retry-After"] = "Wed, 21 Oct 2037 07:28:00 GMT"
    assert accounting._retry_delay(response, 0) == accounting.EXPLORER_MAX_RETRY_DELAY_SECONDS


def test_accounting_code_guard_ignores_unrelated_deployment_workflow_changes():
    workflow = Path(".github/workflows/real-accounting-readonly.yml").read_text(encoding="utf-8")
    assert 'BASE_SHA="$(git rev-parse HEAD)"' in workflow
    assert 'git diff --name-only "$BASE_SHA" origin/main -- real_accounting_state.json real_accounting_sync_health.json' in workflow
    assert 'git diff --name-only "$BASE_SHA" origin/main --' in workflow
    assert "'*.py'" in workflow
    assert "'*.sh'" in workflow
    assert "requirements.txt" in workflow
    assert ".github/workflows/real-accounting-readonly.yml" in workflow
    assert "'*.yml'" not in workflow
    assert "'*.yaml'" not in workflow


def test_wallet_assets_is_initialized_before_report_construction():
    source = inspect.getsource(accounting.main)
    assert source.index("wallet_assets=wallet_asset_valuations(") < source.index('report={"schema_version":2')
    assert source.index("bot_active_contracts=") < source.index("wallet_assets=wallet_asset_valuations(")


def test_accounting_publication_fails_closed_on_concurrent_checkpoint_changes():
    workflow = Path(".github/workflows/real-accounting-readonly.yml").read_text(encoding="utf-8")
    publish_index = workflow.index("- name: Publish accounting sync result")
    next_step = workflow.find("\\n      - name:", publish_index + 1)
    publish_block = workflow[publish_index:next_step]
    assert 'ACCOUNTING_CONFLICTS="$(git diff --name-only "$BASE_SHA" origin/main -- real_accounting_state.json real_accounting_sync_health.json)"' in publish_block
    assert "refusing to overwrite newer financial state" in publish_block
    assert "refusing to publish a candidate collected under an older revision" in publish_block
    assert "for attempt in 1 2 3" in publish_block


def test_accounting_publisher_has_bounded_timeout_and_watchdog():
    workflow = Path(".github/workflows/real-accounting-readonly.yml").read_text(encoding="utf-8")
    publish_index = workflow.index("- name: Publish accounting sync result")
    next_step = workflow.find("\n      - name:", publish_index + 1)
    publish_block = workflow[publish_index:next_step]
    assert "timeout-minutes: 8" in publish_block
    assert "timeout --kill-after=5s 30s git fetch origin main" in publish_block
    assert "timeout --kill-after=5s 30s git rebase origin/main" in publish_block
    assert "timeout --kill-after=5s 30s git push origin HEAD:main" in publish_block
    assert 'GIT_TERMINAL_PROMPT: "0"' in publish_block
    watchdog = Path(".github/workflows/real-accounting-publisher-watchdog.yml").read_text(encoding="utf-8")
    assert 'workflow_id: "real-accounting-readonly.yml"' in watchdog
    assert 'step.name === "Publish accounting sync result"' in watchdog
    assert 'step.name === "Wait for approved fail-closed worker"' in watchdog
    assert "async function codeChangedSince(runSha)" in watchdog
    assert "github.rest.repos.compareCommits" in watchdog
    assert "if (!codeOutdated) continue;" in watchdog
    assert 'const collectorNotStarted = collector?.status === "pending";' in watchdog
    assert 'const publisherNotStarted = publisher?.status === "pending";' in watchdog
    assert "Protecting active authoritative accounting publisher" in watchdog
    assert "if (runSha === mainSha) return false;" in watchdog
    assert "cancelStuckPublisher" not in watchdog
    assert "publisherAge > 7 * 60 * 1000" not in watchdog
    assert 'const collectorNotStarted = collector?.status === "pending";' in watchdog
    assert 'const publisherNotStarted = publisher?.status === "pending";' in watchdog
    assert "Protecting active authoritative accounting publisher" in watchdog
    assert 'cancelWorkflowRunSafely(run.id, reason, "in_progress")' in watchdog
    assert 'status: "queued"' in watchdog
    assert "queuedData.workflow_runs" in watchdog
    assert "5 * 60 * 1000" in watchdog
    assert "publisherAge > 7 * 60 * 1000" not in watchdog


def test_accounting_watchdog_ignores_state_only_sha_drift():
    watchdog = Path(".github/workflows/real-accounting-publisher-watchdog.yml").read_text(
        encoding="utf-8"
    )
    assert "github.rest.repos.compareCommits" in watchdog
    assert '(filename.endsWith(".py") && !filename.startsWith("tests/"))' in watchdog
    assert 'filename === ".github/workflows/real-accounting-readonly.yml"' in watchdog
    assert 'filename.endsWith(".sh")' in watchdog
    assert '["requirements.txt", "pyproject.toml", "package.json", "vercel.json"]' in watchdog
    assert "if (!codeOutdated) continue;" in watchdog


def test_accounting_rebuild_retriggers_for_wallet_sync_contract_changes():
    workflow = Path(".github/workflows/real-accounting-readonly.yml").read_text(encoding="utf-8")
    assert '"real_wallet_reconciliation.py"' in workflow
    assert '"real_paper_bridge.py"' in workflow


def test_accounting_publisher_watchdog_has_immediate_recovery_triggers():
    watchdog = Path(".github/workflows/real-accounting-publisher-watchdog.yml").read_text(encoding="utf-8")
    assert "async function cancelWorkflowRunSafely" in watchdog
    assert "[404, 409, 422].includes(error.status)" in watchdog
    assert '"POST /repos/{owner}/{repo}/actions/runs/{run_id}/force-cancel"' in watchdog
    assert "let queuedCancelFallback = false;" in watchdog
    assert "normal cancellation fallback for verified obsolete queued accounting run" in watchdog
    assert "runnerAcquired" in watchdog
    assert "github.request(" in watchdog
    assert 'expectedStatus === "queued"' in watchdog
    assert "github.rest.actions.getWorkflowRun" in watchdog
    assert "async function readRunSafely(runId)" in watchdog
    assert "before.status !== expectedStatus" in watchdog
    assert 'final.status === "completed" && final.conclusion === "cancelled"' in watchdog
    assert 'collector?.status !== "pending" || publisher?.status !== "pending"' in watchdog
    assert "for (let attempt = 1; attempt <= 3; attempt++)" in watchdog
    assert "await new Promise(resolve => setTimeout(resolve, 1000 * attempt))" in watchdog
    assert watchdog.count("cancelWorkflowRunSafely(") >= 3
    assert "Protecting active authoritative accounting publisher" in watchdog
    assert "publisherAge" not in watchdog
    assert 'workflow_run:' in watchdog
    assert 'workflows: ["Real bridge unit tests"]' in watchdog
    assert "github.event.workflow_run.event == 'push'" in watchdog
    assert 'paths:' in watchdog
    assert '".github/workflows/real-accounting-publisher-watchdog.yml"' in watchdog
