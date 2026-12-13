from collections import deque
from decimal import Decimal

from scripts.rebuild_real_accounting import (
    allocate_open_lot_value,
    allocate_partial_sell,
    consume_fifo_lots,
    match_manual_sell_remainders,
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


def test_partial_sell_allocates_proceeds_and_transaction_gas_to_confirmed_fifo_quantity():
    allocation = allocate_partial_sell(
        "3856.4611", "3290.4785262305949",
        "76.320284300242090371", "0.000446217462112272",
    )
    assert allocation["share"] == Decimal("3290.4785262305949") / Decimal("3856.4611")
    assert allocation["proceeds"] < Decimal("76.320284300242090371")
    assert allocation["sell_gas"] < Decimal("0.000446217462112272")
    assert allocation["proceeds"] + (
        Decimal("76.320284300242090371") - allocation["proceeds"]
    ) == Decimal("76.320284300242090371")


def test_manual_sell_remainder_matches_only_unique_exact_wallet_reconciliation_evidence():
    tx = "0x02faa21862e14fe92e1fe48356ba519b7aa757f7c1b54bfeb608f6fddd184b83"
    token = "0x29c6c953e7436170f79d3106639194d506d15d37"
    unmatched = [{
        "sell_tx": tx, "contract": token, "token": "SNVA",
        "unmatched_quantity": "565.982573769405076486",
        "timestamp": "2026-12-13T19:48:04.000000Z",
    }]
    ledger = [{
        "action": "MANUAL_SELL", "source": "wallet_reconciliation",
        "accounting_status": "PROCEEDS_UNKNOWN", "token": token,
        "sold_quantity_raw": "565982573769405100000",
        "cost_basis_sda": "29.999998234508723",
        "at": "2026-12-13T21:36:56.129875+00:00",
    }]
    matches = match_manual_sell_remainders(unmatched, ledger, {token: {"decimals": 18}})
    assert len(matches) == 1
    assert matches[0]["sell_tx"] == tx
    assert matches[0]["basis_included_in_bot_pnl"] is False
    assert matches[0]["ledger_cost_basis_sda"] == "29.999998234508723"


def test_manual_sell_remainder_rejects_ambiguous_or_unrelated_ledger_rows():
    token = "0x29c6c953e7436170f79d3106639194d506d15d37"
    unmatched = [{
        "sell_tx": "0x02faa21862e14fe92e1fe48356ba519b7aa757f7c1b54bfeb608f6fddd184b83",
        "contract": token, "token": "SNVA",
        "unmatched_quantity": "565.982573769405076486",
        "timestamp": "2026-12-13T19:48:04.000000Z",
    }]
    row = {
        "action": "MANUAL_SELL", "source": "wallet_reconciliation",
        "accounting_status": "PROCEEDS_UNKNOWN", "token": token,
        "sold_quantity_raw": "565982573769405100000",
        "cost_basis_sda": "29.999998234508723",
        "at": "2026-12-13T21:36:56.129875+00:00",
    }
    assert match_manual_sell_remainders(unmatched, [row, dict(row)], {token: {"decimals": 18}}) == []
    unrelated = dict(row, source="external", at="2026-12-13T21:36:56.129875+00:00")
    assert match_manual_sell_remainders(unmatched, [unrelated], {token: {"decimals": 18}}) == []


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


def test_manual_sell_remainder_never_bypasses_exact_pine_ownership_gate():
    token = "0xa082db3d32368fa4df443b17e092b790530b64e0"
    unmatched = [{
        "sell_tx": "0x87fc686399fc8986ffaf20759dfbc8e8fae5ce0cc4cfc1c2e81fa27bf1a88fbb",
        "contract": token, "token": "PINE",
        "unmatched_quantity": "263.75",
        "timestamp": "2026-12-13T19:48:04.000000Z",
    }]
    ledger = [{
        "action": "MANUAL_SELL", "source": "wallet_reconciliation",
        "accounting_status": "PROCEEDS_UNKNOWN", "token": token,
        "sold_quantity_raw": "263750000000000000000",
        "cost_basis_sda": "30",
        "at": "2026-12-13T20:00:00.000000+00:00",
    }]
    assert match_manual_sell_remainders(unmatched, ledger, {token: {"decimals": 18}}) == []
