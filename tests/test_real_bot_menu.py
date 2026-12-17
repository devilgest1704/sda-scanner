import real_bot_menu


def test_worker_status_is_worker_derived():
    from datetime import datetime, timezone
    status = {"enabled": True, "dry_run": False, "syncStatus": "FRESH",
              "updated_at": datetime.now(timezone.utc).isoformat(),
              "last_successful_scan_at": datetime.now(timezone.utc).isoformat()}
    assert real_bot_menu._status(status) == "🟢 LIVE"


def test_dashboard_position_line_is_compact_and_hides_diagnostics():
    line = real_bot_menu._position_lines("AAA", {
        "market_value_sda": 18.45, "market_pnl_sda": -1.55,
    })
    assert line == ["🔴 AAA 18.45 SDA -1.55"]


def test_telegram_portfolio_scope_uses_bot_value_and_labels_full_wallet_separately():
    accounting={
        "schema_version":1,
        "bot_reconciliation_status":"COMPLETE",
        "wallet_value_method":"FULL_BALANCE_SELL_QUOTE",
        "wallet_value_sda":"523.5542",
        "wallet_value_complete":False,
        "bot_portfolio_value_sda":"508.9295",
        "bot_portfolio_value_complete":True,
        "native_balance_sda":"247.4696",
        "validation":{"native_balance_verified":True},
        "wallet_valuation":{
            "valuation_method":"FULL_BALANCE_SELL_QUOTE",
            "total_assets_count":43,"balance_verified_count":43,"decimals_verified_count":43,
            "unpriced_assets":[{"token":"JOINIT"},{"token":"NXS"}],
            "wallet_assets":[{"category":"WSDA","quantity":"0.8423",
                "balance_verified":True,"decimals_verified":True}],
        },
    }
    health={"bot_reconciliation_status":"COMPLETE",
        "full_wallet_reconciliation_status":"INCOMPLETE"}
    lines=real_bot_menu._accounting_scope_lines(accounting,True,health)
    rendered="\\n".join(lines)
    assert "FULL WALLET: ≥523.55 SDA (partial lower bound) • 2 unpriced" in rendered
    assert "BOT PORTFOLIO: 508.93 SDA" in rendered
    assert "Native SDA: 247.4696 SDA" in rendered
    assert "WSDA: 0.8423 SDA" in rendered
    assert "FULL WALLET reconciliation: INCOMPLETE" in rendered
    assert "Unpriced assets: JOINIT, NXS" in rendered
    assert "CURRENT VERIFIED" in rendered


def test_telegram_never_uses_full_wallet_as_bot_portfolio_when_bot_scope_missing():
    accounting={
        "schema_version":1,"bot_reconciliation_status":"COMPLETE",
        "wallet_value_method":"FULL_BALANCE_SELL_QUOTE","wallet_value_sda":"523.40",
        "wallet_value_complete":False,
        "validation":{"native_balance_verified":True},
        "wallet_valuation":{"total_assets_count":1,"balance_verified_count":1,
            "decimals_verified_count":1,"unpriced_assets":[{"token":"NXS"}],"wallet_assets":[]},
    }
    lines=real_bot_menu._accounting_scope_lines(accounting,True,{"full_wallet_reconciliation_status":"INCOMPLETE"})
    rendered="\\n".join(lines)
    assert "FULL WALLET: 523.40 SDA" not in rendered
    assert "FULL WALLET: ≥523.40 SDA (partial lower bound)" in rendered
    assert "BOT PORTFOLIO: PARTIAL / UNVERIFIED" in rendered


def test_telegram_hides_all_accounting_values_when_snapshot_is_stale():
    accounting={"bot_reconciliation_status":"COMPLETE","wallet_value_sda":"523.40",
        "bot_portfolio_value_sda":"508.90","native_balance_sda":"247.47"}
    rendered="\\n".join(real_bot_menu._accounting_scope_lines(accounting,False,{}))
    assert "FULL WALLET: PARTIAL / UNVERIFIED" in rendered
    assert "BOT PORTFOLIO: PARTIAL / UNVERIFIED" in rendered
    assert "Native SDA: N/A" in rendered
    assert "LAST VERIFIED / STALE" in rendered


def test_telegram_bot_portfolio_partial_value_requires_explicit_verified_lower_bound():
    accounting={
        "bot_reconciliation_status":"COMPLETE",
        "wallet_value_method":"FULL_BALANCE_SELL_QUOTE",
        "wallet_value_sda":"523.40","wallet_value_complete":False,
        "bot_portfolio_value_sda":"500.10","bot_portfolio_value_complete":False,
        "bot_portfolio_value_lower_bound":True,
        "native_balance_sda":"247.47",
        "validation":{"native_balance_verified":True},
        "wallet_valuation":{"total_assets_count":1,"balance_verified_count":1,
            "decimals_verified_count":1,"unpriced_assets":[],"wallet_assets":[]},
    }
    lines=real_bot_menu._accounting_scope_lines(accounting,True,{})
    rendered="\\n".join(lines)
    assert "BOT PORTFOLIO: ≥500.10 SDA (partial lower bound)" in rendered


def test_telegram_does_not_show_complete_bot_portfolio_when_reconciliation_is_incomplete():
    accounting={
        "bot_reconciliation_status":"INCOMPLETE",
        "bot_portfolio_value_sda":"508.90","bot_portfolio_value_complete":True,
        "wallet_value_method":"FULL_BALANCE_SELL_QUOTE","wallet_value_sda":"523.40",
        "wallet_value_complete":False,"validation":{"native_balance_verified":True},
        "wallet_valuation":{"total_assets_count":1,"balance_verified_count":1,
            "decimals_verified_count":1,"unpriced_assets":[{"token":"NXS"}],"wallet_assets":[]},
    }
    health={"bot_reconciliation_status":"INCOMPLETE",
        "full_wallet_reconciliation_status":"INCOMPLETE"}
    rendered="\\n".join(real_bot_menu._accounting_scope_lines(accounting,True,health))
    assert "BOT PORTFOLIO: PARTIAL / UNVERIFIED" in rendered
    assert "BOT accounting: INCOMPLETE" in rendered


def test_telegram_separates_bot_pnl_positions_capacity_and_sell_protection():
    pnl="\\n".join(real_bot_menu._bot_pnl_scope_lines(None,None,None,False))
    assert "BOT PNL: PARTIAL / UNVERIFIED" in pnl
    assert "Unrealized: unavailable" in pnl
    assert "Realized: unavailable" in pnl
    assert "Total: unavailable" in pnl

    worker={
        "syncStatus":"STALE","manual_reconciliation":"FAILING",
        "real_positions_evaluated":10,"real_positions_total":10,
        "real_sell_protection":"ACTIVE",
    }
    lines="\\n".join(real_bot_menu._real_worker_scope_lines(worker,10))
    assert "REAL POSITIONS: 10/10 evaluated" in lines
    assert "wallet sync STALE" in lines
    assert "REAL CAPACITY: UNVERIFIED" in lines
    assert "REAL SELL: ACTIVE" in lines
    assert "REAL BUY: FAIL-CLOSED / UNVERIFIED" in lines


def test_telegram_reports_position_limit_only_with_fresh_verified_capacity():
    worker={
        "syncStatus":"FRESH","manual_reconciliation":"COMPLETE",
        "real_positions_evaluated":10,"real_positions_total":10,
        "real_sell_protection":"ACTIVE",
    }
    lines="\\n".join(real_bot_menu._real_worker_scope_lines(worker,10))
    assert "REAL CAPACITY: POSITION LIMIT" in lines
    assert "REAL BUY: POSITION LIMIT" in lines
    assert "REAL SELL: ACTIVE" in lines


def test_telegram_keeps_full_wallet_unverified_but_shows_bot_lower_bound():
    unpriced=["TKWF","IX","BINV","VLCP","IDM","VPA","AIR","JOINIT","NXS"]
    accounting={
        "bot_reconciliation_status":"COMPLETE",
        "wallet_value_method":"FULL_BALANCE_SELL_QUOTE",
        "wallet_value_sda":"333.7368240264691419102644262",
        "wallet_value_complete":False,
        "bot_portfolio_value_sda":"333.7368240264691419102644262",
        "bot_portfolio_value_complete":False,
        "bot_portfolio_value_lower_bound":True,
        "native_balance_sda":"247.4696",
        "validation":{"native_balance_verified":True},
        "wallet_valuation":{
            "valuation_method":"FULL_BALANCE_SELL_QUOTE",
            "total_assets_count":43,"balance_verified_count":36,"decimals_verified_count":43,
            "unpriced_assets":[{"token":token} for token in unpriced],
            "wallet_assets":[],
        },
    }
    health={"status":"COMPLETE","bot_reconciliation_status":"COMPLETE",
        "full_wallet_reconciliation_status":"INCOMPLETE"}
    lines=real_bot_menu._accounting_scope_lines(accounting,True,health)
    rendered="\\n".join(lines)
    assert "FULL WALLET: PARTIAL / UNVERIFIED" in rendered
    assert "FULL WALLET: ≥333.74 SDA" not in rendered
    assert "BOT PORTFOLIO: ≥333.74 SDA (partial lower bound)" in rendered
    assert "FULL WALLET reconciliation: INCOMPLETE" in rendered
    assert "Unpriced assets: TKWF, IX, BINV, VLCP, IDM, VPA, AIR, JOINIT, NXS" in rendered
