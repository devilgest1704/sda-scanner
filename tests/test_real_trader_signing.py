from types import SimpleNamespace

import pytest
import real_trader
from eth_account import Account
from eth_utils import to_checksum_address


def test_send_transaction_checksums_destination_and_only_uses_mocked_broadcast(monkeypatch):
    token = "0xbe7360fe473e65a4afee06c776440ec2e807182f"
    signed_tx = SimpleNamespace(raw_transaction=b"\x01\x02", hash=b"\xab" * 32)
    captured = {}
    order = []
    rpc_calls = []

    class FakeAccount:
        address = "0x1111111111111111111111111111111111111111"

        def sign_transaction(self, tx):
            captured.update(tx)
            return signed_tx

    def fake_rpc(method, params):
        order.append("mocked_rpc")
        rpc_calls.append((method, params))
        return "0x" + "cd" * 32

    monkeypatch.setattr(real_trader, "next_nonce", lambda address: 7)
    monkeypatch.setattr(real_trader, "gas_price", lambda: 42)
    monkeypatch.setattr(real_trader, "rpc", fake_rpc)
    monkeypatch.setattr(real_trader.cfg, "REAL_TRADING_ENABLED", False)
    monkeypatch.setattr(real_trader.cfg, "REAL_TRADING_DRY_RUN", True)

    def persist_intent(metadata):
        order.append("persist_intent")
        assert metadata["nonce"] == 7

    tx_hash, gas, gas_price = real_trader.send_transaction(
        FakeAccount(), token, "0x095ea7b3", 0, 100000,
        before_broadcast=persist_intent,
    )

    assert captured["to"] == to_checksum_address(token)
    assert captured["nonce"] == 7
    assert captured["gas"] == 100000
    assert captured["gasPrice"] == 42
    assert tx_hash == "0x" + "cd" * 32
    assert gas == 100000
    assert gas_price == 42
    assert order == ["persist_intent", "mocked_rpc"]
    assert rpc_calls == [("eth_sendRawTransaction", ["0x0102"])]


def test_eth_account_signs_the_same_token_only_after_checksum_conversion():
    account = Account.from_key("0x" + "11" * 32)
    token = "0xbe7360fe473e65a4afee06c776440ec2e807182f"
    tx = {
        "chainId": 1,
        "nonce": 0,
        "to": token,
        "value": 0,
        "gas": 21000,
        "gasPrice": 1,
    }

    with pytest.raises(TypeError, match="invalid fields"):
        account.sign_transaction(tx)

    tx["to"] = to_checksum_address(token)
    signed = account.sign_transaction(tx)
    assert signed.raw_transaction
