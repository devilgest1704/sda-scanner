from collections import deque
from decimal import Decimal

from scripts.rebuild_real_accounting import (
    allocate_open_lot_value,
    consume_fifo_lots,
    router_buy_calldata_matches,
    native_cash_expected,
    wsda_sell_proceeds,
    wsda_external_in_for_transaction,
)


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
