import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest

from protection.health import assess
from protection.worker import cycle, loop

TOKEN = "0x" + "1" * 40
WALLET = "0x" + "2" * 40
CLOCK = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def observer(tmp_path):
    p = {"position_id": "lot", "amount_sda": "100", "token_amount_raw": 100}
    state = {"positions": {TOKEN: p}, "pending_buys": {}, "pending_sells": {}, "trades": []}
    chain = Mock(spec=["wallet", "head", "canonical", "balance", "decimals", "reference", "receipt_status",
                       "wallet_transfers", "block_hash"])
    chain.wallet = WALLET
    chain.head.return_value = {"number": "0x10", "hash": "block", "timestamp": hex(int(CLOCK.timestamp()))}
    chain.balance.return_value = 100
    chain.decimals.return_value = 0
    chain.canonical.return_value = True
    chain.wallet_transfers.return_value = []
    chain.block_hash.return_value = "block"
    chain.receipt_status.return_value = "MINED_REQUIRES_ACCOUNTING"

    def run(price="1", age=0):
        (tmp_path / "real_trade_state.json").write_text(json.dumps(state))
        (tmp_path / "real_accounting_state.json").write_text(json.dumps({
            "chain_id": 97453, "wallet": WALLET, "blockchain_range": {"latest_block": 14},
            "open_positions": [{"token": TOKEN}]}))
        inputs = {path: path.read_bytes() for path in tmp_path.iterdir()}
        chain.reference.return_value = {"price_sda": price, "timestamp": (CLOCK-timedelta(seconds=age)).isoformat()}
        with patch("real_market_price.newest_supabase_price", return_value=None):
            report = cycle(tmp_path, chain, lambda: CLOCK)
        assert inputs == {path: path.read_bytes() for path in tmp_path.iterdir()}
        return report
    return run, state, p, chain


@pytest.mark.parametrize(("price", "action"), [
    ("0.50", "FULL_SELL"), ("0.51", "HOLD"), ("1.10", "HOLD"),
    ("1.25", "PARTIAL_SELL"), ("1.50", "FULL_SELL")])
def test_offline_snapshot_independent_of_actions(observer, price, action):
    run, _, _, _ = observer
    r = run(price)
    assert r["positions"][0]["decision"]["action"] == action
    assert r["wallet_consistent"] and r["fresh_evaluated"] == 1


def test_confirmed_partial_trails_and_unresolved_basis_blocks(observer):
    run, _, p, _ = observer
    p.update(trailing_armed=True, profit_partial_done=True, highest_price_since_trailing_activation="1.60")
    assert run("1.36")["positions"][0]["decision"]["reason"] == "TRAILING_STOP"
    p["cost_basis_status"] = "UNKNOWN"
    assert run("1.36")["unresolved_basis"] == 1


def test_old_reference_and_manual_balance_changes_do_not_create_sales(observer):
    run, _, _, chain = observer
    assert run("2", 301)["stale_price"] == 1
    for qty, status in [(80, "UNRESOLVED_DISPOSAL"), (150, "UNRESOLVED_ACQUISITION")]:
        chain.balance.return_value = qty
        r = run("2")
        assert r["positions"][0]["status"] == status and not r["wallet_consistent"]


@pytest.mark.parametrize("book", ["pending_buys", "pending_sells"])
def test_restart_pending_precedes_manual_attribution(observer, book):
    run, state, _, chain = observer
    state[book][TOKEN] = {"tx_hash": "0x" + "5" * 64}
    chain.balance.return_value = 80
    for _ in range(2):
        r = run("2")
        assert r["pending_intents"] == 1 and r["positions"][0]["status"] == "PENDING_INTENT"
    chain.reference.assert_not_called()


def test_reorg_discards_cycle(observer):
    run, _, _, chain = observer
    chain.canonical.return_value = False
    with pytest.raises(ValueError, match="block changed"):
        run()


def test_unknown_wallet_transfer_is_not_assumed_a_manual_sale(observer):
    run, _, _, chain = observer
    evidence = {"tx": "0xfake", "log_index": 1, "block": 15, "token": "0x" + "4"*40}
    chain.wallet_transfers.return_value = [evidence]
    r = run()
    assert r["transfer_cursor"]["unclassified"] == [evidence]
    assert not r["wallet_consistent"] and r["fresh_evaluated"] == 1


def test_cycle_interval_after_failure_and_restart():
    results = []
    def stop_after_one(delay):
        assert delay == 55
        raise StopIteration
    with pytest.raises(StopIteration):
        loop(Mock(side_effect=OSError()), lambda *r: results.append(r),
             clock=Mock(side_effect=[100, 105]), sleep=stop_after_one)
    loop(lambda: {"fresh_evaluated": 1}, lambda *r: results.append(r), once=True)
    assert results == [(None, "OSError"), ({"fresh_evaluated": 1}, None)]


def test_external_monitor_does_not_confuse_heartbeat_with_coverage():
    h = {"worker_started_at": CLOCK.isoformat(), "mode": "READ_ONLY", "cycle_ok": True,
         "wallet_consistent": True, "positions": [{"position_id": "lot", "token": TOKEN}],
         "last_evaluated_by_position": {"lot": CLOCK.isoformat()}, "managed_positions": 1,
         "fresh_evaluated": 1}
    for seconds, expected in [(60, 0), (120, 1), (180, 2)]:
        now = CLOCK + timedelta(seconds=seconds)
        h["last_heartbeat_at"] = now.isoformat()
        assert assess(h, now)[0] == expected


def test_parity_requires_48_hours_of_independent_matched_inputs():
    from protection.parity import compare
    def series(minutes, corrupt=False):
        for n in range(minutes + 1):
            stamp = (CLOCK + timedelta(minutes=n)).isoformat()
            lot = dict(quantity_raw=100, wallet_raw=100, basis="20", price="0.2",
                       price_timestamp=stamp, price_source="reference", partial_done=False,
                       trailing_armed=False, action="HOLD", reason="NO_THRESHOLD")
            side = dict(worker_id="old", block_hash=f"{n:064x}", pending={}, positions={"lot": lot})
            candidate = dict(side, worker_id="shadow", positions={"lot": dict(lot)})
            if corrupt and n == 9:
                candidate["positions"]["lot"]["quantity_raw"] = 99
            yield dict(observed_at=stamp, scanner=side, shadow=candidate)
    with pytest.raises(ValueError, match="48"):
        compare(series(30))
    with pytest.raises(ValueError, match="quantity"):
        compare(series(40, True))
    assert compare(series(48*60)) == 2881
