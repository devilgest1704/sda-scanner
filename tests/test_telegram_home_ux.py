"""Telegram UX cleanup: concise home, BUY Scanner, no automatic dashboard push, read-only navigation."""
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import api.hourly as hourly_api
import api.index as telegram_api
import engine_legacy
import real_bot_menu as rb
import real_bot_views as views
import real_accounting_health
import real_swing_sell_executor
import real_trader
import telegram_home

ROOT = Path(__file__).resolve().parents[1]
BOT_TOKEN = "0x" + "5" * 40
PINE = "0x" + "8" * 40


def _accounting():
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "blockchain_range": {"latest_block": 123},
        "wallet_value_method": "PINETSWAP_1_SDA_BUY_SIDE_SPOT_MARK",
        "wallet_value_sda": "122", "wallet_value_complete": True, "wallet_value_lower_bound": True,
        "bot_portfolio_value_sda": "122", "bot_portfolio_value_complete": True,
        "bot_portfolio_value_lower_bound": True,
        "validation": {"router_evidence_verified": True, "open_positions_valued": True, "native_balance_verified": True},
        "bot_reconciliation_status": "COMPLETE", "bot_unresolved_transactions": [],
        "native_balance_sda": "100",
        "wallet_valuation": {"wallet_assets": [
            {"contract": BOT_TOKEN, "token": "BOT", "category": "BOT", "quantity": "100",
             "balance_verified": True, "decimals_verified": True, "spot_mark_price_sda": "0.215",
             "spot_mark_value_sda": "21.5"},
            {"contract": "0xe4095a910209d7be03b55d02f40d4554b1666182", "token": "WSDA", "category": "WSDA", "quantity": "0.5",
             "balance_verified": True, "decimals_verified": True, "spot_mark_price_sda": "1",
             "spot_mark_value_sda": "0.5"}], "unpriced_assets": []},
        "realized_pnl_sda": "4.25",
        "buy_transactions": [{"tx": "0xbuy", "at": "2026-11-09T08:00:00Z", "symbol": "BOT", "contract": BOT_TOKEN,
                              "invested_sda": "20", "quantity": "100"}],
        "sell_transactions": [{"tx": "0xsell", "at": "2026-11-10T08:00:00Z", "symbol": "BOT", "contract": BOT_TOKEN,
                               "net_pnl_sda": "4.25", "proceeds_sda": "24.25", "cost_basis_sda": "20",
                               "quantity": "100", "buy_tx": ["0xbuy"]}],
        "open_positions": [{"token": BOT_TOKEN, "symbol": "BOT", "quantity": "100", "value_sda": "21.5",
                            "cost_basis_sda": "20", "open_pnl_sda": "1.5"}],
        "excluded_external_activity": {"unmatched_sells": [{"sell_tx": "0xpine", "token": "PINE"}],
                                       "unknown_basis_assets": [{"symbol": "PINE", "contract": PINE}]},
        "statistics": {"confirmed_buys_count": 1, "matched_sells_count": 1, "wins": 1, "losses": 0},
    }


@pytest.fixture
def real_data(monkeypatch):
    accounting = _accounting()
    runtime = {"positions": {BOT_TOKEN: {"source": "BOT", "remaining_quantity": "100000000000000000000"}},
               "trades": [{"action": "BUY", "tx": "0xbuy", "token": BOT_TOKEN}]}
    source = SimpleNamespace(load=lambda path, default: (
        accounting if path == "real_accounting_state.json" else
        runtime if path == "real_trade_state.json" else default))
    monkeypatch.setattr(rb, "_load_worker_status", lambda _d: {
        "enabled": True, "dry_run": False, "syncStatus": "FRESH",
        "lastSuccessfulWalletSync": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "real_max_open_positions": 10})
    monkeypatch.setattr(rb, "_status", lambda _w: "🟢 LIVE")
    health = {
        "schema_version": 1, "status": "COMPLETE",
        "snapshot_sha256": real_accounting_health.snapshot_digest(accounting),
        "snapshot_generated_at": accounting["generated_at"],
        "last_verified_generated_at": accounting["generated_at"],
        "last_verified_block": 123,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "bot_reconciliation_status": "COMPLETE",
        "full_wallet_reconciliation_status": "INCOMPLETE",
    }
    monkeypatch.setattr(rb, "_remote_json", lambda _d, _path: health)
    monkeypatch.setattr(views, "_accounting_is_current", lambda _d, _a: True)
    snapshot = {"native_sda": 100.0, "wallet_address": rb.BOT_WALLET_ADDRESS, "token_balances_loaded": True,
                "holdings": [{"address": BOT_TOKEN, "symbol": "BOT", "market_value_sda": "21.5"}],
                "tracked_expected_count": 1, "tracked_missing_contracts": [], "market_complete": True}
    monkeypatch.setattr(views, "_tracked_wallet_snapshot", lambda _a, _d=None: snapshot)
    data = views._build_dashboard_data(source)
    views.clear_cache()
    monkeypatch.setattr(views, "_build_dashboard_data", lambda _d: data)
    yield data
    views.clear_cache()


def _candidate(symbol, status, score, m15, flow, blocked=True, phase="WATCH"):
    return {"address": "0x" + symbol.lower().ljust(40, "0")[:40], "symbol": symbol, "status": status,
            "decision": {"pump_score": score, "m15": m15, "net_1h": flow, "real_buy_ready": False,
                         "pump_phase": phase, "m1h": 1.0, "volume_1h": 900, "trades_1h": 12, "buy_ratio": 1.4,
                         "data_age_sec": 30,
                         "real_buy_reason": "waiting for flow confirmation"}}


def _rows(*rows, age_seconds=30):
    result = telegram_home.ScannerRows(rows)
    result.updated_at = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
    return result


def _real(positions=8, max_positions=10, deployed=160.0, cap=300.0, next_buy=30.0, pending=0,
          held=(), paper_held=(), paper_full=False):
    return {"positions": positions, "reserved_positions": positions + pending,
            "max_positions": max_positions, "deployed": deployed, "cap": cap,
            "available": max(0.0, cap - deployed), "next_buy": next_buy, "pending": pending,
            "held": set(held), "paper_held": set(paper_held), "paper_full": paper_full,
            "admission_verified": True}


@pytest.fixture
def ui(monkeypatch, real_data):
    monkeypatch.delenv("CHAT_ID", raising=False)
    dashboard = telegram_api.dashboard
    original_load = dashboard.load
    now = datetime.now(timezone.utc).isoformat()
    states = {
        "whale_state.json": {"updated_at": now, "last_successful_whale_at": now,
                             "whale_source_health": "HEALTHY"},
        "market_source_state.json": {"source_health": "HEALTHY",
                                     "last_successful_market_at": now},
        "real_buy_signal_state.json": {
            "schema_version": 1, "updated_at": now, "market_data_status": "OK",
            "history": {}, "temporal_history": {}, "cooldowns": {}, "risk_circuit": {},
            "buy_ready": {
                ("0x" + "acv".ljust(40, "0")[:40]): {"ready": False, "reason": "waiting for flow confirmation"},
                ("0x" + "gmai".ljust(40, "0")[:40]): {"ready": False, "reason": "waiting for flow confirmation"},
            }, "consumed_signal_ids": [],
        },
    }
    monkeypatch.setattr(dashboard, "load", lambda path, default: (
        states[path] if path in states else original_load(path, default)))
    rows = _rows(_candidate("ACV", "WATCH", 89, 16.6, 1879), _candidate("GMAI", "WATCH", 65, 14.8, 4))
    monkeypatch.setattr(telegram_home, "scanner_candidates", lambda _d, signal_state=None: rows)
    monkeypatch.setattr(telegram_home, "real_capacity", lambda _d, portfolio_data=None: _real(positions=1) if portfolio_data and portfolio_data.get("accounting_current") else _real())
    events = []
    monkeypatch.setattr(dashboard, "api", lambda method, payload: events.append((method, payload)) or {"ok": True})
    monkeypatch.setattr(dashboard, "answer_callback", lambda *a, **k: events.append(("answer", a)))
    forbidden = Mock(side_effect=AssertionError("trading side effect from Telegram"))
    for name in ("send_transaction", "private_account", "quote_best_live_fee", "execute_buy",
                 "persist_real_intent_before_broadcast"):
        monkeypatch.setattr(real_trader, name, forbidden)
    monkeypatch.setattr(real_swing_sell_executor, "evaluate_position", forbidden)
    monkeypatch.setattr(real_swing_sell_executor, "reconcile_position", forbidden)
    return SimpleNamespace(dashboard=dashboard, events=events, forbidden=forbidden, counter=[100])


def press(ui, data):
    ui.counter[0] += 1
    ui.dashboard.handle_update({"update_id": ui.counter[0], "callback_query": {
        "id": f"cb{ui.counter[0]}", "data": data, "message": {"message_id": 1, "chat": {"id": 7}}}})
    edits = [payload for method, payload in ui.events if method == "editMessageText"]
    assert edits, f"no screen rendered for {data}"
    return edits[-1]


def callbacks(screen):
    return [button["callback_data"] for row in screen["reply_markup"]["inline_keyboard"] for button in row]


def labels(screen):
    return [button["text"] for row in screen["reply_markup"]["inline_keyboard"] for button in row]


def test_home_keeps_fresh_indicative_wallet_when_accounting_is_degraded(real_data, ui):
    real_data["accounting_current"] = True
    real_data["accounting_verified"] = True
    real_data["accounting_health_status"] = "DEGRADED"
    real_data["indicative_snapshot_current"] = True
    real_data["indicative_snapshot_verified"] = True
    real_data["indicative_full_wallet_value"] = 122.0
    real_data["indicative_full_wallet_complete"] = True
    real_data["indicative_native_sda"] = 100.0
    real_data["native_balance_verified"] = True

    text = telegram_home.home_text(ui.dashboard)
    assert "Portfolio: 122.0000 SDA" in text
    assert "Available SDA: 100.0000 SDA" in text
    assert "Accounting: 🟡 DEGRADED" in text
    assert "Valuation: 🟢 COMPLETE" in text


def test_dashboard_real_trading_portfolio_and_scanner_share_one_snapshot(ui, real_data, monkeypatch):
    real_data.update({
        "accounting_current": True, "accounting_verified": True,
        "real_positions_verified": True, "indicative_snapshot_current": True,
        "indicative_snapshot_verified": True, "indicative_full_wallet_value": 127.0, "indicative_full_wallet_complete": True,
        "indicative_bot_portfolio_value": 122.0, "indicative_bot_portfolio_complete": True,
        "indicative_native_sda": 100.0, "native_balance_verified": True,
        "indicative_wsda_sda": 0.5, "indicative_valuation_status": "COMPLETE",
    })
    real_data["positions"][0]["source"] = "BOT"
    real_data["positions"][0]["indicative_value_sda"] = 21.5
    monkeypatch.setattr(views, "_get_data", lambda _d, refresh=False, cache_only=False: real_data)
    monkeypatch.setattr(telegram_home, "real_capacity",
                        lambda _d, portfolio_data=None: _real(positions=1))
    
    home = telegram_home.home_text(ui.dashboard)
    real, _ = views.render_view(ui.dashboard, "main")
    portfolio, _ = views.render_view(ui.dashboard, "portfolio")
    portfolio_diagnostics, _ = views.render_view(ui.dashboard, "portfolio_diagnostics")
    scanner = telegram_home.buy_scanner_text(ui.dashboard)
    scanner_detail = telegram_home.buy_scanner_text(ui.dashboard, detail=True)

    for screen in (home, real):
        assert "Portfolio: 127.0000 SDA" in screen
        assert "Available SDA: 100.0000 SDA" in screen
        assert "Positions: 1/10 (verified)" in screen
        assert "BUY: 🟡 NO QUALIFYING SIGNAL" in screen
        assert "SELL: ⚪ UNVERIFIED" in screen
    assert "Full wallet: 127.0000 SDA" in portfolio
    assert "BOT portfolio: 122.0000 SDA" in portfolio
    assert "Native SDA: 100.0000 SDA" in portfolio
    assert "WSDA: 0.5000 SDA" in portfolio
    assert "BOT: 21.50 SDA" in portfolio
    assert "0x" not in portfolio and "PnL" not in portfolio
    assert "Valuation: COMPLETE" in portfolio_diagnostics
    assert "FULL WALLET reconciliation: INCOMPLETE" in portfolio_diagnostics
    assert "Indicative valuation: COMPLETE" in scanner_detail
    assert "PnL" not in portfolio_diagnostics
    assert "REAL BUY: 🟡 NO QUALIFYING SIGNAL" in scanner


def test_unverified_position_count_never_claims_position_limit(ui, real_data, monkeypatch):
    real_data["accounting_current"] = True
    real_data["accounting_verified"] = True
    real_data["real_positions_verified"] = False
    real_data["positions"] = [
        {"token": f"0x{i:040x}", "symbol": f"T{i}", "source": "BOT"}
        for i in range(10)
    ]
    monkeypatch.setattr(views, "_get_data", lambda _d, refresh=False, cache_only=False: real_data)
    monkeypatch.setattr(telegram_home, "real_capacity",
                        lambda _d, portfolio_data=None: {
                            **_real(positions=10), "positions_verified": False
                        })
    text = telegram_home.home_text(ui.dashboard)
    assert "Positions: UNVERIFIED" in text
    assert "BUY: ⚪ UNVERIFIED" in text
    assert "POSITION LIMIT" not in text


def test_partial_or_stale_valuation_is_never_labelled_complete(ui, real_data, monkeypatch):
    monkeypatch.setattr(views, "_get_data", lambda _d, refresh=False, cache_only=False: real_data)
    monkeypatch.setattr(telegram_home, "real_capacity",
                        lambda _d, portfolio_data=None: _real(positions=1))
    real_data["indicative_snapshot_current"] = True
    real_data["indicative_snapshot_verified"] = True
    real_data["indicative_full_wallet_complete"] = False
    partial = telegram_home.home_text(ui.dashboard)
    assert "Valuation: 🟡 PARTIAL" in partial
    real_data["indicative_snapshot_current"] = False
    real_data["indicative_snapshot_verified"] = True
    stale = telegram_home.home_text(ui.dashboard)
    assert "Portfolio: STALE · 122.0000 SDA (partial)" in stale
    assert "Available SDA: STALE · 100.0000 SDA" in stale
    assert "Valuation: 🟡 PARTIAL" in stale



def test_fresh_live_wallet_lower_bound_is_distinct_from_stale_bot_accounting(real_data,ui):
    real_data.update({
        "accounting_verified":True,"accounting_current":False,
        "accounting_health_status":"DEGRADED",
        "live_wallet_lower_bound":True,"live_wallet_complete":False,
        "live_wallet_value":502.01,"live_wallet_native_sda":247.50,
        "live_wallet_wsda":0.84,"live_wallet_unpriced_tokens":["SRG","JOINIT"],
        "indicative_snapshot_verified":True,"indicative_snapshot_current":False,
        "indicative_full_wallet_value":351.30,"indicative_full_wallet_complete":False,
        "indicative_full_wallet_lower_bound":True,"indicative_native_sda":244.10,
    })
    model=telegram_home.presentation_model(ui.dashboard,data=real_data)
    rendered=telegram_home.real_trading_text(model)
    assert "Portfolio: LIVE · ≥502.0100 SDA (partial)" in rendered
    assert "Available SDA: LIVE · 247.5000 SDA" in rendered
    assert "Accounting: 🟡 DEGRADED" in rendered
    assert "Valuation: 🟡 PARTIAL" in rendered
    assert "BUY: 🟢 READY" not in rendered
    diagnostics=telegram_home.portfolio_diagnostics_text(model)
    assert "Live wallet lower bound: ≥502.0100 SDA (2 unpriced)" in diagnostics
    assert "Last verified wallet: STALE · ≥351.3000 SDA" in diagnostics


def test_portfolio_diagnostics_separates_holding_categories(real_data,ui):
    real_data.update({
        "indicative_snapshot_verified":True,"indicative_snapshot_current":True,
        "indicative_bot_portfolio_complete":True,"indicative_bot_token_value":260.0,
        "indicative_manual_holdings_value":2.5,"indicative_manual_holdings_complete":True,
        "indicative_external_holdings_value":5.4,"indicative_external_holdings_complete":False,
        "indicative_dust_holdings_value":0.0001,"indicative_dust_holdings_complete":True,
        "indicative_unclassified_holdings_value":0.0,"indicative_unclassified_unpriced_assets":[],
    })
    model=telegram_home.presentation_model(ui.dashboard,data=real_data)
    diagnostics=telegram_home.portfolio_diagnostics_text(model)
    assert "BOT token holdings (excl. native/WSDA): 260.0000 SDA" in diagnostics
    assert "Manual holdings: 2.5000 SDA" in diagnostics
    assert "External holdings: ≥5.4000 SDA (partial)" in diagnostics
    assert "Dust: 0.0001 SDA" in diagnostics


def test_stale_accounting_keeps_last_verified_values_and_independent_sell_cycle(ui, real_data):
    now = datetime.now(timezone.utc).isoformat()
    worker = {
        "enabled": True, "dry_run": False, "accounting_sync_health_version": 1,
        "worker_code_approval": "APPROVED", "code_integrity": "OK", "code_drift": [],
        "worker_code_sha": "a" * 40, "worker_head_sha": "b" * 40,
        "worker_pinned_fingerprint": "c" * 64, "worker_run_id": "123",
        "lastWorkerHeartbeat": now, "last_real_sell_evaluation_at": now,
        "real_sell_protection": "ACTIVE", "real_positions_evaluated": 10,
        "real_positions_total": 10, "syncStatus": "STALE",
    }
    real_data.update({
        "worker": worker, "real_sell_status": "ACTIVE",
        "accounting_current": False, "accounting_verified": True,
        "accounting_health_status": "DEGRADED", "real_positions_verified": False,
        "indicative_snapshot_verified": True, "indicative_snapshot_current": False,
        "indicative_full_wallet_value": 122.0, "indicative_full_wallet_complete": False,
        "indicative_full_wallet_lower_bound": True,
        "indicative_bot_portfolio_value": 120.0, "indicative_bot_portfolio_complete": False,
        "indicative_bot_portfolio_lower_bound": True,
        "indicative_native_sda": 100.0, "indicative_wsda_sda": 0.5, "native_balance_verified": True,
        "indicative_value_method": "PINETSWAP_1_SDA_BUY_SIDE_SPOT_MARK",
        "wallet_executable_sell_value_sda": 110.0, "wallet_executable_sell_value_complete": False,
        "wallet_executable_sell_value_lower_bound": True,
        "bot_executable_sell_value_sda": 100.0, "bot_executable_sell_value_complete": False,
        "bot_executable_sell_value_lower_bound": True,
        "realized_pnl":157.0,"realized_pnl_stale":True,"pnl_stale":True,"open_pnl":None,
    })
    model = telegram_home.presentation_model(ui.dashboard, data=real_data)
    rendered = telegram_home.real_trading_text(model)
    assert "Portfolio: STALE · 122.0000 SDA (partial)" in rendered
    assert "Available SDA: STALE · 100.0000 SDA" in rendered
    assert "Positions: 10/10 evaluated" in rendered
    assert "Accounting: 🟡 DEGRADED" in rendered
    assert "Valuation: 🟡 PARTIAL" in rendered
    assert "SELL: 🟢 ACTIVE" in rendered
    assert "BUY: 🟢 READY" not in rendered
    portfolio = telegram_home.portfolio_text(model)
    assert "Full wallet: STALE · ≥122.0000 SDA (partial)" in portfolio
    assert "BOT portfolio: STALE · ≥120.0000 SDA (partial)" in portfolio
    assert "Native SDA: STALE · 100.0000 SDA" in portfolio
    diagnostics = telegram_home.portfolio_diagnostics_text(model)
    assert "Snapshot verified: YES" in diagnostics
    assert "Snapshot current: NO" in diagnostics
    assert "FULL WALLET executable SELL: STALE · ≥110.0000 SDA (partial)" in diagnostics
    assert "BOT executable SELL: STALE · ≥100.0000 SDA (partial)" in diagnostics
    assert "Realized PnL: STALE · +157.00 SDA" in diagnostics
    assert "Unrealized PnL: UNVERIFIED" in diagnostics


def test_staged_capacity_values_render_consistently_across_telegram_views():
    real = _real(positions=10, max_positions=15, deployed=280.0, cap=450.0, next_buy=30.0)
    real["deployed_open"] = 280.0
    real["pending_capital"] = 0.0
    data = {
        "source": "authoritative", "max_positions": 15, "real_positions_verified": True,
        "positions": [{"source": "BOT", "symbol": f"T{i}", "indicative_value_sda": 30.0}
                      for i in range(10)],
        "indicative_full_wallet_value": 505.0, "indicative_full_wallet_complete": True,
        "indicative_native_sda": 100.0, "native_balance_verified": True,
        "indicative_snapshot_current": True, "indicative_bot_portfolio_value": 400.0,
        "indicative_bot_portfolio_complete": True, "indicative_wsda_sda": 0.8,
        "real_sell_status": "ACTIVE",
    }
    model = {
        "data": data, "real": real, "rows": [], "positions_label": "10/15 (verified)",
        "buy_status": "UNVERIFIED", "valuation_status": "COMPLETE",
        "accounting_status": "VERIFIED", "diagnostics": {"market_source": "HEALTHY"},
    }
    expected = ("REAL capital: 280 SDA / 450 SDA", "Pending BUY reserve: 0 SDA",
                "Available capital: 170 SDA", "Next BUY: 30 SDA")
    main = telegram_home.real_trading_text(model)
    assert "Positions: 10/15 (verified)" in main
    assert "REAL capital:" not in main and "Pending BUY reserve:" not in main
    for rendered in (telegram_home.portfolio_text(model), telegram_home.buy_scanner_text_from_model(model)):
        for line in expected:
            assert line in rendered
        assert "10/15" in rendered


def test_capacity_values_are_unverified_when_wallet_admission_is_degraded():
    real = _real(positions=10, max_positions=15, deployed=280.0, cap=450.0, next_buy=30.0)
    real["admission_verified"] = False
    lines = telegram_home._capacity_display_lines(real)
    assert lines == [
        "REAL capital: UNVERIFIED",
        "Pending BUY reserve: UNVERIFIED",
        "Available capital: UNVERIFIED",
        "Next BUY: 30 SDA",
    ]


def test_automatic_dashboard_push_disabled(monkeypatch):
    text = (ROOT / ".github/workflows/telegram_hourly.yml").read_text(encoding="utf-8")
    triggers = text.split("\npermissions:", 1)[0]
    assert "schedule:" not in triggers and "cron:" not in triggers
    assert '"$REPORT_REASON" = "Cronjob hourly"' in text and "skip=true" in text
    monkeypatch.setattr("urllib.request.urlopen", Mock(side_effect=AssertionError("dispatch attempted")))
    for app in (telegram_api.app, hourly_api.app):
        response = TestClient(app).get("/api/hourly")
        assert response.status_code == 200
        assert "disabled" in response.text


def test_interactive_home_is_concise(ui):
    screen = press(ui, "MAIN")
    text = screen["text"]
    assert text.startswith("🤖 SDA REAL TRADING")
    for expected in ("Portfolio: 122.0000 SDA", "Available SDA: 100.0000 SDA",
                     "Positions: 1/10 (verified)", "Accounting: 🟢 VERIFIED",
                     "Valuation: 🟢 COMPLETE", "BUY: 🟡 NO QUALIFYING SIGNAL",
                     "SELL: ⚪ UNVERIFIED", "Market: 🟢 HEALTHY"):
        assert expected in text
    for removed in ("FULL WALLET", "BOT PORTFOLIO", "BOT PnL", "REAL BUY SCANNER",
                    "BUY-ready", "WATCH", "Unrealized", "Realized",
                    "PINE", "ACV", "blocked:"):
        assert removed not in text
    assert callbacks(screen) == [
        "REAL_BOT", "BUY_SCANNER", "REAL_BOT_PNL", "PAPER", "OPTIMIZER",
        "HOME_COMPACT_REFRESH", "MAIN",
    ]
    assert "🧪 PAPER" in labels(screen)
    assert not any("Debug" in label or "Real Wallet" in label for label in labels(screen))
    assert "DEBUG" not in callbacks(screen) and "REAL" not in callbacks(screen)


def test_webhook_main_renders_home(ui):
    response = TestClient(telegram_api.app).post("/api/telegram", json={"update_id": 1, "callback_query": {
        "id": "cb", "data": "MAIN", "message": {"message_id": 1, "chat": {"id": 7}}}})
    assert response.status_code == 200
    edits = [p for m, p in ui.events if m == "editMessageText"]
    assert edits[-1]["text"].startswith("🤖 SDA REAL TRADING")


def test_real_trading_menu_and_all_submenus_with_back(ui):
    real = press(ui, "REAL_BOT")
    assert real["text"].startswith("🤖 REAL TRADING")
    assert callbacks(real) == ["REAL_BOT_PORTFOLIO", "REAL_BOT_SELL_V2", "REAL_BOT_BUY", "REAL_BOT_SELL",
                               "REAL_BOT_STATS", "REAL_BOT_PNL", "REAL_BOT_REFRESH", "MAIN"]
    checks = {"REAL_BOT_PORTFOLIO": "📊 REAL PORTFOLIO",
              "REAL_BOT_PORTFOLIO_DIAGNOSTICS": "🔎 PORTFOLIO VALUATION DIAGNOSTICS",
              "REAL_BOT_BUY": "🟢 CONFIRMED REAL BUY HISTORY",
              "REAL_BOT_SELL": "🔴 MATCHED REAL SELL HISTORY", "REAL_BOT_STATS": "📈 REAL STATISTICS",
              "REAL_BOT_PNL": "📈 REAL PNL", "REAL_BOT_PNL_DAILY": "📅 DAILY PNL",
              "REAL_BOT_PNL_WEEKLY": "📆 WEEKLY PNL", "REAL_BOT_PNL_MONTHLY": "🗓 MONTHLY PNL"}
    for callback, title in checks.items():
        screen = press(ui, callback)
        assert screen["text"].startswith(title), callback
        assert "REAL_BOT_BACK" in callbacks(screen) or "REAL_BOT_PNL" in callbacks(screen)
        back = press(ui, "REAL_BOT_BACK")
        assert back["text"].startswith("🤖 REAL TRADING")
    assert press(ui, "MAIN")["text"].startswith("🤖 SDA REAL TRADING")


def test_sell_v2_view_is_read_only(ui, monkeypatch):
    monkeypatch.setattr(views, "_sell_v2_text", lambda _d: "🎯 SELL V2 • READ ONLY\n\nBOT HOLD")
    screen = press(ui, "REAL_BOT_SELL_V2")
    assert screen["text"].startswith("🎯 SELL V2")
    assert "REAL_BOT_BACK" in callbacks(screen)


def test_portfolio_shows_only_bot_positions(ui):
    press(ui, "REAL_BOT")
    text = press(ui, "REAL_BOT_PORTFOLIO")["text"]
    assert "BOT" in text and "PINE" not in text
    assert "POSITION ACTION" not in text


def test_buy_scanner_short_list_detail_and_back(ui):
    screen = press(ui, "BUY_SCANNER")
    text = screen["text"]
    assert text.startswith("🔥 REAL BUY SCANNER")
    assert "BUY-ready: 0" in text and "WATCH: 2" in text
    for expected in ("Market: 🟢 HEALTHY", "BUY-ready: 0 | WATCH: 2",
                     "REAL BUY: 🟡 NO QUALIFYING SIGNAL", "REAL capital: 160 SDA / 300 SDA", "Pending BUY reserve: 0 SDA", "Available capital: 140 SDA",
                     "Next BUY: 30 SDA", "Top WATCH candidates"):
        assert expected in text
    assert "1. ACV — 89/100" in text and "2. GMAI — 65/100" in text
    assert "15m" not in text and "Flow" not in text
    assert "waiting for flow confirmation" not in text and "REAL: READY" not in text
    assert callbacks(screen) == ["BUY_SCANNER_DETAIL", "BUY_SCANNER", "MAIN"]
    detail = press(ui, "BUY_SCANNER_DETAIL")
    assert detail["text"].startswith("🔍 REAL BUY SCANNER • DETAIL")
    assert "waiting for flow confirmation" in detail["text"]
    assert "MAIN" in callbacks(detail)
    assert press(ui, "MAIN")["text"].startswith("🤖 SDA REAL TRADING")


def test_refresh_rerenders_home_without_report_dispatch(ui, monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", Mock(side_effect=AssertionError("hourly report dispatched")))
    screen = press(ui, "REFRESH")
    assert screen["text"].startswith("🤖 SDA REAL TRADING")
    assert "Hourly Report" not in screen["text"]
    assert press(ui, "REAL_BOT_REFRESH")["text"].startswith("🤖 REAL TRADING")


def test_legacy_callbacks_from_old_messages_do_not_break(ui):
    assert press(ui, "REAL")["text"].startswith("🤖 REAL TRADING")
    debug = press(ui, "DEBUG")
    assert "MAIN" in callbacks(debug)


def test_navigation_never_triggers_trading(ui):
    for data in ("MAIN", "REAL_BOT", "REAL_BOT_PORTFOLIO", "REAL_BOT_BUY", "REAL_BOT_SELL", "REAL_BOT_STATS",
                 "REAL_BOT_PNL", "REAL_BOT_PNL_DAILY", "BUY_SCANNER", "BUY_SCANNER_DETAIL", "REFRESH",
                 "REAL_BOT_REFRESH", "REAL_BOT_BACK"):
        press(ui, data)
    ui.forbidden.assert_not_called()


def test_legacy_renderer_kept_for_debugging():
    assert callable(telegram_api.dashboard.legacy_main_dashboard)
    assert callable(telegram_api.dashboard.market_debug_report)


def test_real_and_error_alert_paths_are_not_disabled(monkeypatch):
    posts = []
    monkeypatch.setattr(engine_legacy, "TELEGRAM_TOKEN", "token")
    monkeypatch.setattr(engine_legacy, "CHAT_ID", "7")
    monkeypatch.setattr(engine_legacy.requests, "post", lambda url, json=None, timeout=None: posts.append(json))
    engine_legacy.send("PAPER TRADING ENGINE ERROR")
    assert posts == [{"chat_id": "7", "text": "PAPER TRADING ENGINE ERROR"}]
    whale = (ROOT / "whale_scanner.py").read_text(encoding="utf-8")
    assert "WHALE SCANNER ERROR" in whale and "sendMessage" in whale
    scanner_workflow = (ROOT / ".github/workflows/scanner_v18.yml").read_text(encoding="utf-8")
    assert "TELEGRAM_TOKEN: ${{ secrets.TELEGRAM_TOKEN }}" in scanner_workflow
