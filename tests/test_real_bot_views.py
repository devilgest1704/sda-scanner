from types import SimpleNamespace
from decimal import Decimal
from datetime import datetime, timezone, timedelta

import pytest
import requests

import real_bot_menu as rb
import real_accounting_health
import real_bot_views as views
import real_wallet_market_fix
import position_action_v20


POSITION_ROWS = [
    ("XEN", 18.85563804280111, -1.225334957200023622),
    ("DBN", 20.358743854622848, 0.293084854621928774),
    ("DBI", 19.806287205950127, -0.256858294050757037),
    ("IDM", 19.07769086437782, -0.988455135623106044),
    ("PCH", 20.419310183332747, 0.419144790831159232),
    ("FREEt", 20.026326148366508, 0.026160769614920364),
    ("SGWA", 20.453709912231375, 0.453380354731375),
    ("VLCP", 17.215845328477638, -2.784667449172362),
    ("BZST", 19.915700680587005, -0.150873319413927036),
]
SELL_ROWS = [
    ("SDS", -1.389311804706278277),
    ("GLNs", -0.207068953724308303),
    ("DMCS", -0.418518220341676338),
    ("HLMR", -0.160258308835173758),
    ("FBAY", 0.074889385407531477),
    ("HLMR", 4.190738484673996154),
    ("RIDEX", -1.295448529017973710),
    ("FBAY", -0.240310312406703862),
    ("JSFT", 18.018624866103863595),
    ("JSFT", 4.699070555885755263),
    ("RIDEX", -0.369607395991292282),
    ("JSFT", 0.099437438156996876),
    ("HAQ", 9.890209305792412365),
    ("GLNs", -0.331355454339035573),
]


def _accounting_state():
    positions = []
    for i, (symbol, value, pnl) in enumerate(POSITION_ROWS):
        cost = value - pnl
        positions.append({
            "token": "0x" + f"{i+1:040x}",
            "symbol": symbol,
            "quantity": "100",
            "value_sda": str(value),
            "cost_basis_sda": str(cost),
            "open_pnl_sda": str(pnl),
            "pnl_pct": str(pnl / cost * 100),
            "buy_tx": f"buy-{symbol}",
            "at": "2026-11-08T10:00:00Z",
        })
    buys = [{
        "tx": f"buy-{i}",
        "at": f"2026-11-{(i % 9)+1:02d}T10:00:00Z",
        "symbol": ["XEN", "DBN", "DBI", "IDM", "PCH", "FREEt", "SGWA", "VLCP", "BZST"][i % 9],
        "contract": "0x" + f"{i+1:040x}",
        "quantity": "100",
        "invested_sda": "20" if i else "36.5906",
    } for i in range(21)]
    sells = [{
        "tx": f"sell-{i}",
        "at": f"2026-11-{(i % 9)+1:02d}T12:00:00Z",
        "symbol": symbol,
        "net_pnl_sda": str(pnl),
        "proceeds_sda": str(20 + pnl),
        "cost_basis_sda": "20",
        "quantity": "100",
    } for i, (symbol, pnl) in enumerate(SELL_ROWS)]
    generated=datetime.now(timezone.utc).isoformat()
    wallet_assets=[{
        "contract":p["token"],"token":p["symbol"],"quantity":"100","decimals":18,
        "category":"BOT","valuation_status":"VERIFIED","balance_verified":True,
        "decimals_verified":True,"value_sda":p["value_sda"],
        "bot_owned_quantity":"100","bot_owned_value_sda":p["value_sda"],
        "spot_mark_price_sda":str(Decimal(p["value_sda"])/Decimal("100")),
        "spot_mark_value_sda":p["value_sda"],"spot_mark_timestamp":generated,
        "spot_mark_source":"TEST VERIFIED SPOT MARK",
        "executable_sell_value_sda":p["value_sda"],"executable_sell_quote_status":"VERIFIED",
    } for p in positions]
    wallet_assets.append({
        "contract":views._WSDA,"token":"WSDA","quantity":"0.8423","decimals":18,
        "category":"WSDA","valuation_status":"VERIFIED","balance_verified":True,
        "decimals_verified":True,"value_sda":"0.8423","spot_mark_price_sda":"1",
        "spot_mark_value_sda":"0.8423","spot_mark_timestamp":generated,
        "spot_mark_source":"WSDA 1:1 SDA cash-equivalent",
        "executable_sell_value_sda":"0.8423","executable_sell_quote_status":"VERIFIED",
    })
    bot_portfolio_value=(Decimal("120.499217823303884285")+Decimal("0.8423")
        +sum((Decimal(p["value_sda"]) for p in positions),Decimal(0)))
    external_value=Decimal("351.3082603369996777960878570")-bot_portfolio_value
    wallet_assets.append({
        "contract":"0x"+"c"*40,"token":"EXTMARK","quantity":"1","decimals":18,
        "category":"EXTERNAL","valuation_status":"VERIFIED","balance_verified":True,
        "decimals_verified":True,"value_sda":str(external_value),
        "spot_mark_price_sda":str(external_value),"spot_mark_value_sda":str(external_value),
        "spot_mark_timestamp":generated,"spot_mark_source":"TEST VERIFIED SPOT MARK",
        "executable_sell_value_sda":str(external_value),"executable_sell_quote_status":"VERIFIED",
    })
    for symbol,contract in (("JOINIT","0x"+"a"*40),("NXS","0x"+"b"*40)):
        wallet_assets.append({
            "contract":contract,"token":symbol,"quantity":"1","decimals":18,
            "category":"EXTERNAL","valuation_status":"UNAVAILABLE","balance_verified":True,
            "decimals_verified":True,"value_sda":None,"spot_mark_price_sda":None,
            "spot_mark_value_sda":None,"spot_mark_timestamp":None,
            "executable_sell_value_sda":None,"executable_sell_quote_status":"UNAVAILABLE",
        })
    return {
        "schema_version": 1,
        "generated_at": generated,
        "blockchain_range": {"latest_block": 12345},
        "wallet_value_method":"PINETSWAP_1_SDA_BUY_SIDE_SPOT_MARK",
        "validation": {"router_evidence_verified": True, "open_positions_valued": True,
                       "all_pagination_exhausted": True,"cash_reconciliation_zero": True,
                       "native_balance_verified": True,"wallet_balances_verified": True,
                       "unmatched_sell_count": 0,"ledger_loaded": True},
        "bot_reconciliation_status": "COMPLETE",
        "bot_unresolved_transactions": [],
        "wallet_value_sda": "351.3082603369996777960878570",
        "wallet_value_complete": False,
        "wallet_value_lower_bound": True,
        "bot_portfolio_value_sda":str(bot_portfolio_value),
        "bot_portfolio_value_complete":True,
        "bot_portfolio_value_lower_bound":True,
        "native_balance_sda": "120.499217823303884285",
        "residual_wsda_sda": "0.8423",
        "wallet_valuation": {
            "valuation_method":"PINETSWAP_1_SDA_BUY_SIDE_SPOT_MARK",
            "valued_assets_count": 31,
            "total_assets_count": 32,
            "wallet_assets":wallet_assets,
            "unpriced_assets": [
                {"token": "JOINIT", "contract": "0x" + "a" * 40, "quantity": "1","valuation_status":"UNAVAILABLE"},
                {"token": "NXS", "contract": "0x" + "b" * 40, "quantity": "1","valuation_status":"UNAVAILABLE"},
            ],
        },
        "realized_pnl_sda": "32.56109105665811362536319366",
        "bot_realized_pnl_sda": "32.56109105665811362536319366",
        "open_pnl_sda": "-4.214418385660792369",
        "total_pnl_sda": "28.34667267099732125636319366",
        "open_positions": positions,
        "buy_transactions": buys,
        "sell_transactions": sells,
        "statistics": {
            "open_positions_count": 9,
            "confirmed_buys_count": 21,
            "matched_sells_count": 14,
            "wins": 6,
            "losses": 8,
            "win_rate_pct": "42.857142857142854",
            "average_trade_sda": "2.3257922183327224",
            "average_win_sda": "6.1621616726700926",
            "average_loss_sda": "-0.5514848724203053",
            "best_trade": {"symbol": "JSFT", "net_pnl_sda": "18.018624866103863595"},
            "worst_trade": {"symbol": "SDS", "net_pnl_sda": "-1.389311804706278277"},
        },
        "excluded_external_activity": {
            "unmatched_sells": [{"token": "PINE", "sell_tx": "0xexternal"}],
            "unknown_basis_assets": [{"symbol": "PINE"}, {"symbol": "JOINIT"}],
        },
    }


@pytest.fixture(autouse=True)
def isolated_views(monkeypatch):
    def unexpected_http(_session, method, url, **kwargs):
        pytest.fail(f"unexpected HTTP {method} in REAL view unit test")

    monkeypatch.setattr(requests.Session, "request", unexpected_http)
    monkeypatch.setattr(rb, "_remote_json", lambda _dashboard, _path: {})
    monkeypatch.setattr(views, "_fetch_wallet_snapshot", lambda: {
        "native_sda": None, "holdings": [], "token_balances_loaded": False,
        "token_balance_parse_errors": 0, "errors": ["test snapshot unavailable"]})
    views.clear_cache()
    yield
    views.clear_cache()


@pytest.fixture
def portfolio_dashboard(monkeypatch):
    state = _accounting_state()
    runtime = {
        "sell_strategy_version":"swing_v2","sell_strategy_migration_complete":True,
        "positions": {p["token"]: {"source": "BOT","remaining_quantity":str(100*10**18)}
                       for p in state["open_positions"]},
        "trades": [{"action": "BUY", "tx": p["buy_tx"], "token": p["token"]}
                   for p in state["open_positions"]],
    }
    dashboard = SimpleNamespace(load=lambda path, default: (
        state if path == "real_accounting_state.json" else
        runtime if path == "real_trade_state.json" else default))
    health={"schema_version":1,"status":"COMPLETE","updated_at":state["generated_at"],
        "snapshot_generated_at":state["generated_at"],
        "last_verified_generated_at":state["generated_at"],
        "last_verified_block":state["blockchain_range"]["latest_block"],
        "bot_reconciliation_status":"COMPLETE","latest_rebuild_status":"COMPLETE","latest_rebuild_unresolved_transactions":0,
        "snapshot_sha256":real_accounting_health.snapshot_digest(state),
"full_wallet_reconciliation_status":"INCOMPLETE",
        "wallet_value_complete":False}
    monkeypatch.setattr(rb,"_remote_json",lambda _d,_path:health)
    fresh_stamp = datetime.now(timezone.utc).isoformat()
    worker_status = {"enabled": True, "dry_run": False, "syncStatus": "FRESH",
                     "accounting_sync_health_version": 1, "worker_code_approval": "APPROVED",
                     "code_integrity": "OK", "worker_code_sha": "a" * 40, "worker_head_sha": "a" * 40,
                     "lastSuccessfulWalletSync": fresh_stamp,
                     "lastBlockchainSnapshotGeneratedAt": state["generated_at"],
                     "lastBlockchainSnapshotSha256": real_accounting_health.snapshot_digest(state),
                     "lastBlockchainSnapshotBlock": state["blockchain_range"]["latest_block"],
                     "last_real_sell_evaluation_at": fresh_stamp,
                     "lastWorkerHeartbeat": fresh_stamp,
                     "real_sell_protection": "ACTIVE",
                     "real_positions_evaluated": len(state["open_positions"]),
                     "real_positions_total": len(state["open_positions"])}
    monkeypatch.setattr(rb, "_load_worker_status", lambda _d: dict(worker_status))
    monkeypatch.setattr(rb, "_status", lambda _w: "🟢 LIVE")
    tracked_snapshot = {
        "native_sda": 120.499217823303884285,
        "wallet_address": rb.BOT_WALLET_ADDRESS,
        "token_balances_loaded": True,
        "holdings": [
            {"address": p["token"], "symbol": p["symbol"], "market_value_sda": p["value_sda"]}
            for p in state["open_positions"]
        ],
        "tracked_expected_count": len(state["open_positions"]),
        "tracked_missing_contracts": [],
        "market_complete": True,
    }
    monkeypatch.setattr(views, "_tracked_wallet_snapshot", lambda _accounting, _dashboard=None: tracked_snapshot)
    return dashboard


def test_approved_worker_fixture_is_fresh_and_sell_cycle_complete(portfolio_dashboard):
    worker=rb._load_worker_status(portfolio_dashboard)
    assert real_accounting_health.worker_ready(worker,datetime.now(timezone.utc),max_age=900)
    assert views._worker_timestamp_fresh(worker["last_real_sell_evaluation_at"],views.SELL_HEALTH_MAX_AGE_SECONDS)
    assert worker["real_positions_evaluated"] == worker["real_positions_total"] == 9
    assert worker["real_sell_protection"] == "ACTIVE"


@pytest.fixture
def built_data(portfolio_dashboard):
    return views._use_last_verified_values(views._build_dashboard_data(portfolio_dashboard))


def test_accounting_sync_health_fixture_is_current(portfolio_dashboard):
    state=portfolio_dashboard.load("real_accounting_state.json",{})
    ok,reason=real_accounting_health.sync_health(
        state,rb._remote_json(portfolio_dashboard,"real_accounting_sync_health.json"),
        datetime.now(timezone.utc),20*60)
    assert ok, reason
    assert views._accounting_is_current(portfolio_dashboard,state) is True


def test_last_verified_snapshot_identity_is_hash_and_block_bound(portfolio_dashboard):
    state=portfolio_dashboard.load("real_accounting_state.json",{})
    health={"schema_version":1,"status":"COMPLETE","updated_at":state["generated_at"],
        "snapshot_generated_at":state["generated_at"],
        "last_verified_generated_at":state["generated_at"],
        "last_verified_block":state["blockchain_range"]["latest_block"],
        "bot_reconciliation_status":"COMPLETE",
        "snapshot_sha256":real_accounting_health.snapshot_digest(state)}
    assert views._indicative_snapshot_verified(state,health) is True
    assert views._indicative_snapshot_is_current(state,health) is True


def test_indicative_market_marks_do_not_replace_executable_sell_values(portfolio_dashboard, monkeypatch):
    state=portfolio_dashboard.load("real_accounting_state.json",{})
    first=state["open_positions"][0]
    first["value_sda"]=None
    first["open_pnl_sda"]=None
    first_asset=state["wallet_valuation"]["wallet_assets"][0]
    first_asset["value_sda"]=None
    first_asset["valuation_status"]="UNAVAILABLE"
    health={"schema_version":1,"status":"COMPLETE","updated_at":state["generated_at"],
        "snapshot_generated_at":state["generated_at"],
        "last_verified_generated_at":state["generated_at"],
        "last_verified_block":state["blockchain_range"]["latest_block"],
        "bot_reconciliation_status":"COMPLETE",
        "snapshot_sha256":real_accounting_health.snapshot_digest(state),
"full_wallet_reconciliation_status":"INCOMPLETE",
        "wallet_value_complete":False}
    monkeypatch.setattr(rb,"_remote_json",lambda _d,_path:health)
    holdings=[]
    for position in state["open_positions"]:
        market_value=position.get("value_sda") or "25.0"
        holdings.append({"address":position["token"],"symbol":position["symbol"],
            "amount":"100","market_value_sda":market_value,
            "price_sda":str(float(market_value)/100),"price_stale":False,
            "price_source":"PinetSwap 1 SDA BUY-side reference quote",
            "price_timestamp":state["generated_at"],"price_age_seconds":0})
    snapshot={"native_sda":120.499217823303884285,"wallet_address":rb.BOT_WALLET_ADDRESS,
        "token_balances_loaded":True,"holdings":holdings,
        "tracked_expected_count":len(holdings),"tracked_missing_contracts":[],
        "market_complete":True,"market_price_method":"fresh BUY-side reference marks"}
    monkeypatch.setattr(views,"_tracked_wallet_snapshot",lambda _accounting,_dashboard=None:snapshot)

    data=views._use_last_verified_values(views._build_dashboard_data(portfolio_dashboard))
    first_row=next(p for p in data["positions"] if p["token"]==first["token"])
    assert data["indicative_snapshot_verified"] is True
    assert data["indicative_bot_positions_total_count"] == 9
    assert data["indicative_bot_positions_valued_count"] == 9, data.get("portfolio_unpriced_assets")
    assert data["portfolio_unpriced_assets"] == []
    assert first_row["value_sda"] is None
    assert first_row["pnl_sda"] is None
    assert first_row["mark_value_sda"] == 25.0
    assert first_row["mark_pnl_sda"] == pytest.approx(25.0-float(first["cost_basis_sda"]))
    assert data["portfolio_complete"] is True
    assert data["portfolio_mark_complete"] is True
    assert data["portfolio_mark_value"] is not None
    assert data["open_pnl"] is None
    assert data["open_pnl_mark"] is not None
    assert "BOT PORTFOLIO:" in views._main_text(data)
    portfolio_text=views._portfolio_text(data)
    assert "indicative mark only; SELL quote unavailable" in portfolio_text
    assert "BOT executable SELL valuation" in portfolio_text


def test_cached_telegram_values_are_unverified_when_sync_degrades(portfolio_dashboard, monkeypatch):
    state = portfolio_dashboard.load("real_accounting_state.json", {})
    state["generated_at"] = datetime.now(timezone.utc).isoformat()
    state["validation"] = {"router_evidence_verified": True, "open_positions_valued": True}
    health = {"schema_version": 1, "status": "COMPLETE", "updated_at": state["generated_at"],
              "snapshot_generated_at": state["generated_at"],
              "last_verified_generated_at": state["generated_at"],
              "last_verified_block": state["blockchain_range"]["latest_block"],
        "bot_reconciliation_status":"COMPLETE",
              "snapshot_sha256": real_accounting_health.snapshot_digest(state),
              "full_wallet_reconciliation_status":"INCOMPLETE"}
    monkeypatch.setattr(rb, "_remote_json", lambda _dashboard, _path: health)
    text, _ = views.render_view(portfolio_dashboard, "main", refresh=True)
    assert "Accounting: 🟢 VERIFIED" in text
    assert "Valuation: ⚪ UNVERIFIED" in text
    assert "Portfolio: PARTIAL / UNVERIFIED" in text
    health["status"] = "DEGRADED"
    health["bot_reconciliation_status"] = "INCOMPLETE"
    text, _ = views.render_view(portfolio_dashboard, "main", cache_only=True)
    assert "Accounting: 🟡 DEGRADED" in text
    assert "Portfolio: PARTIAL / UNVERIFIED" in text
    assert "Valuation: ⚪ UNVERIFIED" in text
    assert "Unrealized" not in text and "Realized" not in text
    assert "BOT PORTFOLIO MARK" not in text
    assert "FULL WALLET reconciliation" not in text
    assert "REAL capacity:" not in text
    assert "Positions: 9/10" in text


def test_live_full_wallet_remains_visible_when_bot_accounting_is_stale(portfolio_dashboard, monkeypatch):
    state=portfolio_dashboard.load("real_accounting_state.json",{})
    state["generated_at"]=(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()
    health={"schema_version":1,"status":"DEGRADED",
        "updated_at":state["generated_at"],
        "snapshot_generated_at":state["generated_at"],
        "last_verified_generated_at":state["generated_at"],
        "last_verified_block":state["blockchain_range"]["latest_block"],
        "bot_reconciliation_status":"COMPLETE",
        "snapshot_sha256":real_accounting_health.snapshot_digest(state),
        "full_wallet_reconciliation_status":"INCOMPLETE",
        "latest_rebuild_status":"IN_PROGRESS"}
    monkeypatch.setattr(rb,"_remote_json",lambda _dashboard,_path:health)
    values=[("GLNS",29.66),("DBI",29.64),("AIR",29.57),("BINV",29.32),
            ("VPA",29.07),("IX",25.63),("TKWF",25.01),("PINE",24.27),
            ("IDM",16.67),("VLCP",14.80)]
    holdings=[{"address":"0x"+f"{i+100:040x}","symbol":symbol,"amount":1,
        "market_value_sda":value,"price_stale":False,"price_age_seconds":0}
        for i,(symbol,value) in enumerate(values)]
    holdings.append({"address":views._WSDA,"symbol":"WSDA","amount":0.8423,
        "market_value_sda":0.8423,"price_stale":False,"price_age_seconds":0})
    holdings.extend({"address":"0x"+f"{i+200:040x}","symbol":symbol,"amount":1,
        "market_value_sda":None,"price_stale":True,"price_age_seconds":None}
        for i,symbol in enumerate(("UNPRICED_A","UNPRICED_B","UNPRICED_C")))
    monkeypatch.setattr(views,"_fetch_wallet_snapshot",lambda:{
        "wallet_address":rb.BOT_WALLET_ADDRESS,"native_sda":247.5238,
        "token_balances_loaded":True,"token_balance_parse_errors":0,
        "holdings":holdings})
    data=views._use_last_verified_values(views._build_dashboard_data(portfolio_dashboard))
    rendered=views._main_text(data)
    assert data["accounting_current"] is False
    assert data["live_wallet_lower_bound"] is True
    assert data["live_wallet_complete"] is False
    assert "FULL WALLET: ≥502.01 SDA (live lower bound; 3 unpriced)" in rendered
    assert "Native SDA: 247.52 SDA" in rendered
    assert "WSDA: 0.84 SDA" in rendered
    assert "Tokeny: 253.64 SDA (priced subtotal)" in rendered
    assert "BOT PnL: N/A" in rendered
    assert "Realized: STALE · +32.56 SDA" in rendered
    assert "REAL capacity: UNVERIFIED" in rendered


def test_main_menu_uses_bot_pnl_and_wallet_total_separately(built_data):
    text = views._main_text(built_data)
    assert "🤖 REAL TRADING 🟢" in text
    assert "BOT PORTFOLIO:" in text
    assert "FULL WALLET: ≥351.31 SDA (partial) • 2 unpriced" in text
    assert "BOT PnL: +28.35 SDA" in text
    assert "Unrealized: -4.21 SDA" in text
    assert "Realized: +32.56 SDA" in text
    assert "REAL positions: 9/10" in text
    assert "BOT PnL: +28.35 SDA" in text


def test_telegram_does_not_claim_lower_bound_without_snapshot_evidence(built_data):
    data=dict(built_data)
    data["full_wallet_lower_bound"]=False
    data["bot_portfolio_lower_bound"]=False
    data["indicative_snapshot_verified"]=False
    data["indicative_full_wallet_value"]=None
    data["indicative_bot_portfolio_value"]=None
    data["live_wallet_lower_bound"]=False
    data["live_wallet_value"]=None
    data["portfolio_complete"]=False
    text=views._main_text(data)
    assert "FULL WALLET: PARTIAL / UNVERIFIED" in text
    assert "BOT PORTFOLIO: PARTIAL / UNVERIFIED" in text


def test_bot_portfolio_scope_excludes_manual_external_and_dust_wallet_assets(portfolio_dashboard, monkeypatch):
    state=portfolio_dashboard.load("real_accounting_state.json",{})
    bot_value=Decimal(state["bot_portfolio_value_sda"])
    extra=[
        {"contract":"0x"+"d"*40,"token":"MANUAL","quantity":"5","decimals":18,
         "category":"MANUAL","valuation_status":"VERIFIED","balance_verified":True,
         "decimals_verified":True,"value_sda":"2.5","spot_mark_price_sda":"0.5",
         "spot_mark_value_sda":"2.5","spot_mark_timestamp":state["generated_at"]},
        {"contract":"0x"+"e"*40,"token":"AIRDROP","quantity":"1000","decimals":18,
         "category":"EXTERNAL","valuation_status":"VERIFIED","balance_verified":True,
         "decimals_verified":True,"value_sda":"12.5","spot_mark_price_sda":"0.0125",
         "spot_mark_value_sda":"12.5","spot_mark_timestamp":state["generated_at"]},
        {"contract":"0x"+"f"*40,"token":"DUST","quantity":"0.0000000000001","decimals":18,
         "category":"DUST","valuation_status":"VERIFIED","balance_verified":True,
         "decimals_verified":True,"value_sda":"0.0001","spot_mark_price_sda":"1000000000",
         "spot_mark_value_sda":"0.0001","spot_mark_timestamp":state["generated_at"]},
    ]
    state["wallet_valuation"]["wallet_assets"].extend(extra)
    state["wallet_valuation"]["total_assets_count"]+=len(extra)
    state["wallet_valuation"]["valued_assets_count"]+=len(extra)
    state["wallet_value_sda"]=str(Decimal(state["wallet_value_sda"])+Decimal("15.0001"))
    health={"schema_version":1,"status":"COMPLETE","updated_at":state["generated_at"],
        "snapshot_generated_at":state["generated_at"],
        "last_verified_generated_at":state["generated_at"],
        "last_verified_block":state["blockchain_range"]["latest_block"],
        "bot_reconciliation_status":"COMPLETE",
        "snapshot_sha256":real_accounting_health.snapshot_digest(state)}
    monkeypatch.setattr(rb,"_remote_json",lambda _d,_path:health)
    data=views._use_last_verified_values(views._build_dashboard_data(portfolio_dashboard))
    assert data["indicative_snapshot_verified"] is True
    assert data["accounting_current"] is True
    assert data["indicative_bot_positions_total_count"] == 9
    assert data["indicative_bot_positions_valued_count"] == 9, data.get("portfolio_unpriced_assets")
    assert data["indicative_bot_portfolio_value"] is not None
    assert data["portfolio_value"]==pytest.approx(float(bot_value))
    assert data["full_wallet_value"]==pytest.approx(float(Decimal(state["wallet_value_sda"])))
    assert data["portfolio_value"] < data["full_wallet_value"]
    assert data["portfolio_complete"] is True
    assert data["full_wallet_complete"] is False
    assert data["indicative_manual_holdings_value"] == pytest.approx(2.5)
    expected_external = Decimal(state["wallet_value_sda"]) - bot_value - Decimal("2.5001")
    assert data["indicative_external_holdings_value"] == pytest.approx(float(expected_external))
    assert data["indicative_dust_holdings_value"] == pytest.approx(0.0001)
    assert data["indicative_bot_token_value"] == pytest.approx(
        float(bot_value)-float(state["native_balance_sda"])-float(state["residual_wsda_sda"]))
    assert "AIRDROP" not in [p["symbol"] for p in data["positions"]]
    assert "MANUAL" not in [p["symbol"] for p in data["positions"]]


def test_portfolio_contains_only_nine_blockchain_fifo_positions(built_data):
    text = views._portfolio_text(built_data)
    for symbol, _value, _pnl in POSITION_ROWS:
        assert symbol in text
    assert "BOT PORTFOLIO:" in text
    assert "FULL WALLET: ≥351.3083 SDA (partial lower bound)" in text
    assert "BOT PORTFOLIO: 297.4708 SDA" in text
    assert "Native SDA: 120.4992 SDA" in text
    assert "HAQ" not in text and "PINE" not in text
    # Detailed external/unpriced token names live in the diagnostics data/view,
    # not in the compact portfolio summary.
    assert {"JOINIT", "NXS"} <= set(built_data.get("indicative_full_wallet_unpriced_assets") or [])
    assert "JOINIT" not in text and "NXS" not in text
    assert len(built_data["positions"]) == 9
    assert "XEN 18.86 SDA -1.23" in text


def test_buy_history_uses_only_confirmed_bot_buys(built_data):
    text = views._buy_text(built_data)
    assert "Confirmed REAL BUY transactions: 21" in text
    assert "Total invested: 436.59 SDA" in text
    assert "PINE" not in text


def test_sell_history_contains_only_fifo_matched_bot_sells(built_data):
    text = views._sell_text(built_data)
    assert "Confirmed matched REAL SELL transactions: 14" in text
    assert "PINE" not in text
    assert "JSFT" in text and "HAQ" in text


def test_statistics_reconcile_exactly_with_main_portfolio_and_history(built_data):
    assert built_data["buy_count"] == 21
    assert built_data["sell_count"] == 14
    assert built_data["closed_count"] == 14
    assert built_data["wins"] == 6 and built_data["losses"] == 8
    assert built_data["win_rate"] == pytest.approx(42.857142857)
    assert built_data["realized_pnl"] == pytest.approx(sum(x[1] for x in SELL_ROWS))
    assert built_data["open_pnl"] == pytest.approx(sum(x[2] for x in POSITION_ROWS))
    assert built_data["total_pnl"] == pytest.approx(built_data["realized_pnl"] + built_data["open_pnl"])
    assert built_data["best_trade_label"] == "JSFT"
    assert built_data["worst_trade_label"] == "SDS"
    text = views._stats_text(built_data)
    for expected in [
        "Open positions 9", "Confirmed REAL BUY 21", "Confirmed matched REAL SELL 14",
        "Wins 6", "Losses 8", "Win rate 42.9%", "Average trade +2.33 SDA",
        "Best JSFT +18.02 SDA", "Worst SDS -1.39 SDA",
        "Realized +32.56 SDA", "Open -4.21 SDA", "Total +28.35 SDA",
    ]:
        assert expected in text


def test_bot_position_quantity_mismatch_makes_bot_valuation_partial(portfolio_dashboard,monkeypatch):
    state=portfolio_dashboard.load("real_accounting_state.json",{})
    first=state["open_positions"][0]
    asset=next(a for a in state["wallet_valuation"]["wallet_assets"]
               if a["contract"].lower()==first["token"].lower())
    asset["bot_owned_quantity"]="99"
    health={"schema_version":1,"status":"COMPLETE","updated_at":state["generated_at"],
        "snapshot_generated_at":state["generated_at"],
        "last_verified_generated_at":state["generated_at"],
        "last_verified_block":state["blockchain_range"]["latest_block"],
        "bot_reconciliation_status":"COMPLETE",
        "snapshot_sha256":real_accounting_health.snapshot_digest(state)}
    monkeypatch.setattr(rb,"_remote_json",lambda _d,_path:health)
    data=views._use_last_verified_values(views._build_dashboard_data(portfolio_dashboard))
    assert data["indicative_snapshot_verified"] is True
    assert data["indicative_bot_portfolio_complete"] is False
    assert data["portfolio_complete"] is False
    assert first["symbol"] in data["portfolio_unpriced_assets"]


def test_external_pine_and_unpriced_assets_do_not_make_bot_pnl_partial(built_data):
    assert built_data["indicative_snapshot_verified"] is True
    assert built_data["indicative_bot_positions_total_count"] == 9
    assert built_data["indicative_bot_positions_valued_count"] == 9, built_data.get("portfolio_unpriced_assets")
    assert built_data["realized_partial"] is False
    assert built_data["total_partial"] is False
    assert built_data["open_complete"] is True
    assert built_data["portfolio_complete"] is True
    assert built_data["full_wallet_complete"] is False
    assert "2 unpriced" in views._main_text(built_data)
    assert "Unpriced assets: 2" in views._stats_text(built_data)


def test_current_verified_bot_pnl_survives_missing_live_marks(portfolio_dashboard, monkeypatch):
    state = portfolio_dashboard.load("real_accounting_state.json", {})
    state["generated_at"] = datetime.now(timezone.utc).isoformat()
    state["open_positions"][0]["value_sda"] = None
    state["open_positions"][0]["open_pnl_sda"] = None
    state["validation"]["open_positions_valued"] = False
    state["bot_portfolio_value_complete"] = False
    affected=state["wallet_valuation"]["wallet_assets"][0]
    affected_value=Decimal(affected["value_sda"])
    affected["balance_verified"]=False
    affected["value_sda"]=None
    affected["valuation_status"]="UNVERIFIED"
    state["wallet_value_sda"]=str(Decimal(state["wallet_value_sda"])-affected_value)
    state["bot_portfolio_value_sda"]=str(Decimal(state["bot_portfolio_value_sda"])-affected_value)
    state["wallet_valuation"]["unpriced_assets"].append({
        "token":affected["token"],"contract":affected["contract"],"quantity":affected["quantity"],
        "valuation_status":"UNVERIFIED","balance_verified":False})
    health = {
        "schema_version": 1,
        "status": "COMPLETE",
        "updated_at": state["generated_at"],
        "snapshot_generated_at": state["generated_at"],
              "last_verified_generated_at": state["generated_at"],
              "last_verified_block": state["blockchain_range"]["latest_block"],
        "bot_reconciliation_status":"COMPLETE",
        "snapshot_sha256": real_accounting_health.snapshot_digest(state),
    }
    monkeypatch.setattr(rb, "_remote_json", lambda _dashboard, _path: health)
    monkeypatch.setattr(views, "_tracked_wallet_snapshot", lambda _accounting, _dashboard=None: {
        "native_sda": 120.499217823303884285,
        "token_balances_loaded": True,
        "holdings": [{"address": p["token"], "symbol": p["symbol"]}
                     for p in state["open_positions"]],
        "tracked_expected_count": len(state["open_positions"]),
        "tracked_missing_contracts": [],
        "market_complete": False,
    })

    data = views._use_last_verified_values(views._build_dashboard_data(portfolio_dashboard))

    assert data["accounting_current"] is True
    assert data["portfolio_complete"] is False
    assert data["portfolio_unpriced_count"] == 1
    assert data["open_complete"] is False
    assert data["open_pnl"] is None
    assert data["total_pnl"] is None
    assert data["total_partial"] is True
    text = views._main_text(data)
    assert "BOT PnL: N/A" in text
    assert "Unrealized: N/A" in text
    assert "3 unpriced" in text


def test_unreconciled_bot_transaction_keeps_partial_and_reports_exact_hash(monkeypatch, portfolio_dashboard):
    state = portfolio_dashboard.load("real_accounting_state.json", {})
    state["bot_reconciliation_status"] = "INCOMPLETE"
    state["bot_unresolved_transactions"] = ["0xbot-unmatched-sell"]
    monkeypatch.setattr(rb, "_load_worker_status", lambda _d: None)
    monkeypatch.setattr(rb, "_status", lambda _w: "⚪ UNKNOWN")
    data = views._use_last_verified_values(views._build_dashboard_data(portfolio_dashboard))
    assert "BOT PnL: N/A" in views._main_text(data)
    assert "Unrealized: N/A" in views._main_text(data)
    assert "Realized: N/A" in views._main_text(data)
    assert "0xbot-unmatched-sell" in views._stats_text(data)


def test_all_views_share_the_same_cached_accounting_snapshot(monkeypatch, built_data):
    views.clear_cache()
    calls = []
    monkeypatch.setattr(views, "_build_dashboard_data", lambda _d: calls.append("load") or built_data)
    dashboard = SimpleNamespace()
    views.render_view(dashboard, "main")
    views.render_view(dashboard, "portfolio", cache_only=True)
    views.render_view(dashboard, "buy", cache_only=True)
    views.render_view(dashboard, "sell", cache_only=True)
    views.render_view(dashboard, "stats", cache_only=True)
    assert calls == ["load"]
    views.clear_cache()


def test_legacy_real_wallet_and_statistics_reports_use_the_same_state(portfolio_dashboard):
    dashboard = portfolio_dashboard
    expected_main, _ = views.render_view(dashboard, "main", refresh=True)
    expected_stats, _ = views.render_view(dashboard, "stats", refresh=True)
    assert "Portfolio: ≥351.3083 SDA (partial)" in expected_main
    assert "Positions: 9/10" in expected_main
    assert "2 unpriced" not in expected_main
    assert real_wallet_market_fix.real_trading_report(dashboard) == expected_main
    assert real_wallet_market_fix.real_statistics_report(dashboard) == expected_stats
    assert position_action_v20._real_statistics_report(dashboard) == expected_stats


def test_legacy_position_action_panel_shows_only_verified_bot_positions(portfolio_dashboard):
    lines = real_wallet_market_fix.position_action_section(portfolio_dashboard)
    text = "\n".join(lines)
    assert "POSITION ACTION • REAL BOT" in text
    assert len([line for line in lines if " • Value " in line]) == 9
    assert "PINE" not in text and "HAQ" not in text
    for symbol, _value, _pnl in POSITION_ROWS:
        assert symbol in text


def test_wallet_portfolio_includes_new_live_bot_position_while_fifo_lags(monkeypatch):
    state = _accounting_state()
    extra_token = "0x" + f"{99:040x}"
    runtime_state = {
        "positions": {
            extra_token: {
                "token": extra_token,
                "remaining_quantity": "500",
                "remaining_cost_basis": "20",
                "buy_tx": "0xconfirmed-new-buy",
            }
        }
    }
    dashboard = SimpleNamespace(load=lambda path, default: runtime_state if path == "real_trade_state.json" else default)
    wallet_snapshot = {
        "native_sda": 100.0,
        "wallet_address": rb.BOT_WALLET_ADDRESS,
        "token_balances_loaded": True,
        "holdings": [
            {"address": item["token"], "symbol": item["symbol"], "amount": 100,
             "market_value_sda": Decimal("10")}
            for item in state["open_positions"]
        ] + [
            {"address": extra_token, "symbol": "BZST", "amount": 500,
             "market_value_sda": Decimal("17.4823")},
            {"address": "0x" + f"{98:040x}", "symbol": "PINE", "amount": 1,
             "market_value_sda": Decimal("99")},
        ],
    }
    monkeypatch.setattr(views, "_ORIGINAL_FETCH_WALLET_SNAPSHOT", lambda include_prices=False: wallet_snapshot)
    monkeypatch.setattr(rb, "_remote_json", lambda _dashboard, _path: {})
    monkeypatch.setattr(views, "_price_holding", lambda holding, wallet, analysis=None: holding)
    result = views._tracked_wallet_snapshot(state, dashboard)
    addresses = {item["address"] for item in result["holdings"]}
    assert extra_token in addresses
    assert "0x" + f"{98:040x}" not in addresses
    assert len(result["holdings"]) == 10
    assert result["tracked_expected_count"] == 10
    assert result["market_complete"] is True
    assert sum(float(item["market_value_sda"]) for item in result["holdings"]) + result["native_sda"] == pytest.approx(207.4823)

def test_jsft_is_current_bot_position_when_runtime_ledger_and_wallet_balance_match(monkeypatch):
    token = "0xb4ac5dd62f700e271bffb52aeae1dba40135427f"
    raw_quantity = 60289268908555890000
    wallet_quantity = 60289292740346120000
    wallet_amount_decimal=Decimal(wallet_quantity)/Decimal(10**18)
    bot_quantity_decimal=Decimal(raw_quantity)/Decimal(10**18)
    wallet_price=Decimal("0.393352")
    bot_value=bot_quantity_decimal*wallet_price
    full_wallet_value=wallet_amount_decimal*wallet_price
    generated=datetime.now(timezone.utc).isoformat()
    accounting = {
        "schema_version": 1,
        "generated_at":generated,
        "blockchain_range":{"latest_block":12345},
        "wallet_value_method":"FULL_BALANCE_SELL_QUOTE",
        "validation": {"router_evidence_verified": True, "open_positions_valued": True},
        "bot_reconciliation_status": "COMPLETE",
        "bot_unresolved_transactions": [],
        "realized_pnl_sda": "22.817132860146615733",
        "bot_realized_pnl_sda":"0",
        "open_pnl_sda": "3.71490450371827644328",
        "total_pnl_sda": "26.53203736386489217628",
        "open_positions": [{"token": token, "symbol": "JSFT",
                    "quantity": str(bot_quantity_decimal),"value_sda":str(bot_value),
                    "open_pnl_sda":str(bot_value-Decimal("20")),
                    "cost_basis_sda": "20"}],
        "wallet_value_sda":str(full_wallet_value),"wallet_value_complete":True,"wallet_value_lower_bound":True,
        "bot_portfolio_value_sda":str(Decimal("100")+full_wallet_value),
        "bot_portfolio_value_complete":True,"bot_portfolio_value_lower_bound":True,"native_balance_sda":"100",
        "wallet_valuation":{"valuation_method":"FULL_BALANCE_SELL_QUOTE",
            "valued_assets_count":2,"total_assets_count":2,"unpriced_assets":[],
            "wallet_assets":[{"contract":token,"token":"JSFT","quantity":str(wallet_amount_decimal),
                "decimals":18,"category":"BOT","valuation_status":"VERIFIED",
                "balance_verified":True,"decimals_verified":True,"value_sda":str(full_wallet_value)},
                {"contract":views._WSDA,"token":"WSDA","quantity":"0","decimals":18,
                "category":"WSDA","valuation_status":"VERIFIED","balance_verified":True,
                "decimals_verified":True,"value_sda":"0"}]},
        "buy_transactions": [],
        "sell_transactions": [],
        "statistics": {},
    }
    runtime = {"positions": {token: {
        "token": token, "symbol": "JSFT",
        "remaining_quantity": str(raw_quantity),
        "remaining_cost_basis": "20",
        "wallet_available_quantity": str(wallet_quantity),
        "buy_tx": "0x0fb5d4ee4d1b9c7da4099b6fd00ee96422ea3de736a103d313d9e80e25485794",
        "opened_at": "2026-11-09T21:30:13.771361+00:00",
    }}}
    metadata = {token: {"symbol": "JSFT", "decimals": "18"}}
    dashboard = SimpleNamespace(load=lambda path, default:
        accounting if path == "real_accounting_state.json" else
        runtime if path == "real_trade_state.json" else
        metadata if path == "token_metadata.json" else default)
    monkeypatch.setattr(rb, "_load_worker_status", lambda _d: {"enabled": True, "dry_run": False})
    monkeypatch.setattr(rb, "_status", lambda _w: "🟢 LIVE")
    health={"schema_version":1,"status":"COMPLETE","updated_at":generated,
        "last_verified_generated_at":accounting["generated_at"],
        "last_verified_block":accounting["blockchain_range"]["latest_block"],
        "bot_reconciliation_status":accounting["bot_reconciliation_status"],
        "snapshot_generated_at":generated,"snapshot_sha256":real_accounting_health.snapshot_digest(accounting)}
    monkeypatch.setattr(rb,"_remote_json",lambda _d,_path:health)
    wallet_price = Decimal("0.393352")
    wallet_amount = Decimal(wallet_quantity) / Decimal(10**18)
    snapshot = {
        "native_sda": 100.0, "wallet_address": rb.BOT_WALLET_ADDRESS,
        "token_balances_loaded": True, "tracked_expected_count": 1,
        "tracked_missing_contracts": [], "market_complete": True,
        "holdings": [{"address": token, "symbol": "JSFT", "amount": wallet_amount,
            "price_sda": wallet_price, "market_value_sda": wallet_amount * wallet_price,
            "price_timestamp": "2026-11-10T08:30:00+00:00", "price_age_seconds": 0,
            "price_source": "PinetSwap 1 SDA BUY-side reference quote"}],
    }
    monkeypatch.setattr(views, "_tracked_wallet_snapshot", lambda _accounting, _dashboard=None: snapshot)
    data = views._build_dashboard_data(dashboard)
    assert len(data["positions"]) == 1
    position = data["positions"][0]
    assert position["symbol"] == "JSFT"
    assert position["token"] == token
    assert position["cost_sda"] == pytest.approx(20)
    assert position["value_sda"] == pytest.approx(float(Decimal(raw_quantity) / Decimal(10**18) * wallet_price))
    assert position["pnl_sda"] > 3.7
    assert position["buy_verified"] is True
    assert data["total_pnl"] == pytest.approx(data["realized_pnl"] + data["open_pnl"])



def test_real_capacity_reports_position_limit_only_with_matching_verified_10_of_10(portfolio_dashboard, monkeypatch):
    state=portfolio_dashboard.load("real_accounting_state.json",{})
    runtime=portfolio_dashboard.load("real_trade_state.json",{})
    token="0x"+"f"*40
    position={"token":token,"symbol":"NEW","quantity":"100","value_sda":"10",
        "cost_basis_sda":"9","open_pnl_sda":"1","pnl_pct":"11.11",
        "buy_tx":"buy-NEW","at":"2026-12-17T07:00:00Z"}
    state["open_positions"].append(position)
    state["wallet_valuation"]["wallet_assets"].append({
        "contract":token,"token":"NEW","quantity":"100","decimals":18,
        "category":"BOT","valuation_status":"VERIFIED","balance_verified":True,
        "decimals_verified":True,"value_sda":"10"})
    state["wallet_valuation"]["valued_assets_count"]+=1
    state["wallet_valuation"]["total_assets_count"]+=1
    state["bot_portfolio_value_sda"]=str(Decimal(state["bot_portfolio_value_sda"])+Decimal("10"))
    runtime["positions"][token]={"remaining_quantity":str(100*10**18),"source":"BOT","sellManagementEnabled":True}
    runtime["trades"].append({"action":"BUY","tx":"buy-NEW","token":token})
    monkeypatch.setattr(rb, "_load_worker_status", lambda _d: {
        "enabled": True, "dry_run": False, "syncStatus": "FRESH",
        "accounting_sync_health_version": 1, "worker_code_approval": "APPROVED",
        "code_integrity": "OK", "worker_code_sha": "a" * 40, "worker_head_sha": "a" * 40,
        "lastSuccessfulWalletSync": datetime.now(timezone.utc).isoformat(),
        "last_real_sell_evaluation_at": datetime.now(timezone.utc).isoformat(),
        "lastWorkerHeartbeat": datetime.now(timezone.utc).isoformat(),
        "real_sell_protection": "ACTIVE",
        "real_positions_evaluated": 10, "real_positions_total": 10,
    })
    runtime["sell_strategy_version"]="swing_v2"
    runtime["sell_strategy_migration_complete"]=True
    generated=datetime.now(timezone.utc).isoformat()
    state["generated_at"]=generated
    health={"schema_version":1,"status":"COMPLETE","updated_at":generated,
        "last_verified_generated_at":state["generated_at"],
        "last_verified_block":state["blockchain_range"]["latest_block"],
        "bot_reconciliation_status":"COMPLETE",
        "snapshot_generated_at":generated,"snapshot_sha256":real_accounting_health.snapshot_digest(state)}
    monkeypatch.setattr(rb,"_remote_json",lambda _d,_path:health)
    data=views._use_last_verified_values(views._build_dashboard_data(portfolio_dashboard))
    assert len(data["positions"])==10
    assert data["real_positions_verified"] is True
    assert data["capacity_status"]=="POSITION LIMIT"
    assert data["real_sell_status"]=="ACTIVE"
    assert "REAL capacity: POSITION LIMIT" in views._main_text(data)


def test_real_sell_status_is_independent_of_unverified_buy_capacity(portfolio_dashboard, monkeypatch):
    state=portfolio_dashboard.load("real_accounting_state.json",{})
    runtime=portfolio_dashboard.load("real_trade_state.json",{})
    runtime["positions"].pop(next(iter(runtime["positions"])))
    monkeypatch.setattr(rb, "_load_worker_status", lambda _d: {
        "enabled": True, "dry_run": False, "syncStatus": "FRESH",
        "accounting_sync_health_version": 1, "worker_code_approval": "APPROVED",
        "code_integrity": "OK", "worker_code_sha": "a" * 40, "worker_head_sha": "a" * 40,
        "lastSuccessfulWalletSync": datetime.now(timezone.utc).isoformat(),
        "last_real_sell_evaluation_at": datetime.now(timezone.utc).isoformat(),
        "lastWorkerHeartbeat": datetime.now(timezone.utc).isoformat(),
        "real_sell_protection": "ACTIVE",
        "real_positions_evaluated": 10, "real_positions_total": 10,
    })
    runtime["sell_strategy_version"]="swing_v2"
    runtime["sell_strategy_migration_complete"]=True
    generated=datetime.now(timezone.utc).isoformat()
    state["generated_at"]=generated
    health={"schema_version":1,"status":"COMPLETE","updated_at":generated,
        "last_verified_generated_at":state["generated_at"],
        "last_verified_block":state["blockchain_range"]["latest_block"],
        "bot_reconciliation_status":"COMPLETE",
        "snapshot_generated_at":generated,"snapshot_sha256":real_accounting_health.snapshot_digest(state)}
    monkeypatch.setattr(rb,"_remote_json",lambda _d,_path:health)
    data=views._use_last_verified_values(views._build_dashboard_data(portfolio_dashboard))
    assert data["capacity_status"]=="UNVERIFIED"
    assert data["real_sell_status"]=="ACTIVE"

def test_real_sell_status_reflects_worker_degradation_in_main_menu(portfolio_dashboard, monkeypatch):
    runtime=portfolio_dashboard.load("real_trade_state.json",{})
    runtime["sell_strategy_version"]="swing_v2"
    runtime["sell_strategy_migration_complete"]=True
    monkeypatch.setattr(rb,"_load_worker_status",lambda _d:{
        "enabled":True,"dry_run":False,"accounting_sync_health_version":1,
        "worker_code_approval":"APPROVED","code_integrity":"OK",
        "worker_code_sha":"a"*40,"worker_head_sha":"a"*40,
        "last_real_sell_evaluation_at":datetime.now(timezone.utc).isoformat(),
        "lastWorkerHeartbeat":datetime.now(timezone.utc).isoformat(),
        "real_sell_protection":"FAILING",
        "real_positions_evaluated":10,"real_positions_total":10,
    })
    data=views._use_last_verified_values(views._build_dashboard_data(portfolio_dashboard))
    assert data["real_sell_status"]=="DEGRADED"
    assert "REAL SELL: DEGRADED" in views._main_text(data)


def test_expired_cache_only_portfolio_does_not_show_stale_manual_sell(monkeypatch):
    monkeypatch.setitem(views._CACHE, "at", 1.0)
    monkeypatch.setitem(views._CACHE, "data", {
        "positions": [{"token": "0x0d3ec7134ac8708a891773b35329555c24a3bad6", "symbol": "DBN"}],
    })
    monkeypatch.setattr(views.time, "monotonic", lambda: 1.0 + views._CACHE_TTL + 1)

    text, _keyboard = views.render_view(SimpleNamespace(), "portfolio", cache_only=True)

    assert "DBN" not in text
    assert "not loaded yet" in text



def test_multiple_open_lots_for_one_token_render_as_one_aggregated_position(monkeypatch):
    state = _accounting_state()
    first = dict(state["open_positions"][0])
    extra = dict(first, quantity="50", value_sda="9.5", cost_basis_sda="10",
                 open_pnl_sda="-0.5", buy_tx="buy-extra")
    state["open_positions"].append(extra)
    asset=next(x for x in state["wallet_valuation"]["wallet_assets"] if x["contract"]==first["token"])
    asset["quantity"]="150"
    asset["value_sda"]=str(Decimal(first["value_sda"])+Decimal("9.5"))

    runtime = {
        "positions": {p["token"]: {"source": "BOT","remaining_quantity":str(100*10**18)}
                       for p in state["open_positions"]},
        "trades": [{"action": "BUY", "tx": p["buy_tx"], "token": p["token"]}
                   for p in state["open_positions"]],
    }
    dashboard = SimpleNamespace(load=lambda path, default: (
        state if path == "real_accounting_state.json" else
        runtime if path == "real_trade_state.json" else default))
    health={"schema_version":1,"status":"COMPLETE","updated_at":state["generated_at"],
        "snapshot_generated_at":state["generated_at"],
        "last_verified_generated_at":state["generated_at"],
        "last_verified_block":state["blockchain_range"]["latest_block"],
        "bot_reconciliation_status":"COMPLETE",
        "snapshot_sha256":real_accounting_health.snapshot_digest(state),
"full_wallet_reconciliation_status":"INCOMPLETE"}
    monkeypatch.setattr(rb,"_remote_json",lambda _d,_path:health)
    monkeypatch.setattr(rb, "_load_worker_status", lambda _d: {"enabled": True, "dry_run": False})
    monkeypatch.setattr(rb, "_status", lambda _w: "🟢 LIVE")

    holdings_by_token = {}
    for lot in state["open_positions"]:
        token = lot["token"]
        current = holdings_by_token.setdefault(token, {
            "address": token, "symbol": lot["symbol"], "market_value_sda": Decimal("0")})
        current["market_value_sda"] += Decimal(lot["value_sda"])
    tracked_snapshot = {
        "native_sda": 100.0,
        "wallet_address": rb.BOT_WALLET_ADDRESS,
        "token_balances_loaded": True,
        "holdings": list(holdings_by_token.values()),
        "tracked_expected_count": len(holdings_by_token),
        "tracked_missing_contracts": [],
        "market_complete": True,
    }
    monkeypatch.setattr(views, "_tracked_wallet_snapshot",
                        lambda _accounting, _dashboard=None: tracked_snapshot)

    data = views._build_dashboard_data(dashboard)
    first_token = first["token"]
    position = next(item for item in data["positions"] if item["token"] == first_token)
    expected_cost = Decimal(first["cost_basis_sda"]) + Decimal("10")
    expected_value = Decimal(first["value_sda"]) + Decimal("9.5")

    assert len(data["positions"]) == 9
    assert position["amount"] == "150"
    assert position["cost_sda"] == pytest.approx(float(expected_cost))
    assert position["value_sda"] == pytest.approx(float(expected_value))
    assert position["pnl_sda"] == pytest.approx(float(expected_value - expected_cost))
    assert "REAL positions: 9/10" in views._main_text(data)


def test_pine_buy_history_requires_matching_runtime_ledger_transaction(monkeypatch):
    state = _accounting_state()
    pine_tx = "0x" + "f" * 64
    state["buy_transactions"].append({
        "tx": pine_tx, "contract": "0x" + "a" * 40,
        "symbol": "PINE", "at": "2026-12-01T10:00:00Z",
        "invested_sda": "30", "quantity": "100",
    })
    runtime = {
        "positions": {p["token"]: {"source": "BOT","remaining_quantity":str(100*10**18)}
                       for p in state["open_positions"]},
        "trades": [{"action": "BUY", "tx": p["buy_tx"], "token": p["token"]}
                   for p in state["open_positions"]],
    }
    dashboard = SimpleNamespace(load=lambda path, default: (
        state if path == "real_accounting_state.json" else
        runtime if path == "real_trade_state.json" else default))
    monkeypatch.setattr(rb, "_load_worker_status", lambda _d: {"enabled": True, "dry_run": False})
    monkeypatch.setattr(rb, "_status", lambda _w: "🟢 LIVE")
    tracked_snapshot = {
        "native_sda": 100.0,
        "wallet_address": rb.BOT_WALLET_ADDRESS,
        "token_balances_loaded": True,
        "holdings": [
            {"address": p["token"], "symbol": p["symbol"], "market_value_sda": p["value_sda"]}
            for p in state["open_positions"]
        ],
        "tracked_expected_count": len({p["token"] for p in state["open_positions"]}),
        "tracked_missing_contracts": [],
        "market_complete": True,
    }
    monkeypatch.setattr(views, "_tracked_wallet_snapshot", lambda _a, _d=None: tracked_snapshot)

    unverified = views._build_dashboard_data(dashboard)
    assert all(item["symbol"] != "PINE" for item in unverified["buy_records"])

    runtime["trades"].append({
        "action": "BUY", "tx": pine_tx, "token": "0x" + "a" * 40,
        "symbol": "PINE", "amount_sda": 30,
    })
    verified = views._build_dashboard_data(dashboard)
    pine_records = [item for item in verified["buy_records"] if item["symbol"] == "PINE"]
    assert len(pine_records) == 1
    assert pine_records[0]["tx"] == pine_tx
    assert verified["buy_count"] == len(verified["buy_records"])



def test_unverified_accounting_shows_na_and_latest_rebuild_health(portfolio_dashboard, monkeypatch):
    state = portfolio_dashboard.load("real_accounting_state.json", {})
    state["validation"] = {"router_evidence_verified": False}
    health = {
        "schema_version": 1,
        "status": "DEGRADED",
        "last_verified_generated_at": "2026-12-15T18:05:50+00:00",
        "latest_rebuild_attempt_at": "2026-12-15T19:44:21+00:00",
        "latest_rebuild_status": "INCOMPLETE",
        "latest_rebuild_failure_reason": "FULL_WALLET_RECONCILIATION_INCOMPLETE",
    }
    monkeypatch.setattr(rb, "_remote_json", lambda _dashboard, _path: health)
    data = views._use_last_verified_values(views._build_dashboard_data(portfolio_dashboard))
    main = views._main_text(data)
    assert "BOT PnL: N/A" in main
    assert "Unrealized: N/A" in main
    assert "Realized: N/A" in main
    assert "FULL WALLET: PARTIAL / UNVERIFIED" in main
    assert "BOT PORTFOLIO: PARTIAL / UNVERIFIED" in main
    status = "\\n".join(views.accounting_status_lines(data))
    assert "BOT accounting: UNVERIFIED" in status
    assert "Last verified: 2026-12-15T18:05:50+00:00" in status
    assert "Latest rebuild: INCOMPLETE (2026-12-15T19:44:21+00:00)" in status
    assert "Rebuild health: DEGRADED" in status
    assert "Rebuild issue: FULL_WALLET_RECONCILIATION_INCOMPLETE" in status


def test_accounting_status_reports_bot_and_full_wallet_separately():
    lines = views.accounting_status_lines({
        "accounting_current": True,
        "accounting_verified": True,
        "accounting_generated_at": "2026-12-15T20:30:00+00:00",
        "accounting_last_verified_generated_at": "2026-12-15T20:30:00+00:00",
        "accounting_latest_rebuild_status": "COMPLETE",
        "accounting_health_status": "COMPLETE",
        "accounting_bot_reconciliation_status": "COMPLETE",
        "accounting_full_wallet_reconciliation_status": "INCOMPLETE",
    })
    assert "BOT accounting: CURRENT VERIFIED" in lines
    assert "Blockchain sync: FRESH" in lines
    assert "BOT reconciliation: COMPLETE" in lines
    assert "FULL WALLET reconciliation: INCOMPLETE" in lines


def test_current_verified_snapshot_is_not_labeled_stale_during_rebuild():
    lines = views.accounting_status_lines({
        "accounting_current": True,
        "accounting_verified": True,
        "accounting_generated_at": "2026-12-15T20:55:56+00:00",
        "accounting_last_verified_generated_at": "2026-12-15T20:55:56+00:00",
        "accounting_latest_rebuild_status": "IN_PROGRESS",
        "accounting_health_status": "DEGRADED",
        "accounting_bot_reconciliation_status": "COMPLETE",
        "accounting_full_wallet_reconciliation_status": "INCOMPLETE",
    })
    assert "BOT accounting: CURRENT VERIFIED" in lines
    assert "Rebuild health: DEGRADED" in lines
    assert "Latest rebuild: IN_PROGRESS" in lines
    assert "BOT reconciliation: COMPLETE" in lines
    assert "FULL WALLET reconciliation: INCOMPLETE" in lines
    assert "Blockchain sync: FRESH" in lines


def test_accounting_status_distinguishes_stale_and_unverified_blockchain_sync():
    stale = views.accounting_status_lines({
        "accounting_current": False,
        "accounting_verified": True,
        "accounting_latest_rebuild_status": "FAILED",
        "accounting_health_status": "DEGRADED",
    })
    unverified = views.accounting_status_lines({
        "accounting_current": False,
        "accounting_verified": False,
        "accounting_latest_rebuild_status": "INCOMPLETE",
        "accounting_health_status": "DEGRADED",
    })
    assert "Blockchain sync: STALE" in stale
    assert "Blockchain sync: INCOMPLETE" in unverified


def test_blockchain_sync_uses_worker_freshness_and_shows_accounting_snapshot_separately():
    lines = views.accounting_status_lines({
        "accounting_current": True,
        "accounting_verified": True,
        "accounting_last_verified_generated_at": "2026-12-17T15:00:00+00:00",
        "worker": {"syncStatus": "FAILED"},
    })
    assert "Blockchain sync: INCOMPLETE" in lines
    assert "Accounting snapshot: FRESH" in lines


def test_blockchain_sync_preserves_degraded_worker_status_and_keeps_buy_fail_closed():
    lines = views.accounting_status_lines({
        "accounting_current": True,
        "accounting_verified": True,
        "accounting_bot_reconciliation_status": "COMPLETE",
        "accounting_full_wallet_reconciliation_status": "INCOMPLETE",
        "worker": {"syncStatus": "DEGRADED"},
    })
    assert "Blockchain sync: DEGRADED" in lines
    assert "Accounting snapshot: FRESH" in lines
    assert "BOT reconciliation: COMPLETE" in lines
    assert "FULL WALLET reconciliation: INCOMPLETE" in lines


def test_blockchain_sync_marks_stale_worker_wallet_sync_stale_even_when_snapshot_is_fresh():
    stale = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    lines = views.accounting_status_lines({
        "accounting_current": True,
        "accounting_verified": True,
        "worker": {"syncStatus": "FRESH", "lastSuccessfulWalletSync": stale},
    })
    assert "Blockchain sync: STALE" in lines
    assert "Accounting snapshot: FRESH" in lines


def test_worker_fresh_flag_without_wallet_sync_timestamp_is_not_trusted():
    lines = views.accounting_status_lines({
        "accounting_current": True,
        "accounting_verified": True,
        "worker": {"syncStatus": "FRESH"},
    })
    assert "Blockchain sync: STALE" in lines
    assert "Accounting snapshot: FRESH" in lines


def test_real_sell_status_is_unverified_when_worker_sell_evaluation_is_stale(portfolio_dashboard, monkeypatch):
    runtime=portfolio_dashboard.load("real_trade_state.json",{})
    runtime["sell_strategy_version"]="swing_v2"
    runtime["sell_strategy_migration_complete"]=True
    stale=(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()
    monkeypatch.setattr(rb,"_load_worker_status",lambda _d:{
        "enabled":True,"dry_run":False,"real_sell_protection":"ACTIVE",
        "real_positions_evaluated":10,"real_positions_total":10,
        "last_real_sell_evaluation_at":stale,
        "lastWorkerHeartbeat":datetime.now(timezone.utc).isoformat(),
    })
    data=views._use_last_verified_values(views._build_dashboard_data(portfolio_dashboard))
    assert data["real_sell_status"]=="UNVERIFIED"


def test_stale_snapshot_does_not_relabel_last_verified_open_pnl_as_current_when_a_position_mark_is_missing():
    data = {
        "state": {
            "validation": {"open_positions_valued": True},
            "realized_pnl_sda": "157.0",
            "open_pnl_sda": "-14.0",
            "total_pnl_sda": "143.0",
        },
        "positions": [
            {"token": "0xabc", "value_sda": None, "pnl_sda": None},
            {"token": "0xdef", "value_sda": 10.0, "pnl_sda": 1.0},
        ],
        "accounting_current": False,
        "accounting_health_status": "DEGRADED",
    }
    result = views._use_last_verified_values(data)
    assert result["open_complete"] is False
    assert result["total_partial"] is True
    # A stale snapshot may retain realized ledger history, but no current unrealized mark.
    assert result["open_pnl"] is None
    assert result["total_pnl"] is None
    assert result["realized_pnl"] == 157.0
    assert result["valuation_status"] == "STALE"



def test_stale_snapshot_with_old_position_marks_remains_stale_and_unvalued():
    data = {
        "state": {
            "validation": {"open_positions_valued": True},
            "realized_pnl_sda": "157.0",
            "open_pnl_sda": "-14.0",
            "total_pnl_sda": "143.0",
        },
        "positions": [
            {"token": "0xabc", "value_sda": 40.0, "pnl_sda": 10.0},
            {"token": "0xdef", "value_sda": 22.0, "pnl_sda": 2.0},
        ],
        "accounting_current": False,
        "accounting_health_status": "DEGRADED",
    }
    result = views._use_last_verified_values(data)
    assert result["open_complete"] is False
    assert result["open_pnl"] is None
    assert result["total_pnl"] is None
    assert result["valuation_status"] == "STALE"
