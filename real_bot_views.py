"""Read-only REAL Trading Telegram views and accounting.
This module only reads wallet balances, confirmed receipts and read-only
PinetSwap eth_call quotes. It never prepares, signs or broadcasts a transaction.
"""
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
import real_bot_menu as rb
import real_accounting_health
import real_pnl_stats
import real_trader
import real_trading_config as cfg

_CACHE={"at":0.0,"data":None}
_ACCOUNTING_HEALTH={}
_CACHE_TTL=60.0
WALLET_SYNC_MAX_AGE_SECONDS=20*60
SELL_HEALTH_MAX_AGE_SECONDS=15*60
_ORIGINAL_FETCH_WALLET_SNAPSHOT=rb._fetch_wallet_snapshot
_WSDA=str(cfg.WSDA_ADDRESS).lower()

def clear_cache():
    _CACHE.update({"at":0.0,"data":None})
    _ACCOUNTING_HEALTH.clear()

def _log(message):
    print(f"[REAL_TELEGRAM] {message}")


def _worker_timestamp_fresh(value, max_age_seconds):
    stamp = real_accounting_health.timestamp(value)
    if stamp is None:
        return False
    age = (datetime.now(timezone.utc) - stamp).total_seconds()
    return 0 <= age <= max_age_seconds


def _accounting_is_current(dashboard, accounting):
    now=datetime.now(timezone.utc)
    generated=real_accounting_health.timestamp(accounting.get("generated_at"))
    if not generated or not 0 <= (now-generated).total_seconds() <= 20*60:
        return False
    try:
        health=rb._remote_json(dashboard,"real_accounting_sync_health.json")
        if isinstance(health,dict):
            _ACCOUNTING_HEALTH.clear()
            _ACCOUNTING_HEALTH.update(health)
        return real_accounting_health.sync_health(accounting,health,now,20*60)[0]
    except Exception as exc:
        _log(f"Blockchain sync health unavailable: {type(exc).__name__}: {exc}")
        return False


def _use_last_verified_values(data, accounting_current=None):
    data=dict(data)
    if accounting_current is None:
        accounting_current=bool(data.get("accounting_current"))
    else:
        accounting_current=bool(accounting_current)
    data.setdefault("open_complete",False)
    data.setdefault("open_pnl",None)
    data.setdefault("total_pnl",None)
    data.setdefault("realized_pnl",None)
    data.setdefault("realized_partial",True)
    data.setdefault("total_partial",True)
    data.setdefault("pnl_stale",False)
    accounting=data["state"]
    data["accounting_current"]=accounting_current
    data["accounting_health_status"]=_ACCOUNTING_HEALTH.get("status","DEGRADED")
    data["accounting_latest_rebuild_status"]=_ACCOUNTING_HEALTH.get("latest_rebuild_status","UNKNOWN")
    data["accounting_latest_rebuild_attempt_at"]=_ACCOUNTING_HEALTH.get("latest_rebuild_attempt_at")
    data["accounting_latest_rebuild_failure_reason"]=_ACCOUNTING_HEALTH.get("latest_rebuild_failure_reason")
    data["accounting_last_verified_generated_at"]=_ACCOUNTING_HEALTH.get("last_verified_generated_at")
    data["accounting_bot_reconciliation_status"]=_ACCOUNTING_HEALTH.get(
        "bot_reconciliation_status",accounting.get("bot_reconciliation_status","UNKNOWN"))
    data["accounting_full_wallet_reconciliation_status"]=_ACCOUNTING_HEALTH.get(
        "full_wallet_reconciliation_status","UNKNOWN")
    data["accounting_wallet_value_complete"]=_ACCOUNTING_HEALTH.get("wallet_value_complete")
    indicative = _indicative_portfolio_valuation(
        accounting, data.get("positions") or [],
        data.get("accounting_sync_health") or _ACCOUNTING_HEALTH,
    )
    # BOT portfolio completeness and coverage are based on indicative spot marks,
    # never on the executable SELL quote values retained for PnL calculations.
    data.update({
        "indicative_snapshot_current": indicative["snapshot_current"],
        "indicative_snapshot_verified": indicative["snapshot_verified"],
        "indicative_full_wallet_value": indicative["full_wallet_value"],
        "indicative_full_wallet_complete": indicative["full_wallet_complete"],
        "indicative_full_wallet_lower_bound": indicative["full_wallet_lower_bound"],
        "indicative_bot_portfolio_value": indicative["bot_portfolio_value"],
        "indicative_bot_portfolio_complete": indicative["bot_portfolio_complete"],
        "indicative_bot_portfolio_lower_bound": indicative["bot_portfolio_lower_bound"],
        "indicative_native_sda": indicative["native_balance_sda"],
        "native_balance_verified": indicative["native_balance_verified"],
        "indicative_wsda_sda": indicative["wsda_balance_sda"],
        "indicative_unpriced_assets": indicative["unpriced_assets"],
        "indicative_valuation_status": ("COMPLETE" if indicative["full_wallet_complete"]
                                        else "PARTIAL" if indicative["snapshot_verified"]
                                        else "UNVERIFIED"),
        "indicative_bot_positions_valued_count": indicative["bot_positions_valued_count"],
        "indicative_bot_positions_total_count": indicative["bot_positions_total_count"],
    })
    # Keep executable liquidation fields separate from indicative market marks.
    # The indicative fields above are the only source for portfolio display values.
    data["indicative_bot_unpriced_assets"] = list(indicative.get("bot_unpriced_assets") or [])
    data["indicative_bot_unpriced_count"] = len(data["indicative_bot_unpriced_assets"])
    data["indicative_bot_token_value"] = indicative.get("bot_token_value")
    data["indicative_bot_wallet_token_value"] = indicative.get("bot_wallet_token_value")
    data["indicative_bot_ownership_value_delta"] = indicative.get("bot_ownership_value_delta")
    data["indicative_manual_holdings_value"] = indicative.get("manual_holdings_value")
    data["indicative_manual_holdings_complete"] = indicative.get("manual_holdings_complete")
    data["indicative_manual_unpriced_assets"] = list(indicative.get("manual_unpriced_assets") or [])
    data["indicative_external_holdings_value"] = indicative.get("external_holdings_value")
    data["indicative_external_holdings_complete"] = indicative.get("external_holdings_complete")
    data["indicative_external_unpriced_assets"] = list(indicative.get("external_unpriced_assets") or [])
    data["indicative_dust_holdings_value"] = indicative.get("dust_holdings_value")
    data["indicative_dust_holdings_complete"] = indicative.get("dust_holdings_complete")
    data["indicative_dust_unpriced_assets"] = list(indicative.get("dust_unpriced_assets") or [])
    data["indicative_unclassified_holdings_value"] = indicative.get("unclassified_holdings_value")
    data["indicative_unclassified_unpriced_assets"] = list(indicative.get("unclassified_unpriced_assets") or [])
    data["indicative_full_wallet_unpriced_assets"] = list(indicative.get("unpriced_assets") or [])
    data["indicative_full_wallet_unpriced_count"] = len(data["indicative_full_wallet_unpriced_assets"])
    # Canonical valuation fields now represent indicative spot marks. Executable
    # SELL quote completeness remains isolated in open_complete / liquidation fields.
    data["full_wallet_value"] = indicative.get("full_wallet_value")
    data["full_wallet_complete"] = indicative.get("full_wallet_complete") is True
    data["full_wallet_lower_bound"] = indicative.get("full_wallet_lower_bound") is True
    data["executable_sell_full_wallet_unpriced_assets"] = list(data.get("full_wallet_unpriced_assets") or [])
    data["full_wallet_unpriced_assets"] = list(data["indicative_full_wallet_unpriced_assets"])
    data["full_wallet_unpriced_count"] = len(data["indicative_full_wallet_unpriced_assets"])
    diagnostics=dict(data.get("diagnostics") or {})
    diagnostics["unpriced_names"]=list(data["indicative_full_wallet_unpriced_assets"])
    data["diagnostics"]=diagnostics
    data["executable_sell_bot_unpriced_assets"] = list(data.get("portfolio_unpriced_assets") or [])
    data["portfolio_unpriced_assets"] = list(data["indicative_bot_unpriced_assets"])
    data["full_wallet_valued_count"] = indicative.get("full_wallet_valued_count",0)
    data["full_wallet_total_count"] = indicative.get("full_wallet_total_count",0)
    data["portfolio_value"] = indicative.get("bot_portfolio_value")
    data["portfolio_complete"] = indicative.get("bot_portfolio_complete") is True
    data["bot_portfolio_lower_bound"] = indicative.get("bot_portfolio_lower_bound") is True
    data["portfolio_unpriced_count"] = len(data["indicative_bot_unpriced_assets"])
    data["portfolio_valued_count"] = (indicative.get("bot_positions_valued_count",0)
        + int(indicative.get("native_balance_verified") is True)
        + int(indicative.get("wsda_balance_sda") is not None))
    data["portfolio_total_count"] = indicative.get("bot_positions_total_count",0)+2
    verified_snapshot=indicative["snapshot_verified"] is True
    data["indicative_value_method"] = accounting.get("wallet_value_method") if verified_snapshot else None
    data["wallet_executable_sell_value_sda"] = rb._finite_number(accounting.get("wallet_executable_sell_value_partial_sda")) if verified_snapshot else None
    data["wallet_executable_sell_value_complete"] = bool(verified_snapshot and accounting.get("wallet_executable_sell_value_complete") is True)
    data["wallet_executable_sell_value_lower_bound"] = bool(verified_snapshot and accounting.get("wallet_executable_sell_value_lower_bound") is True)
    data["bot_executable_sell_value_sda"] = rb._finite_number(accounting.get("bot_executable_sell_value_sda")) if verified_snapshot else None
    data["bot_executable_sell_value_complete"] = bool(verified_snapshot and accounting.get("bot_executable_sell_value_complete") is True)
    data["bot_executable_sell_value_lower_bound"] = bool(verified_snapshot and accounting.get("bot_executable_sell_value_lower_bound") is True)
    for position in data.get("positions") or []:
        token = str(position.get("token") or "").lower()
        position["indicative_value_sda"] = indicative["bot_position_values"].get(token)
        position["indicative_price_sda"] = indicative["bot_position_prices"].get(token)
    data["realized_pnl"]=rb._finite_number(accounting.get("bot_realized_pnl_sda"))
    if data["realized_pnl"] is None:
        data["realized_pnl"]=rb._finite_number(accounting.get("realized_pnl_sda"))
    method=accounting.get("wallet_value_method") or (accounting.get("wallet_valuation") or {}).get("valuation_method")
    if method not in {"FULL_BALANCE_SELL_QUOTE","PINETSWAP_1_SDA_BUY_SIDE_SPOT_MARK"}:
        data["full_wallet_value"]=None
        data["portfolio_value"]=None
        data["full_wallet_complete"]=False
        data["portfolio_complete"]=False
        data["full_wallet_lower_bound"]=False
        data["bot_portfolio_lower_bound"]=False
        data["valuation_status"]="UNVERIFIED"
    if not accounting_current:
        snapshot_verified = indicative.get("snapshot_verified") is True
        data["last_verified_full_wallet_value"] = data.get("full_wallet_value") if snapshot_verified else None
        data["last_verified_bot_portfolio_value"] = data.get("portfolio_value") if snapshot_verified else None
        data["last_verified_full_wallet_lower_bound"] = bool(snapshot_verified and data.get("full_wallet_lower_bound") is True)
        data["last_verified_bot_portfolio_lower_bound"] = bool(snapshot_verified and data.get("bot_portfolio_lower_bound") is True)
        data["full_wallet_value"]=None
        data["portfolio_value"]=None
        data["full_wallet_complete"]=False
        data["portfolio_complete"]=False
        data["full_wallet_lower_bound"]=False
        data["bot_portfolio_lower_bound"]=False
        data["native_sda"]=None
        data["wsda_balance_sda"]=None
        data["real_positions_verified"]=False
        data["capacity_status"]="UNVERIFIED"
        data["open_pnl"]=None
        data["total_pnl"]=None
        data["open_complete"]=False
        data["total_partial"]=True
        data["realized_pnl_stale"]=data.get("accounting_verified") is not False
        if data.get("accounting_verified") is False:
            data["realized_pnl"]=None
        for position in data.get("positions") or []:
            position["last_verified_value_sda"] = position.get("value_sda")
            position["last_verified_pnl_sda"] = position.get("pnl_sda")
            position["last_verified_price_sda"] = position.get("price_sda")
            position.update({"value_sda":None,"pnl_sda":None,"price_sda":None,
                             "mark_value_sda":None,"mark_pnl_sda":None,
                             "mark_price_sda":None,"mark_price_source":None,
                             "valued":False,"balance_matches":False})
        data["portfolio_mark_value"]=None
        data["portfolio_mark_complete"]=False
        data["open_pnl_mark"]=None
        data["open_mark_complete"]=False
        data["valuation_status"]="STALE"
    # Verified ledger PnL remains available from the last snapshot; freshness is explicit.
    data["pnl_stale"] = bool(not accounting_current and data.get("accounting_verified") is True)
    return data

def _runtime_dust(token,position,metadata):
    """Shared BOT dust policy: a residual the worker closes is never an open BOT position."""
    meta=metadata.get(str(token).lower()) if isinstance(metadata,dict) else None
    try:
        raw=position.get("remaining_quantity")
        if raw is None:
            raw=position.get("token_amount_raw")
        return cfg.is_dust_quantity(raw,int(meta["decimals"]),
            position.get("remaining_cost_basis",position.get("amount_sda")),position.get("last_market_price"))
    except Exception:
        return False

def _symbol(token,fallback=None):
    try:
        return rb._token_label(token,{"symbol":fallback or ""}).split(" — ",1)[0]
    except Exception:
        return fallback or str(token)[:10]

def _read_only_buy_market_quote(token,decimals,wallet):
    """Return a 1 SDA WSDA->token eth_call mark and the actual selected fee tier."""
    import real_trader
    amount_in=10**18
    fee,amount_out_raw,_calldata,_deadline=real_trader.quote_best_live_fee(
        cfg.WSDA_ADDRESS,token,token,wallet,amount_in,value_wei=amount_in)
    amount_out=Decimal(int(amount_out_raw))/(Decimal(10)**int(decimals))
    if amount_out<=0:
        raise ValueError("router returned zero token output")
    return {"price_sda":Decimal(1)/amount_out,"fee_tier":int(fee),
        "quote_amount_sda":1,"quote_side":"BUY_REFERENCE"}


def _read_only_buy_price(token,decimals,wallet):
    return _read_only_buy_market_quote(token,decimals,wallet)["price_sda"]

def _price_holding(holding,wallet,analysis=None):
    """Apply the shared fresh market mark; executable SELL quotes are never used."""
    address=str(holding.get("address") or "").lower()
    symbol=str(holding.get("symbol") or address[:10])
    amount=Decimal(str(holding.get("amount") or 0))
    if address==_WSDA:
        holding.update({"price_sda":Decimal(1),"market_value_sda":amount,
            "price_timestamp":datetime.now(timezone.utc).isoformat(),"price_age_seconds":0,
            "price_stale":False,"price_source":"WSDA 1:1","market_error":None})
        return holding
    from real_market_price import resolve_market_price
    def reference_quote(token):
        quote=_read_only_buy_market_quote(token,int(holding["decimals"]),wallet)
        return {"price_sda":str(quote["price_sda"]),"timestamp":datetime.now(timezone.utc).isoformat(),
            "source":"PinetSwap 1 SDA BUY-side reference quote",
            "quote_amount_sda":1,"fee_tier":quote["fee_tier"]}
    market=resolve_market_price(address,analysis,now=datetime.now(timezone.utc),
        supabase_lookup=rb._newest_supabase_price,reference_quote_lookup=reference_quote)
    if market is not None:
        price=Decimal(str(market["price_sda"]))
        holding.update({"price_sda":price,"market_value_sda":amount*price,
            "price_timestamp":market["timestamp"],"price_age_seconds":market["age_seconds"],
            "price_stale":False,"price_source":market["source"],
            "price_fee_tier":market.get("fee_tier"),"market_error":None})
        return holding
    holding["market_value_sda"]=None
    holding["price_sda"]=None
    holding["price_stale"]=True
    holding["market_error"]="no fresh market trade or live PinetSwap BUY reference quote"
    holding["price_source"]=None
    _log(f"valuation unavailable symbol={symbol} address={address} reason={holding['market_error']}")
    return holding

def _fetch_wallet_snapshot():
    snapshot=_ORIGINAL_FETCH_WALLET_SNAPSHOT(include_prices=False)
    holdings=snapshot.get("holdings") if isinstance(snapshot,dict) else None
    if not isinstance(holdings,list):
        return snapshot
    wallet=str(snapshot.get("wallet_address") or rb._wallet_address()).lower()
    priced=[h for h in holdings if isinstance(h,dict)]
    if priced:
        with ThreadPoolExecutor(max_workers=min(4,len(priced))) as pool:
            updated=list(pool.map(lambda h:_price_holding(h,wallet),priced))
        snapshot["holdings"]=updated
    snapshot["market_valued_count"]=sum(h.get("market_value_sda") is not None for h in priced)
    snapshot["market_complete"]=snapshot["market_valued_count"]==len(priced)
    snapshot["market_total_count"]=len(priced)
    return snapshot

def _verify_trades(state,wallet):
    rows=[x for x in (state.get("trades") or []) if isinstance(x,dict)
          and str(x.get("action") or "").upper() in {"BUY","SELL"}]
    if not rows:
        return []
    def verify(trade):
        try:
            result=rb._verify_trade(trade,wallet)
        except Exception as exc:
            result={"verified":False,"status":"UNVERIFIED","reason":f"{type(exc).__name__}: {str(exc)[:120]}"}
        action=str(trade.get("action") or "").upper()
        record={"trade":trade,**result,"action":action}
        if action=="SELL" and result.get("verified"):
            cost=rb._finite_number(trade.get("cost_sda",trade.get("amount_sda")))
            proceeds=rb._finite_number(result.get("proceeds_sda"))
            record["cost_sda"]=cost
            record["realized_pnl_sda"]=proceeds-cost if proceeds is not None and cost is not None else None
        return record
    with ThreadPoolExecutor(max_workers=min(12,len(rows))) as pool:
        return list(pool.map(verify,rows))

def _tracked_wallet_snapshot(accounting, dashboard=None):
    """Value current bot contracts from the same market source used by SELL V2."""
    expected = {
        str(item.get("token") or "").lower()
        for item in (accounting.get("open_positions") or [])
        if isinstance(item, dict) and item.get("token")
    }
    runtime_positions = {}
    analysis = {}
    metadata = {}
    if dashboard is not None:
        try:
            runtime_state = dashboard.load("real_trade_state.json", {})
            runtime_positions = runtime_state.get("positions", {}) if isinstance(runtime_state, dict) else {}
        except Exception:
            runtime_positions = {}
        try:
            metadata = dashboard.load("token_metadata.json", {})
        except Exception:
            metadata = {}
        try:
            analysis = rb._remote_json(dashboard, "market_analysis.json")
        except Exception:
            try:
                analysis = dashboard.load("market_analysis.json", {})
            except Exception:
                analysis = {}
    if isinstance(runtime_positions, dict):
        for token, position in runtime_positions.items():
            if not isinstance(position, dict):
                continue
            quantity = position.get("remaining_quantity")
            if quantity is None:
                quantity = position.get("token_amount_raw")
            try:
                has_quantity = Decimal(str(quantity)) > 0
            except Exception:
                has_quantity = False
            if has_quantity and not _runtime_dust(token, position, metadata):
                expected.add(str(position.get("token") or token).lower())
    try:
        snapshot = _ORIGINAL_FETCH_WALLET_SNAPSHOT(include_prices=False)
    except Exception as exc:
        return {"native_sda": None, "holdings": [], "token_balances_loaded": False,
                "tracked_expected_count": len(expected), "tracked_missing_contracts": sorted(expected),
                "market_complete": False, "errors": [f"{type(exc).__name__}: {str(exc)[:160]}"]}
    if not isinstance(snapshot, dict):
        snapshot = {}
    all_holdings = snapshot.get("holdings")
    if not isinstance(all_holdings, list):
        all_holdings = []
    wsda_present = any(isinstance(item, dict)
                       and str(item.get("address") or "").lower() == _WSDA
                       for item in all_holdings)
    tracked_addresses = set(expected)
    if wsda_present:
        tracked_addresses.add(_WSDA)
    tracked = [item for item in all_holdings if isinstance(item, dict)
               and str(item.get("address") or "").lower() in tracked_addresses]
    wallet = str(snapshot.get("wallet_address") or rb._wallet_address()).lower()
    if tracked:
        with ThreadPoolExecutor(max_workers=min(4, len(tracked))) as pool:
            tracked = list(pool.map(lambda item: _price_holding(item, wallet, analysis), tracked))
    present = {str(item.get("address") or "").lower() for item in tracked}
    missing = sorted(expected - present)
    valued = sum(item.get("market_value_sda") is not None for item in tracked)
    snapshot["holdings"] = tracked
    snapshot["tracked_expected_count"] = len(tracked_addresses)
    snapshot["tracked_missing_contracts"] = missing
    snapshot["market_valued_count"] = valued
    snapshot["market_complete"] = valued == len(tracked_addresses) and not missing
    snapshot["token_balances_loaded"] = bool(snapshot.get("token_balances_loaded"))
    snapshot["market_price_method"] = "shared scanner/Supabase fresh trade; fallback PinetSwap 1 SDA BUY reference eth_call"
    return snapshot





def _indicative_snapshot_verified(accounting, health):
    """Validate immutable last-verified identity without pretending it is fresh."""
    if not isinstance(accounting, dict) or not isinstance(health, dict):
        return False
    if health.get("schema_version") != 1 or health.get("status") not in {"COMPLETE", "DEGRADED"}:
        return False
    generated_text = accounting.get("generated_at")
    generated = real_accounting_health.timestamp(generated_text)
    if generated is None:
        return False
    now = datetime.now(timezone.utc)
    age = (now - generated).total_seconds()
    if age < 0 or age > 7 * 24 * 60 * 60:
        return False
    if health.get("snapshot_sha256") != real_accounting_health.snapshot_digest(accounting):
        return False
    if health.get("snapshot_generated_at") != generated_text:
        return False
    if health.get("last_verified_generated_at") != generated_text:
        return False
    block = (accounting.get("blockchain_range") or {}).get("latest_block")
    health_block=health.get("last_verified_block")
    try:
        block=int(block,0) if isinstance(block,str) else int(block)
        health_block=int(health_block,0) if isinstance(health_block,str) else int(health_block)
    except (TypeError,ValueError,OverflowError):
        return False
    if block != health_block:
        return False
    updated = real_accounting_health.timestamp(health.get("updated_at"))
    if updated is None or updated < generated:
        return False
    return 0 <= (now - updated).total_seconds() <= 7 * 24 * 60 * 60


def _indicative_snapshot_is_current(accounting, health):
    """A verified snapshot is current only inside the strict wallet freshness window."""
    if not _indicative_snapshot_verified(accounting, health):
        return False
    if health.get("bot_reconciliation_status") != "COMPLETE":
        return False
    if health.get("status") == "DEGRADED" and health.get("latest_rebuild_status") != "IN_PROGRESS":
        return False
    if health.get("latest_rebuild_unresolved_transactions"):
        return False
    generated = real_accounting_health.timestamp(accounting.get("generated_at"))
    updated = real_accounting_health.timestamp(health.get("updated_at"))
    now = datetime.now(timezone.utc)
    return bool(generated and updated
        and 0 <= (now-generated).total_seconds() <= WALLET_SYNC_MAX_AGE_SECONDS
        and 0 <= (now-updated).total_seconds() <= WALLET_SYNC_MAX_AGE_SECONDS)


def _indicative_portfolio_valuation(accounting, positions, health):
    """Value verified balances from fresh indicative marks, never executable SELL quotes."""
    snapshot_current = _indicative_snapshot_is_current(accounting, health)
    snapshot_verified = _indicative_snapshot_verified(accounting, health)
    result = {
        "snapshot_current": snapshot_current,
        "snapshot_verified": snapshot_verified,
        "full_wallet_value": None, "full_wallet_complete": False, "full_wallet_lower_bound": False,
        "bot_portfolio_value": None, "bot_portfolio_complete": False, "bot_portfolio_lower_bound": False,
        "full_wallet_valued_count": 0, "full_wallet_total_count": 0,
        "bot_positions_valued_count": 0, "bot_positions_total_count": len(positions or []),
        "bot_unpriced_assets": [], "unpriced_assets": [],
        "native_balance_verified": False, "native_balance_sda": None,
        "wsda_balance_sda": None, "bot_position_values": {}, "bot_position_prices": {},
    }
    if not snapshot_verified:
        return result

    validation = accounting.get("validation")
    validation = validation if isinstance(validation, dict) else {}
    native_verified = validation.get("native_balance_verified") is True
    try:
        native = Decimal(str(accounting.get("native_balance_sda")))
        if not native.is_finite() or native < 0:
            raise ValueError("invalid native balance")
    except Exception:
        native_verified = False
        native = Decimal(0)
    result["native_balance_verified"] = native_verified
    result["native_balance_sda"] = float(native) if native_verified else None

    valuation = accounting.get("wallet_valuation")
    valuation = valuation if isinstance(valuation, dict) else {}
    raw_assets = [x for x in (valuation.get("wallet_assets") or []) if isinstance(x, dict)]
    assets = []
    seen_contracts = set()
    duplicate_assets = []
    for asset in raw_assets:
        contract = str(asset.get("contract") or "").lower()
        if contract and contract in seen_contracts:
            duplicate_assets.append(str(asset.get("token") or "UNKNOWN"))
            continue
        if contract:
            seen_contracts.add(contract)
        assets.append(asset)
    by_token = {str(x.get("contract") or "").lower(): x for x in assets if x.get("contract")}
    wsda = next((x for x in assets if str(x.get("category") or "").upper() == "WSDA"), None)
    wsda_verified = bool(wsda and wsda.get("balance_verified") is True
                         and wsda.get("decimals_verified") is True)
    try:
        wsda_quantity = Decimal(str(wsda.get("quantity"))) if wsda_verified else Decimal(0)
        if not wsda_quantity.is_finite() or wsda_quantity < 0:
            raise ValueError("invalid WSDA balance")
    except Exception:
        wsda_verified = False
        wsda_quantity = Decimal(0)

    result["wsda_balance_sda"] = float(wsda_quantity) if wsda_verified else None
    base_verified = native_verified and wsda_verified
    full_total = native + wsda_quantity
    full_unpriced = list(duplicate_assets)
    valued_count = 0
    total_count = len(assets)
    bot_asset_unpriced = []
    bot_token_total = Decimal(0)
    manual_total = Decimal(0)
    external_total = Decimal(0)
    dust_total = Decimal(0)
    unclassified_total = Decimal(0)
    manual_unpriced = []
    external_unpriced = []
    dust_unpriced = []
    unclassified_unpriced = []

    def classify_unpriced(asset, token):
        category=str(asset.get("category") or "UNCLASSIFIED").upper()
        non_bot_category=str(asset.get("non_bot_category") or category).upper()
        try:
            bot_quantity=Decimal(str(asset.get("bot_owned_quantity") or "0"))
        except Exception:
            bot_quantity=Decimal(0)
        if category in {"BOT","MIXED"} and bot_quantity>0:
            bot_asset_unpriced.append(token)
        elif category=="DUST":
            dust_unpriced.append(token)
        elif non_bot_category=="MANUAL" or category=="MANUAL":
            manual_unpriced.append(token)
        elif non_bot_category=="EXTERNAL" or category=="EXTERNAL":
            external_unpriced.append(token)
        else:
            unclassified_unpriced.append(token)

    def fresh_mark(asset):
        stamp = asset.get("spot_mark_timestamp") or accounting.get("generated_at")
        parsed = real_accounting_health.timestamp(stamp)
        if parsed is None:
            return None
        mark_age = (datetime.now(timezone.utc) - parsed).total_seconds()
        maximum_age = WALLET_SYNC_MAX_AGE_SECONDS if snapshot_current else 7 * 24 * 60 * 60
        if mark_age < 0 or mark_age > maximum_age:
            return None
        try:
            price = Decimal(str(asset.get("spot_mark_price_sda")))
            if not price.is_finite() or price <= 0:
                return None
            return price
        except Exception:
            return None

    for asset in assets:
        category=str(asset.get("category") or "UNCLASSIFIED").upper()
        token_name=str(asset.get("token") or asset.get("contract") or "UNKNOWN")
        if category == "WSDA":
            if wsda_verified:
                valued_count += 1
            else:
                full_unpriced.append(str(asset.get("token") or "WSDA"))
            continue
        if asset.get("balance_verified") is not True or asset.get("decimals_verified") is not True:
            full_unpriced.append(token_name)
            classify_unpriced(asset,token_name)
            continue
        if asset.get("user_zero_value_classified") is True:
            valued_count += 1
            if category=="DUST":
                dust_total += Decimal(0)
            elif category=="MANUAL":
                manual_total += Decimal(0)
            elif category=="EXTERNAL":
                external_total += Decimal(0)
            continue
        mark = fresh_mark(asset)
        try:
            quantity = Decimal(str(asset.get("quantity")))
            reported_mark_value = Decimal(str(asset.get("spot_mark_value_sda")))
            if (not quantity.is_finite() or quantity < 0
                    or not reported_mark_value.is_finite() or reported_mark_value < 0):
                raise ValueError("invalid indicative balance/value")
        except Exception:
            full_unpriced.append(token_name)
            classify_unpriced(asset,token_name)
            continue
        if mark is None:
            full_unpriced.append(token_name)
            classify_unpriced(asset,token_name)
            continue
        mark_value=quantity*mark
        tolerance=max(Decimal("0.00000001"),abs(mark_value)*Decimal("0.00000001"))
        if abs(reported_mark_value-mark_value)>tolerance:
            full_unpriced.append(token_name)
            classify_unpriced(asset,token_name)
            continue
        full_total += mark_value
        valued_count += 1
        try:
            bot_owned_quantity=Decimal(str(asset.get("bot_owned_quantity") or "0"))
            non_bot_quantity=Decimal(str(asset.get("non_bot_quantity")
                if asset.get("non_bot_quantity") is not None else quantity-bot_owned_quantity))
            if (not bot_owned_quantity.is_finite() or not non_bot_quantity.is_finite()
                    or bot_owned_quantity<0 or non_bot_quantity<0
                    or bot_owned_quantity+non_bot_quantity>quantity+max(Decimal("0.00000001"),quantity*Decimal("0.00000001"))):
                raise ValueError("invalid BOT/non-BOT ownership quantities")
        except Exception:
            bot_owned_quantity=Decimal(0)
            non_bot_quantity=Decimal(0)
            unclassified_total += mark_value
            unclassified_unpriced.append(token_name)
            continue
        if category=="DUST":
            dust_total += mark_value
            if bot_owned_quantity>0:
                unclassified_total += bot_owned_quantity*mark
                unclassified_unpriced.append(token_name)
        else:
            if bot_owned_quantity>0:
                if category in {"BOT","MIXED"}:
                    bot_token_total += bot_owned_quantity*mark
                else:
                    unclassified_total += bot_owned_quantity*mark
                    unclassified_unpriced.append(token_name)
            if non_bot_quantity>0:
                non_bot_category=str(asset.get("non_bot_category") or category).upper()
                if non_bot_category=="MANUAL":
                    manual_total += non_bot_quantity*mark
                elif non_bot_category=="EXTERNAL":
                    external_total += non_bot_quantity*mark
                else:
                    unclassified_total += non_bot_quantity*mark
                    unclassified_unpriced.append(token_name)

    full_unpriced=list(dict.fromkeys(full_unpriced))
    manual_unpriced=list(dict.fromkeys(manual_unpriced))
    external_unpriced=list(dict.fromkeys(external_unpriced))
    dust_unpriced=list(dict.fromkeys(dust_unpriced))
    unclassified_unpriced=list(dict.fromkeys(unclassified_unpriced))
    # Verified native + WSDA balances alone form a valid non-negative lower bound.
    # Do not require a separately priced token before publishing that lower bound.
    full_available = base_verified
    full_wallet_complete = bool(full_available and not full_unpriced
                                and valued_count == total_count)
    result.update({
        "full_wallet_value": float(full_total) if full_available else None,
        "full_wallet_complete": full_wallet_complete,
        "full_wallet_lower_bound": bool(full_available and not full_wallet_complete),
        "full_wallet_valued_count": int(native_verified)+valued_count,
        "full_wallet_total_count": 1+total_count,
        "unpriced_assets": full_unpriced,
    })

    bot_reconciled = (accounting.get("bot_reconciliation_status") == "COMPLETE"
                      and health.get("bot_reconciliation_status") == "COMPLETE")
    bot_positions = [p for p in (positions or [])
                     if isinstance(p, dict) and str(p.get("source") or "BOT").upper() == "BOT"]
    bot_total = native + wsda_quantity
    bot_unpriced = list(bot_asset_unpriced)
    bot_valued = 0
    bot_position_values = {}
    bot_position_prices = {}
    bot_position_tokens = set()
    for position in bot_positions:
        token = str(position.get("token") or "").lower()
        asset = by_token.get(token)
        mark = fresh_mark(asset) if asset else None
        if (not asset or str(asset.get("category") or "").upper() not in {"BOT","MIXED"}
                or asset.get("balance_verified") is not True
                or asset.get("decimals_verified") is not True or mark is None):
            bot_unpriced.append(str(position.get("symbol") or token or "UNKNOWN"))
            continue
        try:
            quantity = Decimal(str(position.get("amount") or position.get("quantity") or "0"))
            wallet_quantity = Decimal(str(asset.get("quantity") or "0"))
            asset_bot_quantity = Decimal(str(asset.get("bot_owned_quantity")))
            tolerance=max(Decimal("0.00000001"),quantity*Decimal("0.00000001"))
            if (not quantity.is_finite() or not wallet_quantity.is_finite()
                    or not asset_bot_quantity.is_finite() or quantity <= 0
                    or wallet_quantity < quantity or abs(asset_bot_quantity-quantity)>tolerance):
                raise ValueError("BOT position quantity does not match confirmed wallet ownership")
        except Exception:
            bot_unpriced.append(str(position.get("symbol") or token or "UNKNOWN"))
            continue
        bot_position_tokens.add(token)
        bot_total += quantity * mark
        bot_valued += 1
        bot_position_values[token] = float(quantity * mark)
        bot_position_prices[token] = float(mark)

    bot_unpriced=list(dict.fromkeys(bot_unpriced))
    for asset in assets:
        category=str(asset.get("category") or "").upper()
        try:
            asset_bot_quantity=Decimal(str(asset.get("bot_owned_quantity") or "0"))
        except Exception:
            asset_bot_quantity=Decimal(0)
        if category in {"BOT","MIXED"} and asset_bot_quantity>0:
            token=str(asset.get("contract") or asset.get("token") or "").lower()
            if token not in bot_position_tokens:
                bot_unpriced.append(str(asset.get("token") or token or "UNKNOWN"))
    bot_unpriced=list(dict.fromkeys(bot_unpriced))
    bot_value_delta=None
    if not bot_unpriced and bot_valued == len(bot_positions):
        bot_value_delta=abs((bot_total-(native+wsda_quantity))-bot_token_total)
        if bot_value_delta>max(Decimal("0.00000001"),abs(bot_token_total)*Decimal("0.00000001")):
            bot_unpriced.append("BOT_OWNERSHIP_VALUE_MISMATCH")
    bot_available = base_verified and bot_reconciled
    bot_portfolio_complete = bool(bot_available and not bot_unpriced
                                  and bot_valued == len(bot_positions))
    result.update({
        "bot_portfolio_value": float(bot_total) if bot_available else None,
        "bot_portfolio_complete": bot_portfolio_complete,
        "bot_portfolio_lower_bound": bool(bot_available and not bot_portfolio_complete),
        "bot_positions_valued_count": bot_valued,
        "bot_positions_total_count": len(bot_positions),
        "bot_unpriced_assets": bot_unpriced,
        "bot_position_values": bot_position_values,
        "bot_position_prices": bot_position_prices,
        "bot_token_value": float(bot_total-(native+wsda_quantity)) if bot_available else None,
        "bot_wallet_token_value": float(bot_token_total),
        "bot_ownership_value_delta": float(bot_value_delta) if bot_value_delta is not None else None,
        "manual_holdings_value": float(manual_total),
        "manual_holdings_complete": not manual_unpriced,
        "manual_unpriced_assets": manual_unpriced,
        "external_holdings_value": float(external_total),
        "external_holdings_complete": not external_unpriced,
        "external_unpriced_assets": external_unpriced,
        "dust_holdings_value": float(dust_total),
        "dust_holdings_complete": not dust_unpriced,
        "dust_unpriced_assets": dust_unpriced,
        "unclassified_holdings_value": float(unclassified_total),
        "unclassified_unpriced_assets": unclassified_unpriced,
    })
    return result


def _build_dashboard_data(dashboard):
    """Render BOT accounting and FULL WALLET valuation as independent scopes."""
    try:
        accounting=dashboard.load("real_accounting_state.json",{})
    except Exception as exc:
        accounting={}
        load_error=f"{type(exc).__name__}: {str(exc)[:180]}"
    else:
        load_error=None
    if not isinstance(accounting,dict) or accounting.get("schema_version")!=1:
        return {"source":"unavailable","load_error":load_error or "real_accounting_state.json missing or unsupported",
            "worker":None,"worker_status":"⚪ UNKNOWN","state":{},"snapshot":{},
            "positions":[],"buy_records":[],"sell_records":[],"buy_count":0,"sell_count":0,
            "unverified_buy_count":0,"unverified_sell_count":0,"closed_count":0,"wins":0,"losses":0,
            "win_rate":None,"average_win":None,"average_loss":None,"average_trade":None,
            "best_trade":None,"worst_trade":None,"best_trade_label":None,"worst_trade_label":None,
            "total_invested":None,"open_value":None,"open_cost":None,"open_pnl":None,
            "open_complete":False,"realized_pnl":None,"realized_partial":True,"total_pnl":None,
            "total_partial":True,"portfolio_value":None,"portfolio_complete":False,
            "portfolio_valued_count":0,"portfolio_total_count":0,"native_sda":None,"holdings":[],
            "bot_reconciliation_status":"INCOMPLETE","bot_unresolved_transactions":[]}
    validation=accounting.get("validation")
    if not isinstance(validation,dict):
        validation={}
    verified=(accounting.get("bot_reconciliation_status")=="COMPLETE"
              and validation.get("router_evidence_verified") is True)
    try:
        accounting_health=rb._remote_json(dashboard,"real_accounting_sync_health.json")
        accounting_health=accounting_health if isinstance(accounting_health,dict) else {}
        _ACCOUNTING_HEALTH.clear()
        _ACCOUNTING_HEALTH.update(accounting_health)
    except Exception as exc:
        _log(f"Accounting rebuild health unavailable: {type(exc).__name__}: {exc}")
        accounting_health={}
    accounting_current=bool(verified and _accounting_is_current(dashboard,accounting))
    try:
        worker=rb._load_worker_status(dashboard)
    except Exception:
        worker=None
    stats=accounting.get("statistics") if isinstance(accounting.get("statistics"),dict) else {}
    complete=str(accounting.get("bot_reconciliation_status") or "INCOMPLETE").upper()=="COMPLETE"
    # The accounting snapshot is FIFO lot-based, while REAL capacity and SELL V2
    # manage one position per token contract. Aggregate all open lots by contract
    # before building dashboard rows so repeated buys do not inflate position count
    # or multiply/understate their cost basis.
    accounting_positions={}
    for lot in accounting.get("open_positions") or []:
        if not isinstance(lot,dict) or not lot.get("token"):
            continue
        token=str(lot.get("token") or "").lower()
        current=accounting_positions.get(token)
        if current is None:
            current=dict(lot)
            current["buy_txs"]=[str(lot.get("buy_tx"))] if lot.get("buy_tx") else []
            current["lot_count"]=1
            accounting_positions[token]=current
            continue
        for field in ("quantity","cost_basis_sda","value_sda","open_pnl_sda"):
            left,right=current.get(field),lot.get(field)
            if left is None or right is None:
                current[field]=None
            else:
                current[field]=str(Decimal(str(left))+Decimal(str(right)))
        if lot.get("buy_tx"):
            current["buy_txs"].append(str(lot.get("buy_tx")))
        current["lot_count"]+=1
        if lot.get("at") and (not current.get("at") or str(lot["at"])<str(current["at"])):
            current["at"]=lot["at"]
    for position in accounting_positions.values():
        cost=rb._finite_number(position.get("cost_basis_sda"))
        pnl=rb._finite_number(position.get("open_pnl_sda"))
        position["pnl_pct"]=(pnl/cost*100 if pnl is not None and cost is not None and cost>0 else None)
    try:
        runtime_state=dashboard.load("real_trade_state.json",{})
    except Exception:
        runtime_state={}
    try:
        metadata=dashboard.load("token_metadata.json",{})
    except Exception:
        metadata={}
    runtime_buy_txs = {
        str(trade.get("tx") or trade.get("tx_hash") or "").lower()
        for trade in (runtime_state.get("trades") or [])
        if isinstance(trade,dict) and str(trade.get("action") or "").upper() in {"BUY","MANUAL_BUY","BUY_RECONCILED"}
    } if isinstance(runtime_state,dict) else set()
    snapshot=_tracked_wallet_snapshot(accounting,dashboard)
    # FULL WALLET is an independent, read-only live balance/market scope. Do not
    # suppress it merely because the bot FIFO accounting snapshot is stale.
    live_wallet_scope={}
    if not accounting_current:
        try:
            live_wallet_snapshot=_fetch_wallet_snapshot()
            live_wallet_scope=rb._live_wallet_scope(live_wallet_snapshot)
        except Exception as exc:
            _log(f"Live FULL WALLET snapshot unavailable: {type(exc).__name__}: {str(exc)[:160]}")
            live_wallet_scope={}
    holdings=snapshot.get("holdings") if isinstance(snapshot.get("holdings"),list) else []
    live_holdings_by_address={str(item.get("address") or "").lower():item
        for item in holdings if isinstance(item,dict) and item.get("address")}
    accounting_valuation=accounting.get("wallet_valuation")
    accounting_valuation=accounting_valuation if isinstance(accounting_valuation,dict) else {}
    wallet_assets=accounting_valuation.get("wallet_assets") or []
    assets_by_address={str(item.get("contract") or "").lower():item for item in wallet_assets
                       if isinstance(item,dict) and item.get("contract")}
    position_source=[(token,position,False) for token,position in accounting_positions.items()]
    positions=[]
    for token,position,is_runtime in position_source:
        if not token: continue
        meta=metadata.get(token,{}) if isinstance(metadata,dict) else {}
        meta=meta if isinstance(meta,dict) else {}
        symbol=str(meta.get("symbol") or position.get("symbol") or "UNKNOWN")
        asset=assets_by_address.get(token,{})
        try:
            quantity=Decimal(str(position.get("quantity") or position.get("amount") or "0"))
            wallet_quantity=Decimal(str(asset.get("quantity") or "0"))
        except Exception:
            quantity=Decimal(0); wallet_quantity=Decimal(0)
        cost=rb._finite_number(position.get("cost_basis_sda"))
        balance_matches=(asset.get("balance_verified") is True
                         and asset.get("decimals_verified") is True
                         and wallet_quantity+Decimal("0.000000000000000001")>=quantity)
        full_token_value=rb._finite_number(asset.get("value_sda"))
        recorded_value=rb._finite_number(position.get("value_sda"))
        allocated_value=None
        if balance_matches and full_token_value is not None and wallet_quantity>0:
            allocated_value=full_token_value*float(quantity/wallet_quantity)
        value=(recorded_value if allocated_value is not None and recorded_value is not None
               and abs(recorded_value-allocated_value)<=1e-6 else None)
        pnl=value-cost if value is not None and cost is not None else None
        pnl_pct=pnl/cost*100 if pnl is not None and cost and cost>0 else None
        price=value/float(quantity) if value is not None and quantity>0 else None
        live_holding=live_holdings_by_address.get(token,{})
        live_market_value=rb._finite_number(live_holding.get("market_value_sda"))
        live_price=rb._finite_number(live_holding.get("price_sda"))
        try:
            live_wallet_quantity=Decimal(str(live_holding.get("amount")
                if live_holding.get("amount") is not None else wallet_quantity))
        except Exception:
            live_wallet_quantity=Decimal(0)
        mark_value=None
        if (accounting_current and snapshot.get("token_balances_loaded") is True
                and live_holding and live_holding.get("price_stale") is not True
                and balance_matches and live_market_value is not None
                and live_wallet_quantity+Decimal("0.000000000000000001")>=quantity
                and live_wallet_quantity>0):
            mark_value=live_market_value*float(quantity/live_wallet_quantity)
        mark_pnl=mark_value-cost if mark_value is not None and cost is not None else None
        mark_pnl_pct=mark_pnl/cost*100 if mark_pnl is not None and cost and cost>0 else None
        mark_price=(live_price if live_price is not None else
                    mark_value/float(quantity) if mark_value is not None and quantity>0 else None)
        runtime_position=(runtime_state.get("positions",{}).get(token,{})
                          if isinstance(runtime_state,dict) else {})
        positions.append({"token":token,"symbol":symbol,"amount":str(quantity),
            "value_sda":value,"cost_sda":cost,"pnl_sda":pnl,"pnl_pct":pnl_pct,
            "price_sda":price,"price_timestamp":accounting.get("generated_at") if value is not None else None,
            "price_age_seconds":None,
            "price_source":"PinetSwap full-balance SELL-side eth_call" if value is not None else None,
            "indicative_value_sda":rb._finite_number(position.get("indicative_value_sda")),
            "indicative_price_sda":rb._finite_number(position.get("market_price_sda")),
            "mark_value_sda":mark_value,"mark_pnl_sda":mark_pnl,"mark_pnl_pct":mark_pnl_pct,
            "mark_price_sda":mark_price,
            "mark_price_source":live_holding.get("price_source") if mark_value is not None else None,
            "mark_price_timestamp":live_holding.get("price_timestamp") if mark_value is not None else None,
            "mark_price_age_seconds":live_holding.get("price_age_seconds") if mark_value is not None else None,
            "source":(runtime_position.get("source") or
                      ("MANUAL" if str(position.get("buy_tx") or "").lower() not in runtime_buy_txs else "BOT")),
            "sell_management_enabled":runtime_position.get("sellManagementEnabled",True),
            "valued":value is not None,"balance_matches":balance_matches,"buy_verified":True})
    accounting_native=rb._finite_number(accounting.get("native_balance_sda"))
    accounting_full_wallet=rb._finite_number(accounting.get("wallet_value_sda"))
    valuation_method=accounting.get("wallet_value_method") or accounting_valuation.get("valuation_method")
    valuation_method_verified=valuation_method=="FULL_BALANCE_SELL_QUOTE"
    accounting_unpriced=[item for item in (accounting_valuation.get("unpriced_assets") or [])
                         if isinstance(item,dict)]
    accounting_complete=accounting.get("wallet_value_complete") is True
    bot_unpriced=[{"token":p.get("symbol") or "UNKNOWN","contract":p.get("token"),
                   "quantity":p.get("quantity"),"valuation_status":"UNAVAILABLE"}
                  for p in (accounting.get("open_positions") or [])
                  if isinstance(p,dict) and p.get("value_sda") is None]
    bot_portfolio_raw=rb._finite_number(accounting.get("bot_portfolio_value_sda"))
    bot_portfolio_complete=(accounting.get("bot_portfolio_value_complete") is True
                            and valuation_method_verified)
    if accounting_current:
        native=accounting_native
        full_wallet_value=accounting_full_wallet if valuation_method_verified else None
        full_wallet_complete=bool(valuation_method_verified and accounting_complete)
        portfolio_complete=bool(bot_portfolio_complete and complete
                                and all(p.get("value_sda") is not None for p in positions))
        portfolio=bot_portfolio_raw if valuation_method_verified else None
        portfolio_token_value=sum(Decimal(str(p.get("value_sda"))) for p in positions
                                  if p.get("value_sda") is not None)
        portfolio_total_count=1+len(positions)+int(any(x.get("category")=="WSDA" for x in wallet_assets))
        portfolio_valued_count=(1+sum(p.get("value_sda") is not None for p in positions)
                                +int(any(x.get("category")=="WSDA" and x.get("valuation_status")=="VERIFIED"
                                         for x in wallet_assets)))
        full_wallet_total_count=1+int(accounting_valuation.get("total_assets_count") or 0)
        full_wallet_valued_count=1+int(accounting_valuation.get("indicative_valued_assets_count",
            accounting_valuation.get("valued_assets_count")) or 0)
    else:
        native=None
        full_wallet_value=None; full_wallet_complete=False
        portfolio=None; portfolio_complete=False; portfolio_token_value=None
        portfolio_total_count=len(accounting_positions)+1; portfolio_valued_count=0
        full_wallet_total_count=0; full_wallet_valued_count=0
    runtime_positions=runtime_state.get("positions",{}) if isinstance(runtime_state,dict) else {}
    runtime_open_count=sum(1 for token,item in runtime_positions.items()
        if isinstance(item,dict) and not _runtime_dust(token,item,metadata)
        and rb._finite_number(item.get("remaining_quantity",item.get("token_amount_raw"))) is not None
        and rb._finite_number(item.get("remaining_quantity",item.get("token_amount_raw")))>0)
    runtime_positions_match=(isinstance(runtime_positions,dict) and runtime_open_count==len(positions))
    real_positions_verified=bool(accounting_current and complete and runtime_positions_match
        and all(p.get("balance_matches") is True for p in positions))
    capacity_max_positions=int((worker or {}).get("real_max_open_positions") or cfg.MAX_OPEN_POSITIONS)
    capacity_cap_sda=float((worker or {}).get("real_capital_cap_sda") or cfg.TRADING_WALLET_CAPITAL_SDA)
    capacity_buy_sda=float((worker or {}).get("real_buy_size_sda") or cfg.position_sda())
    pending_buys=(runtime_state.get("pending_buys") or {}) if isinstance(runtime_state,dict) else {}
    try:
        deployed_open_sda=float(real_trader.deployed_cost_basis({
            "positions":runtime_positions if isinstance(runtime_positions,dict) else {},
            "pending_buys":{},
        }))
        pending_buy_sda=float(real_trader.deployed_cost_basis({
            "positions":{}, "pending_buys":pending_buys if isinstance(pending_buys,dict) else {},
        }))
    except Exception:
        deployed_open_sda=None
        pending_buy_sda=None
    capacity_verified=bool(real_positions_verified and accounting_current
                            and (worker or {}).get("syncStatus")=="FRESH"
                            and native is not None and deployed_open_sda is not None
                            and pending_buy_sda is not None)
    available_capital_sda=(max(0.0,min(capacity_cap_sda-deployed_open_sda-pending_buy_sda,native))
                           if capacity_verified else None)
    buy_records=[{"symbol":x.get("symbol") or "UNKNOWN","at":x.get("at"),
        "invested_sda":rb._finite_number(x.get("invested_sda")),"tx":x.get("tx"),
        "token":str(x.get("contract") or "").lower()}
        for x in (accounting.get("buy_transactions") or [])
        if isinstance(x,dict) and (
            str(x.get("symbol") or "").upper()!="PINE"
            or str(x.get("tx") or "").lower() in runtime_buy_txs)]
    buy_records.sort(key=lambda x:str(x.get("at") or ""),reverse=True)
    unresolved=accounting.get("bot_unresolved_transactions") or []
    buy_values=[x["invested_sda"] for x in buy_records]
    open_values=[x["value_sda"] for x in positions if x["value_sda"] is not None]
    open_costs=[x["cost_sda"] for x in positions if x["cost_sda"] is not None]
    live_open_pnl=sum(x["pnl_sda"] for x in positions if x["pnl_sda"] is not None) if positions and all(x["pnl_sda"] is not None for x in positions) else None
    live_open_value=sum(open_values) if open_values else 0.0
    live_open_cost=sum(open_costs) if open_costs else 0.0
    live_open_complete=complete and len(positions)>0 and all(x["value_sda"] is not None and x["pnl_sda"] is not None for x in positions)
    live_mark_open_complete=bool(
        accounting_current and snapshot.get("token_balances_loaded") is True
        and snapshot.get("market_complete") is True and len(positions)>0
        and all(x.get("mark_value_sda") is not None and x.get("mark_pnl_sda") is not None
                for x in positions))
    live_mark_open_value=(sum(float(x["mark_value_sda"]) for x in positions)
                          if live_mark_open_complete else None)
    live_mark_open_pnl=(sum(float(x["mark_pnl_sda"]) for x in positions)
                        if live_mark_open_complete else None)
    wsda_balance_sda=(next((x.get("quantity") for x in wallet_assets
        if isinstance(x,dict) and x.get("category")=="WSDA"
        and x.get("balance_verified") is True and x.get("decimals_verified") is True),None)
        if accounting_current else None)
    wsda_mark_balance=rb._finite_number(wsda_balance_sda)
    portfolio_mark_complete=bool(live_mark_open_complete and native is not None
                                  and wsda_mark_balance is not None)
    portfolio_mark_value=(native+wsda_mark_balance+live_mark_open_value
                          if portfolio_mark_complete else None)
    indicative_valuation=_indicative_portfolio_valuation(accounting,positions,accounting_health)
    for position in positions:
        token = str(position.get("token") or "").lower()
        position["indicative_value_sda"] = indicative_valuation["bot_position_values"].get(token)
        position["indicative_price_sda"] = indicative_valuation["bot_position_prices"].get(token)
    # Indicative marks never replace executable SELL-side accounting or the
    # authoritative PnL used by SELL V2.
    # One realized/open/total source for main, SELL history and PnL statistics.
    pnl_model=real_pnl_stats.build_pnl_model(accounting,runtime_state if isinstance(runtime_state,dict) else {},
        live_open_pnl,live_open_complete)
    sell_records=[{"symbol":e["symbol"],"at":e["at"],
        "proceeds_sda":float(e["proceeds"]) if e["proceeds"] is not None else None,
        "cost_sda":float(e["cost"]) if e["cost"] is not None else None,
        "pnl_sda":float(e["pnl"]),"tx":e["tx"],"verified":True}
        for e in sorted(pnl_model["events"],key=lambda e:(e["at_utc"],str(e["tx"])),reverse=True)]
    realized_pnl=float(pnl_model["realized"])
    best=stats.get("best_trade") if isinstance(stats.get("best_trade"),dict) else {}
    worst=stats.get("worst_trade") if isinstance(stats.get("worst_trade"),dict) else {}
    worker_sell_flag=str((worker or {}).get("real_sell_protection") or "UNKNOWN").upper()
    try:
        worker_sell_evaluated=int((worker or {}).get("real_positions_evaluated"))
        worker_sell_total=int((worker or {}).get("real_positions_total"))
    except (TypeError, ValueError, OverflowError):
        worker_sell_evaluated=worker_sell_total=0
    sell_strategy_ready=(isinstance(runtime_state,dict)
        and runtime_state.get("sell_strategy_version")=="swing_v2"
        and runtime_state.get("sell_strategy_migration_complete") is True)
    sell_health_fresh=(
        real_accounting_health.worker_ready(worker,datetime.now(timezone.utc),SELL_HEALTH_MAX_AGE_SECONDS)
        and _worker_timestamp_fresh((worker or {}).get("last_real_sell_evaluation_at"), SELL_HEALTH_MAX_AGE_SECONDS)
    )
    if not sell_strategy_ready or not sell_health_fresh:
        real_sell_status="UNVERIFIED"
    elif worker_sell_flag in {"FAILING","DEGRADED"}:
        real_sell_status="DEGRADED"
    elif worker_sell_flag=="ACTIVE" and worker_sell_total>0 and worker_sell_evaluated==worker_sell_total:
        real_sell_status="ACTIVE"
    else:
        real_sell_status="UNVERIFIED"
    data={"source":"blockchain_fifo","load_error":None,"worker":worker,
        "worker_status":rb._status(worker),"state":accounting,
        "runtime_state":runtime_state if isinstance(runtime_state,dict) else {},"snapshot":snapshot,
        "positions":positions,"buy_records":buy_records,"sell_records":sell_records,
        "buy_count":len(buy_records),
        "sell_count":int(stats.get("matched_sells_count") or len(sell_records)),
        "unverified_buy_count":0,"unverified_sell_count":len(unresolved),
        "closed_count":int(stats.get("matched_sells_count") or len(sell_records)),
        "wins":int(stats.get("wins") or 0),"losses":int(stats.get("losses") or 0),
        "win_rate":rb._finite_number(stats.get("win_rate_pct")),
        "average_win":rb._finite_number(stats.get("average_win_sda")),
        "average_loss":rb._finite_number(stats.get("average_loss_sda")),
        "average_trade":rb._finite_number(stats.get("average_trade_sda")),
        "best_trade":rb._finite_number(best.get("net_pnl_sda")),
        "worst_trade":rb._finite_number(worst.get("net_pnl_sda")),
        "best_trade_label":best.get("symbol"),"worst_trade_label":worst.get("symbol"),
        "total_invested":sum(buy_values) if buy_values and all(x is not None for x in buy_values) else None,
        "open_value":live_open_value,
        "open_cost":live_open_cost,
        "open_pnl":live_open_pnl if complete and live_open_complete else None,
        "open_complete":bool(complete and live_open_complete),
        "realized_pnl":realized_pnl if verified and complete else None,
        "realized_partial":bool(pnl_model["realized_partial"] or not verified or not complete),
        "total_pnl":(realized_pnl+live_open_pnl) if verified and complete and live_open_complete
                    and live_open_pnl is not None and realized_pnl is not None else None,
        "total_partial":bool(pnl_model["realized_partial"] or not verified or not complete or not live_open_complete),
        "last_verified_open_pnl":live_open_pnl if verified and complete and live_open_pnl is not None else None,
        "last_verified_realized_pnl":realized_pnl if verified and complete else None,
        "last_verified_total_pnl":(realized_pnl+live_open_pnl) if verified and complete
                    and live_open_pnl is not None and realized_pnl is not None else None,
        "portfolio_value":portfolio,"portfolio_complete":portfolio_complete,
        "indicative_snapshot_verified":indicative_valuation["snapshot_verified"],
        "indicative_full_wallet_value":indicative_valuation["full_wallet_value"],
        "indicative_full_wallet_complete":indicative_valuation["full_wallet_complete"],
        "indicative_full_wallet_lower_bound":indicative_valuation["full_wallet_lower_bound"],
        "indicative_bot_portfolio_value":indicative_valuation["bot_portfolio_value"],
        "indicative_bot_portfolio_complete":indicative_valuation["bot_portfolio_complete"],
        "indicative_bot_portfolio_lower_bound":indicative_valuation["bot_portfolio_lower_bound"],
        "indicative_bot_unpriced_assets":indicative_valuation["bot_unpriced_assets"],
        "indicative_bot_unpriced_count":len(indicative_valuation["bot_unpriced_assets"]),
        "indicative_wsda_sda":indicative_valuation["wsda_balance_sda"],
        "indicative_bot_positions_valued_count":indicative_valuation["bot_positions_valued_count"],
        "indicative_bot_positions_total_count":indicative_valuation["bot_positions_total_count"],
        "indicative_full_wallet_valued_count":indicative_valuation["full_wallet_valued_count"],
        "indicative_full_wallet_total_count":indicative_valuation["full_wallet_total_count"],
        "indicative_unpriced_assets":indicative_valuation["unpriced_assets"],
        "indicative_valuation_status":("UNVERIFIED" if not indicative_valuation["snapshot_verified"]
            else "COMPLETE" if indicative_valuation["full_wallet_complete"] else "PARTIAL"),
        "native_balance_verified":indicative_valuation["native_balance_verified"],
        "indicative_snapshot_current":indicative_valuation["snapshot_current"],
        "indicative_native_sda":indicative_valuation["native_balance_sda"],
        "portfolio_mark_value":portfolio_mark_value,
        "portfolio_mark_complete":portfolio_mark_complete,
        "open_pnl_mark":live_mark_open_pnl,
        "open_mark_complete":live_mark_open_complete,
        "portfolio_mark_method":snapshot.get("market_price_method"),
        "portfolio_valued_count":portfolio_valued_count,"portfolio_total_count":portfolio_total_count,
        "portfolio_unpriced_assets":list(bot_unpriced),
        "portfolio_unpriced_count":len(bot_unpriced),
        "portfolio_token_value":portfolio_token_value,"portfolio_missing_contracts":[],
        "portfolio_unpriced_assets":bot_unpriced,"portfolio_unpriced_count":len(bot_unpriced),
        "full_wallet_value":full_wallet_value,"full_wallet_complete":full_wallet_complete,
        "live_wallet_value":rb._finite_number(live_wallet_scope.get("value_sda")),
        "live_wallet_value_sda":rb._finite_number(live_wallet_scope.get("value_sda")),
        "live_wallet_complete":live_wallet_scope.get("complete") is True,
        "live_wallet_lower_bound":live_wallet_scope.get("lower_bound") is True,
        "live_wallet_native_sda":rb._finite_number(live_wallet_scope.get("native_sda")),
        "live_wallet_wsda":rb._finite_number(live_wallet_scope.get("wsda")),
        "live_wallet_token_value_sda":rb._finite_number(live_wallet_scope.get("token_value_sda")),
        "live_wallet_balances_complete":live_wallet_scope.get("balances_complete") is True,
        "live_wallet_unpriced_tokens":list(live_wallet_scope.get("unpriced_tokens") or []),
        "full_wallet_lower_bound":bool(accounting_current and valuation_method_verified
             and accounting.get("wallet_value_lower_bound") is True),
        "bot_portfolio_lower_bound":bool(accounting_current and valuation_method_verified
             and accounting.get("bot_portfolio_value_lower_bound") is True),
        "full_wallet_valued_count":full_wallet_valued_count,"full_wallet_total_count":full_wallet_total_count,
        "full_wallet_unpriced_assets":accounting_unpriced,"full_wallet_unpriced_count":len(accounting_unpriced),
        "valuation_method":valuation_method,
        "valuation_status":("STALE" if not accounting_current else
            "UNVERIFIED" if not valuation_method_verified else
            "FRESH" if full_wallet_complete else "PARTIAL"),
        "wsda_balance_sda":wsda_balance_sda,
        "native_sda":native,"holdings":holdings,
        "bot_reconciliation_status":accounting.get("bot_reconciliation_status"),
        "bot_unresolved_transactions":unresolved,"pnl_model":pnl_model,
        "max_positions":capacity_max_positions,
        "real_positions_verified":real_positions_verified,
        "real_capacity_verified":capacity_verified,
        "real_capital_deployed_sda":deployed_open_sda,
        "real_pending_buy_reservations":len(pending_buys) if isinstance(pending_buys,dict) else None,
        "real_pending_buy_capital_sda":pending_buy_sda,
        "real_capital_cap_sda":capacity_cap_sda,
        "real_capital_available_sda":available_capital_sda,
        "real_buy_size_sda":capacity_buy_sda,
        "capacity_status":("POSITION LIMIT" if real_positions_verified
            and sum(1 for p in positions if str(p.get("source") or "").upper()=="BOT")>=capacity_max_positions
            else "UNVERIFIED"),
        "real_sell_status":real_sell_status,
        "accounting_verified":verified,"accounting_current":accounting_current,
        "accounting_generated_at":accounting.get("generated_at"),
        "accounting_last_verified_generated_at":accounting_health.get("last_verified_generated_at"),
        "accounting_latest_rebuild_status":accounting_health.get("latest_rebuild_status"),
        "accounting_latest_rebuild_attempt_at":accounting_health.get("latest_rebuild_attempt_at"),
        "accounting_health_status":accounting_health.get("status"),
        "accounting_sync_health":dict(accounting_health),
        "accounting_bot_reconciliation_status":accounting_health.get(
            "bot_reconciliation_status", accounting.get("bot_reconciliation_status", "UNKNOWN")),
        "accounting_full_wallet_reconciliation_status":accounting_health.get(
            "full_wallet_reconciliation_status", "UNKNOWN"),
        "accounting_wallet_value_complete":accounting_health.get("wallet_value_complete"),
        "accounting_latest_rebuild_failure_reason":accounting_health.get("latest_rebuild_failure_reason")}
    if not verified:
        # Never render an unverified snapshot's financial values or trade totals as authoritative.
        data.update(realized_pnl=None, open_pnl=None, total_pnl=None, pnl_model=None,
            open_value=None, open_cost=None, open_complete=False, realized_partial=True,
            total_partial=True, portfolio_value=None, portfolio_complete=False,
            full_wallet_value=None,full_wallet_complete=False,native_sda=None,
            capacity_status="UNVERIFIED",valuation_status="UNVERIFIED",
            total_invested=None, buy_count=0, sell_count=0, closed_count=0, wins=0, losses=0,
            win_rate=None, average_win=None, average_loss=None, average_trade=None,
            best_trade=None, worst_trade=None, best_trade_label=None, worst_trade_label=None,
            unverified_buy_count=len(accounting.get("buy_transactions") or []),
            unverified_sell_count=len(accounting.get("sell_transactions") or []))
        data["buy_records"]=[]
        data["sell_records"]=[]
        data["portfolio_mark_value"]=None
        data["portfolio_mark_complete"]=False
        data["open_pnl_mark"]=None
        data["open_mark_complete"]=False
        for position in data.get("positions") or []:
            position["value_sda"]=None
            position["pnl_sda"]=None
            position["pnl_pct"]=None
            position["mark_value_sda"]=None
            position["mark_pnl_sda"]=None
            position["mark_pnl_pct"]=None
            position["mark_price_sda"]=None
            position["mark_price_source"]=None
    return (_use_last_verified_values(data, accounting_current=accounting_current)
            if verified and (not accounting_current or not live_open_complete) else data)

def _get_data(dashboard,refresh=False,cache_only=False):
    now=time.monotonic()
    if not refresh and _CACHE.get("data") is not None:
        if now-float(_CACHE.get("at") or 0)<=_CACHE_TTL:
            data=_CACHE["data"]
            if data.get("accounting_verified"):
                current=_accounting_is_current(dashboard,data["state"])
                if data.get("accounting_current") and not current:
                    return _use_last_verified_values(data)
                if current and not data.get("accounting_current") and not cache_only:
                    return _get_data(dashboard,refresh=True)
            return data
    if cache_only:
        return None
    data=_build_dashboard_data(dashboard)
    _CACHE.update({"at":time.monotonic(),"data":data})
    return data

def _main_keyboard():
    return {"inline_keyboard":[
        [{"text":"📊 Portfolio","callback_data":"REAL_BOT_PORTFOLIO"}],
        [{"text":"🎯 SELL V2","callback_data":"REAL_BOT_SELL_V2"}],
        [{"text":"🟢 BUY","callback_data":"REAL_BOT_BUY"},{"text":"🔴 SELL","callback_data":"REAL_BOT_SELL"}],
        [{"text":"📈 Statistics","callback_data":"REAL_BOT_STATS"},{"text":"📈 PnL statistika","callback_data":"REAL_BOT_PNL"}],
        [{"text":"🔄 Refresh","callback_data":"REAL_BOT_REFRESH"},{"text":"⬅️ Back","callback_data":"MAIN"}],
    ]}

PNL_VIEWS={"pnl","pnl_daily","pnl_weekly","pnl_monthly"}

def _pnl_keyboard(view):
    if view=="pnl":
        return {"inline_keyboard":[
            [{"text":"📅 Daily","callback_data":"REAL_BOT_PNL_DAILY"},
             {"text":"📆 Weekly","callback_data":"REAL_BOT_PNL_WEEKLY"}],
            [{"text":"🗓 Monthly","callback_data":"REAL_BOT_PNL_MONTHLY"}],
            [{"text":"⬅️ REAL Menu","callback_data":"REAL_BOT_BACK"}]]}
    return {"inline_keyboard":[
        [{"text":"⬅️ PnL statistika","callback_data":"REAL_BOT_PNL"}],
        [{"text":"⬅️ REAL Menu","callback_data":"REAL_BOT_BACK"}]]}

def _submenu_keyboard(view):
    if view in PNL_VIEWS:
        return _pnl_keyboard(view)
    rows=[]
    if view=="portfolio":
        rows.append([{"text":"🔄 Refresh","callback_data":"REAL_BOT_PORTFOLIO_REFRESH"}])
        rows.append([{"text":"🔎 Valuation diagnostics","callback_data":"REAL_BOT_PORTFOLIO_DIAGNOSTICS"}])
    elif view=="portfolio_diagnostics":
        rows.append([{"text":"⬅️ REAL Portfolio","callback_data":"REAL_BOT_PORTFOLIO"}])
    elif view=="sell_v2":
        rows.append([{"text":"🔄 Refresh","callback_data":"REAL_BOT_SELL_V2_REFRESH"}])
    rows.append([{"text":"⬅️ REAL Menu","callback_data":"REAL_BOT_BACK"}])
    return {"inline_keyboard":rows}

def _fmt(value,signed=False):
    if value is None:return "N/A"
    return f"{float(value):+.2f}" if signed else f"{float(value):.2f}"

def _capacity_presentation_lines(data):
    verified=data.get("real_capacity_verified") is True
    positions=data.get("positions") or []
    bot_positions=[p for p in positions if str(p.get("source") or "").upper()=="BOT"]
    maximum=int(data.get("max_positions") or cfg.MAX_OPEN_POSITIONS)
    position_line=(f"REAL positions: {len(bot_positions)}/{maximum}" if data.get("real_positions_verified")
                   else "REAL positions: UNVERIFIED")
    if verified:
        deployed=rb._finite_number(data.get("real_capital_deployed_sda"))
        pending=rb._finite_number(data.get("real_pending_buy_capital_sda"))
        cap=rb._finite_number(data.get("real_capital_cap_sda"))
        available=rb._finite_number(data.get("real_capital_available_sda"))
        capital_line=(f"REAL capital: {deployed:.2f} / {cap:.2f} SDA"
                      if deployed is not None and cap is not None else "REAL capital: UNVERIFIED")
        pending_line=(f"Pending BUY: {pending:.2f} SDA" if pending is not None else "Pending BUY: UNVERIFIED")
        available_line=(f"Available capital: {available:.2f} SDA"
                        if available is not None else "Available capital: UNVERIFIED")
    else:
        capital_line="REAL capital: UNVERIFIED"
        pending_line="Pending BUY: UNVERIFIED"
        available_line="Available capital: UNVERIFIED"
    buy_size=rb._finite_number(data.get("real_buy_size_sda"))
    next_line=f"Next BUY: {buy_size:.2f} SDA" if buy_size is not None else "Next BUY: UNVERIFIED"
    return [position_line,capital_line,pending_line,available_line,next_line,
            "REAL admission: UNVERIFIED" if not verified else "REAL admission: CAPACITY VERIFIED; signal gates still apply"]


def _main_text(data):
    status=data.get("worker_status") or "⚪ UNKNOWN"
    status_icon=("🟠" if "BUY DATA DEGRADED" in status else
                 "🟢" if "LIVE" in status else ("🟡" if "DRY RUN" in status else "🔴"))
    def scoped_value(value,complete,lower_bound):
        if value is None:return "PARTIAL / UNVERIFIED"
        if complete:return f"{value:.2f} SDA"
        if lower_bound:return f"≥{value:.2f} SDA (partial)"
        return "PARTIAL / UNVERIFIED"
    snapshot_verified=data.get("indicative_snapshot_verified") is True
    snapshot_current=data.get("indicative_snapshot_current") is True
    freshness="STALE · " if snapshot_verified and not snapshot_current else ""
    full_wallet=scoped_value(
        data.get("indicative_full_wallet_value") if snapshot_verified else data.get("full_wallet_value"),
        data.get("indicative_full_wallet_complete") if snapshot_verified else data.get("full_wallet_complete"),
        data.get("indicative_full_wallet_lower_bound") if snapshot_verified else data.get("full_wallet_lower_bound"))
    if full_wallet!="PARTIAL / UNVERIFIED":
        full_wallet=f"{freshness}{full_wallet}"
    live_wallet_available=bool(
        not data.get("accounting_current")
        and data.get("live_wallet_lower_bound") is True
        and data.get("live_wallet_value") is not None)
    if live_wallet_available:
        live_total=data.get("live_wallet_value")
        unpriced_tokens=data.get("live_wallet_unpriced_tokens") or []
        if live_total is not None and data.get("live_wallet_complete"):
            full_wallet=f"{live_total:.2f} SDA (live estimate)"
        elif live_total is not None and data.get("live_wallet_lower_bound"):
            suffix=f"; {len(unpriced_tokens)} unpriced" if unpriced_tokens else ""
            full_wallet=f"≥{live_total:.2f} SDA (live lower bound{suffix})"
        else:
            full_wallet="PARTIAL / UNVERIFIED"
    bot_portfolio=scoped_value(
        data.get("indicative_bot_portfolio_value") if snapshot_verified else data.get("portfolio_value"),
        data.get("indicative_bot_portfolio_complete") if snapshot_verified else data.get("portfolio_complete"),
        data.get("indicative_bot_portfolio_lower_bound") if snapshot_verified else data.get("bot_portfolio_lower_bound"))
    if bot_portfolio!="PARTIAL / UNVERIFIED":
        bot_portfolio=f"{freshness}{bot_portfolio}"
    full_unpriced=int((data.get("indicative_full_wallet_unpriced_count") if snapshot_verified
                       else data.get("full_wallet_unpriced_count")) or 0)
    if full_unpriced:full_wallet+=f" • {full_unpriced} unpriced"
    total=f"{_fmt(data.get('total_pnl'),signed=True)} SDA"
    if data.get("total_pnl") is not None and data.get("total_partial"):total+=" (partial)"
    realized=f"{_fmt(data.get('realized_pnl'),signed=True)} SDA"
    if data.get("realized_partial") and data.get("realized_pnl") is not None:realized+=" (partial)"
    if data.get("realized_pnl_stale") and data.get("realized_pnl") is not None:realized="STALE · "+realized
    sell_status=str(data.get("real_sell_status") or "UNVERIFIED").upper()
    sell_icon="🟢" if sell_status=="ACTIVE" else "🟡" if sell_status=="DEGRADED" else "⚪"
    open_pnl=f"{_fmt(data.get('open_pnl'),signed=True)} SDA"
    if data.get("open_pnl") is not None and not data.get("open_complete"):open_pnl+=" (partial)"
    accounting_label=("CURRENT VERIFIED" if data.get("accounting_current") and data.get("accounting_verified") else
                      "LAST VERIFIED / STALE" if data.get("accounting_verified") else "UNVERIFIED")
    lines=[
        f"🤖 REAL TRADING {status_icon}",
        f"🧾 BOT accounting: {accounting_label}",
        f"🌐 FULL WALLET: {full_wallet}",
        f"🤖 BOT PORTFOLIO: {bot_portfolio}",
        f"💵 Native SDA: {_fmt(data.get('live_wallet_native_sda') if live_wallet_available else data.get('native_sda'))} SDA",
        f"🪙 WSDA: {_fmt(data.get('live_wallet_wsda') if live_wallet_available else data.get('wsda_balance_sda'))} SDA",
        (f"📦 Tokeny: {_fmt(data.get('live_wallet_token_value_sda'))} SDA"
         + (" (priced subtotal)" if not data.get("live_wallet_complete") else ""))
        if live_wallet_available and data.get("live_wallet_balances_complete") else
        ("📦 Tokeny: N/A (wallet balances unavailable)" if live_wallet_available else None),
        f"📈 BOT PnL: {total}" if data.get("total_pnl") is not None else "📈 BOT PnL: N/A",
        f"   Realized: {realized} • Unrealized: {open_pnl}",
        *_capacity_presentation_lines(data),
        f"🚫 REAL capacity: {data.get('capacity_status') or 'UNVERIFIED'}",
        f"{sell_icon} REAL SELL: {sell_status}",
        f"🔗 FULL WALLET reconciliation: {data.get('accounting_full_wallet_reconciliation_status') or 'UNKNOWN'}",
        f"💠 Valuation: {data.get('valuation_status') or 'UNVERIFIED'}",
    ]
    if data.get("portfolio_mark_value") is not None and not data.get("portfolio_complete"):
        lines.insert(4,f"🧭 BOT PORTFOLIO MARK: ≈{_fmt(data.get('portfolio_mark_value'))} SDA (indicative)")
    if data.get("open_pnl_mark") is not None and data.get("open_pnl") is None:
        lines.insert(8,f"   Indicative open PnL: {_fmt(data.get('open_pnl_mark'),signed=True)} SDA")
    lines=[line for line in lines if line is not None]
    return "\n".join(lines)

def _portfolio_text(data):
    lines=["📊 REAL PORTFOLIO"]
    snapshot_verified=data.get("indicative_snapshot_verified") is True
    snapshot_current=data.get("indicative_snapshot_current") is True
    stale=snapshot_verified and not snapshot_current
    freshness="STALE · " if stale else ""
    full=(data.get("indicative_full_wallet_value") if snapshot_verified else data.get("full_wallet_value"))
    full_complete=(data.get("indicative_full_wallet_complete") if snapshot_verified else data.get("full_wallet_complete"))
    full_lower=(data.get("indicative_full_wallet_lower_bound") if snapshot_verified else data.get("full_wallet_lower_bound"))
    if full is None:
        lines.append("🌐 FULL WALLET: PARTIAL / UNVERIFIED")
    else:
        prefix="≥" if not full_complete and full_lower else ""
        qualifier="" if full_complete else (" (partial lower bound)" if full_lower else " (partial / unverified)")
        lines.append(f"🌐 FULL WALLET: {freshness}{prefix}{full:.4f} SDA{qualifier}")
    bot=(data.get("indicative_bot_portfolio_value") if snapshot_verified else data.get("portfolio_value"))
    bot_complete=(data.get("indicative_bot_portfolio_complete") if snapshot_verified else data.get("portfolio_complete"))
    bot_lower=(data.get("indicative_bot_portfolio_lower_bound") if snapshot_verified else data.get("bot_portfolio_lower_bound"))
    if bot is None:
        lines.append("🤖 BOT PORTFOLIO: PARTIAL / UNVERIFIED")
    else:
        prefix="≥" if not bot_complete and bot_lower else ""
        qualifier="" if bot_complete else (" (partial lower bound)" if bot_lower else " (partial / unverified)")
        lines.append(f"🤖 BOT PORTFOLIO: {freshness}{prefix}{bot:.4f} SDA{qualifier}")
    mark=data.get("portfolio_mark_value")
    if mark is not None and not data.get("portfolio_complete"):
        lines.append(f"🧭 BOT PORTFOLIO MARK: ≈{mark:.4f} SDA (indicative)")
    if data.get("open_pnl_mark") is not None and data.get("open_pnl") is None:
        lines.append(f"📈 Indicative open PnL: {data['open_pnl_mark']:+.2f} SDA")
    native=(data.get("indicative_native_sda") if snapshot_verified else data.get("native_sda"))
    wsda=(data.get("indicative_wsda_sda") if snapshot_verified else data.get("wsda_balance_sda"))
    lines.append(f"💵 Native SDA: {freshness}{native:.4f} SDA" if native is not None else "💵 Native SDA: UNVERIFIED")
    lines.append(f"🪙 WSDA: {freshness}{_fmt(wsda)} SDA")
    lines += [""] + _capacity_presentation_lines(data)
    lines += ["","Last verified BOT positions" if stale else "Verified open BOT positions"]
    for p in data.get("positions") or []:
        value,pnl=p.get("value_sda"),p.get("pnl_sda")
        if value is None:
            indicative=p.get("indicative_value_sda")
            if indicative is None and not stale:
                indicative=p.get("mark_value_sda")
            if indicative is not None:
                mark_pnl_text=(f" • indicative PnL {p['mark_pnl_sda']:+.2f}"
                    if p.get("mark_pnl_sda") is not None and not stale else "")
                prefix="STALE · " if stale else "≈"
                lines.append(f"🟡 {p['symbol']} {prefix}{indicative:.2f} SDA{mark_pnl_text} • indicative mark only; SELL quote unavailable")
            else:
                lines.append(f"⚪ {p['symbol']} UNVERIFIED / UNPRICED")
            continue
        if pnl is None:
            lines.append(f"⚪ {p['symbol']} {value:.2f} SDA • PnL UNAVAILABLE");continue
        icon="🟢" if pnl>=0 else "🔴"
        pct=f" ({p['pnl_pct']:+.1f}%)" if p.get("pnl_pct") is not None else ""
        price=f" @ {p['price_sda']:.6g}" if p.get("price_sda") is not None else ""
        source=f" [{p['source']}]" if p.get("source")=="MANUAL" else ""
        lines.append(f"{icon} {p['symbol']}{source} {value:.2f} SDA {pnl:+.2f}{pct}{price}")
    if not data.get("positions"):lines.append("No open REAL positions")
    if not data.get("open_complete"):
        valued=sum(p.get("value_sda") is not None for p in data.get("positions") or [])
        lines.append(f"⚠ BOT executable SELL valuation: {valued}/{len(data.get('positions') or [])} positions quoted")
        marked=sum(p.get("indicative_value_sda") is not None for p in data.get("positions") or [])
        if marked:
            lines.append(f"ℹ Indicative market marks: {marked}/{len(data.get('positions') or [])} positions")
    unpriced=data.get("full_wallet_unpriced_assets") or []
    if unpriced:
        lines += ["",f"⚠ FULL WALLET unpriced/unverified assets: {len(unpriced)}"]
        for asset in unpriced:
            if isinstance(asset,dict):
                lines.append(f"• {asset.get('token') or 'UNKNOWN'} "
                             f"[{str(asset.get('contract') or '')[:10]}] "
                             f"qty {asset.get('quantity') or '0'} — {asset.get('valuation_status') or 'UNVERIFIED'}")
    return "\n".join(lines)


def _date_short(value):
    stamp=rb._parse_utc(value)
    return stamp.strftime("%d.%m") if stamp else ""

def _buy_text(data):
    lines=["🟢 CONFIRMED REAL BUY HISTORY"]
    for item in (data.get("buy_records") or []):
        date=_date_short(item.get("at"));prefix=f"{date} " if date else ""
        lines.append(f"{prefix}{item['symbol']} {_fmt(item.get('invested_sda'))} SDA")
    lines += ["",f"Confirmed REAL BUY transactions: {data.get('buy_count',0)}",
        f"Total invested: {_fmt(data.get('total_invested'))} SDA"]
    if data.get("unverified_buy_count"):lines.append(f"⚠ {data['unverified_buy_count']} unverified BUY excluded")
    return "\n".join(lines)

def _sell_text(data):
    lines=["🔴 MATCHED REAL SELL HISTORY"]
    for item in (data.get("sell_records") or []):
        date=_date_short(item.get("at"));prefix=f"{date} " if date else ""
        pnl=item.get("pnl_sda")
        icon="✅" if pnl is not None and pnl>0 else ("❌" if pnl is not None and pnl<0 else "⚪")
        lines.append(f"{icon} {prefix}{item['symbol']} {_fmt(pnl,signed=True)} SDA")
    lines += ["",f"Confirmed matched REAL SELL transactions: {data.get('sell_count',0)}",
        f"Wins: {data.get('wins',0)}  Losses: {data.get('losses',0)}",
        f"Realized PnL: {_fmt(data.get('realized_pnl'),signed=True)} SDA"]
    if data.get("unverified_sell_count"):lines.append(f"⚠ {data['unverified_sell_count']} unverified SELL excluded")
    return "\n".join(lines)

def _stats_text(data):
    open_value=f"{_fmt(data.get('open_value'))} SDA"
    if data.get("open_value") is not None and not data.get("open_complete"):open_value+=" (partial)"
    open_pnl=f"{_fmt(data.get('open_pnl'),signed=True)} SDA"
    if data.get("open_pnl") is not None and not data.get("open_complete"):open_pnl+=" (partial)"
    lines=["📈 REAL STATISTICS","","Trades",
        f"Open positions {len(data.get('positions') or [])}",
        f"Confirmed REAL BUY {data.get('buy_count',0)}",
        f"Confirmed matched REAL SELL {data.get('sell_count',0)}",
        f"Closed trades {data.get('closed_count',0)}","","Results",f"Wins {data.get('wins',0)}",
        f"Losses {data.get('losses',0)}",
        f"Win rate {data['win_rate']:.1f}%" if data.get("win_rate") is not None else "Win rate N/A",
        "","PnL",f"Total invested {_fmt(data.get('total_invested'))} SDA",
        f"Current open value {open_value}",f"Open {open_pnl}",
        f"Realized {_fmt(data.get('realized_pnl'),signed=True)} SDA"+(" (partial)" if data.get("realized_partial") else ""),
        f"Total {_fmt(data.get('total_pnl'),signed=True)} SDA"+(" (partial)" if data.get("total_partial") else ""),
        "","Closed trades",f"Average trade {_fmt(data.get('average_trade'),signed=True)} SDA",
        f"Avg win {_fmt(data.get('average_win'),signed=True)} SDA",
        f"Avg loss {_fmt(data.get('average_loss'),signed=True)} SDA",
        f"Best {data.get('best_trade_label') or 'trade'} {_fmt(data.get('best_trade'),signed=True)} SDA",
        f"Worst {data.get('worst_trade_label') or 'trade'} {_fmt(data.get('worst_trade'),signed=True)} SDA"]
    if data.get("bot_unresolved_transactions"):
        lines += ["","⚠ Unreconciled BOT transactions",*data["bot_unresolved_transactions"]]
    if not data.get("portfolio_complete"):
        lines += ["",f"⚠ BOT portfolio valuation partial: {data.get('portfolio_valued_count',0)}/{data.get('portfolio_total_count',0)} assets"]
    unpriced=data.get("full_wallet_unpriced_assets") or []
    if unpriced:
        lines += [f"Unpriced assets: {len(unpriced)}"]
    return "\n".join(lines)

def _sell_v2_text(dashboard):
    """Read-only Swing SELL V2 preview; never calls the live executor."""
    import real_swing_sell_report as report
    def load(path):
        try:
            return rb._remote_json(dashboard, path)
        except Exception:
            try:
                return dashboard.load(path, {})
            except Exception:
                return {}
    state=load(cfg.STATE_FILE)
    if not isinstance(state,dict) or not isinstance(state.get("positions"),dict):
        return "🎯 SELL V2 • READ ONLY\\n\\n⚪ Data temporarily unavailable"
    analysis=load("market_analysis.json")
    metadata=load("token_metadata.json")
    wallet=rb._wallet_address().strip().lower()
    def reference_quote(token):
        item=metadata.get(str(token).lower(),{}) if isinstance(metadata,dict) else {}
        decimals=item.get("decimals") if isinstance(item,dict) else None
        if decimals is None:
            return None
        quote=_read_only_buy_market_quote(token,int(decimals),wallet)
        return {"price_sda":str(quote["price_sda"]),"timestamp":datetime.now(timezone.utc).isoformat(),
            "source":"PinetSwap 1 SDA BUY-side reference quote",
            "quote_amount_sda":1,"fee_tier":quote["fee_tier"]}
    rows=report.build_decision_rows(state, analysis, metadata,
        supabase_lookup=rb._newest_supabase_price,reference_quote_lookup=reference_quote)
    lines=["🎯 SELL V2 • READ ONLY",""]
    if not rows:
        lines.append("⚪ No open REAL positions")
        return "\n".join(lines)
    for row in rows:
        symbol=row["token"]
        entry="N/A" if row["entry_price"] is None else f'{row["entry_price"]:.6g}'
        current="N/A" if row["decision_price"] is None else f'{row["decision_price"]:.6g}'
        pnl="N/A" if row["pnl_pct"] is None else f'{row["pnl_pct"]:+.1f}%'
        icon={
            "HOLD":"🟡","PARTIAL_SELL_20":"🟢","TRAILING_HOLD":"🔵",
            "FULL_SELL_EMERGENCY":"🔴","FULL_SELL_TRAILING":"🔴",
            "FULL_SELL_TP":"🔴","PRICE_UNAVAILABLE":"⚪","SELL_QUARANTINED":"⚠️",
        }[row["action"]]
        value="N/A" if row.get("market_value_sda") is None else f'{row["market_value_sda"]:.2f} SDA'
        lines.append(f'{symbol}  Entry {entry} → Now {current}  Value {value}  {pnl}  {icon} {row["action"]}')
        if row.get("price_source"):
            age=int(row.get("price_age_seconds") or 0)
            lines.append(f'  Price {row["price_source"]} • age {age}s')
        lines.append(f'P:{ "Y" if row["profit_partial_done"] else "N"}  T:{ "Y" if row["trailing_armed"] else "N"}  State: {row["swing_state"]}')
        if row["trailing_armed"]:
            peak="N/A" if row["current_peak"] is None else f'{row["current_peak"]:.6g}'
            exit_price="N/A" if row["trailing_price"] is None else f'{row["trailing_price"]:.6g}'
            lines.append(f'  Peak {peak} | Exit {exit_price}')
    return "\n".join(lines)


def _signed_sda(value):
    return "N/A" if value is None else f"{float(value):+.2f} SDA"

def _pnl_icon(value):
    return "🟢" if value>0 else ("🔴" if value<0 else "⚪")

def _partial(flag):
    return " ⚠ partial" if flag else ""

def _pnl_text(data):
    m=data.get("pnl_model")
    if not m:return "📈 REAL PNL\n\n⚪ Data temporarily unavailable"
    open_partial=data.get("open_pnl") is not None and not data.get("open_complete")
    return "\n".join(["📈 REAL PNL","",
        f"Dnes Δ        {_signed_sda(m['today']['period_delta'])}  Σ {_signed_sda(m['today']['cumulative_sum'])}{_partial(m['today']['partial'])}",
        f"Tento týden Δ {_signed_sda(m['this_week']['period_delta'])}  Σ {_signed_sda(m['this_week']['cumulative_sum'])}{_partial(m['this_week']['partial'])}",
        f"Tento měsíc Δ {_signed_sda(m['this_month']['period_delta'])}  Σ {_signed_sda(m['this_month']['cumulative_sum'])}{_partial(m['this_month']['partial'])}","",
        f"Realized      {_signed_sda(data.get('realized_pnl'))}{_partial(data.get('realized_partial'))}",
        f"Open          {_signed_sda(data.get('open_pnl'))}{_partial(open_partial)}",
        f"Total         {_signed_sda(data.get('total_pnl'))}{_partial(data.get('total_pnl') is not None and data.get('total_partial'))}",
        "","Periods = realized BOT SELLs • Europe/Prague"])

def _pnl_daily_text(data):
    m=data.get("pnl_model")
    if not m:return "📅 DAILY PNL\n\n⚪ Data temporarily unavailable"
    daily=m["daily"];lines=["📅 DAILY PNL",""]
    for key in sorted(daily,reverse=True)[:14]:
        row=daily[key];day=datetime.fromisoformat(key)
        lines.append(f"{day:%d.%m}  Δ {float(row['period_delta']):+.2f} SDA  Σ {float(row['cumulative_sum']):+.2f} {_pnl_icon(row['pnl'])}{_partial(row['partial'])}")
    if not daily:lines.append("No realized BOT SELL yet")
    window=[daily[k] for k in real_pnl_stats.recent_days(m,7) if k in daily]
    values=[row["pnl"] for row in window]
    lines += ["",f"7D PnL      {_signed_sda(sum(values,Decimal(0)))}{_partial(any(r['partial'] for r in window))}",
        f"Best day    {_signed_sda(max(values)) if values else 'N/A'}",
        f"Worst day   {_signed_sda(min(values)) if values else 'N/A'}",
        f"Green days  {sum(v>0 for v in values)}",f"Red days    {sum(v<0 for v in values)}"]
    return "\n".join(lines)

def _pnl_weekly_text(data):
    m=data.get("pnl_model")
    if not m:return "📆 WEEKLY PNL\n\n⚪ Data temporarily unavailable"
    weekly=m["weekly"];lines=["📆 WEEKLY PNL",""]
    for key in sorted(weekly,reverse=True)[:8]:
        row=weekly[key]
        lines.append(f"{key}  Δ {float(row['period_delta']):+.2f} SDA  Σ {float(row['cumulative_sum']):+.2f} {_pnl_icon(row['pnl'])}{_partial(row['partial'])}")
    if not weekly:lines.append("No realized BOT SELL yet")
    window=[weekly[k] for k in real_pnl_stats.recent_weeks(m,4) if k in weekly]
    values=[row["pnl"] for row in weekly.values()]
    sells=sum(r["sells"] for r in window);wins=sum(r["wins"] for r in window);losses=sum(r["losses"] for r in window)
    lines += ["",f"4W PnL      {_signed_sda(sum((r['pnl'] for r in window),Decimal(0)))}{_partial(any(r['partial'] for r in window))}",
        f"Best week   {_signed_sda(max(values)) if values else 'N/A'}",
        f"Worst week  {_signed_sda(min(values)) if values else 'N/A'}",
        f"SELLs {sells}  Wins {wins}  Losses {losses}",
        f"Win rate    {wins/sells*100:.1f}%" if sells else "Win rate    N/A"]
    return "\n".join(lines)

def _pnl_monthly_text(data):
    m=data.get("pnl_model")
    if not m:return "🗓 MONTHLY PNL\n\n⚪ Data temporarily unavailable"
    monthly=m["monthly"];lines=["🗓 MONTHLY PNL",""]
    for key in sorted(monthly,reverse=True):
        row=monthly[key];month=datetime.strptime(key,"%Y-%m")
        lines.append(f"{month:%b %Y}  Δ {float(row['period_delta']):+.2f} SDA  Σ {float(row['cumulative_sum']):+.2f} {_pnl_icon(row['pnl'])}{_partial(row['partial'])}")
    if not monthly:lines.append("No realized BOT SELL yet")
    values=[row["pnl"] for row in monthly.values()]
    lines += ["",f"Best month   {_signed_sda(max(values)) if values else 'N/A'}",
        f"Worst month  {_signed_sda(min(values)) if values else 'N/A'}",
        f"Total realized BOT PnL {_signed_sda(data.get('realized_pnl'))}{_partial(data.get('realized_partial'))}"]
    return "\n".join(lines)


def accounting_status_lines(data):
    if data.get("accounting_current"):
        label="CURRENT VERIFIED"
    elif data.get("accounting_verified"):
        label="LAST VERIFIED / STALE"
    else:
        label="UNVERIFIED"
    stamp=(data.get("accounting_last_verified_generated_at")
           or (data.get("accounting_generated_at") if data.get("accounting_verified") else None)
           or "unavailable")
    rebuild=data.get("accounting_latest_rebuild_status") or ("COMPLETE" if data.get("accounting_current") else "UNKNOWN")
    attempt_at=data.get("accounting_latest_rebuild_attempt_at")
    health=data.get("accounting_health_status") or ("COMPLETE" if data.get("accounting_current") else "DEGRADED")
    snapshot_sync=("FRESH" if data.get("accounting_current") and data.get("accounting_verified") else
                   "STALE" if data.get("accounting_verified") else "INCOMPLETE")
    worker_sync=str((data.get("worker") or {}).get("syncStatus") or "").upper()
    if worker_sync == "FRESH":
        sync = ("FRESH" if _worker_timestamp_fresh(
            (data.get("worker") or {}).get("lastSuccessfulWalletSync"), WALLET_SYNC_MAX_AGE_SECONDS
        ) else "STALE")
    elif worker_sync == "STALE":
        sync = "STALE"
    elif worker_sync == "DEGRADED":
        sync = "DEGRADED"
    elif worker_sync in {"FAILED", "INCOMPLETE"}:
        sync = "INCOMPLETE"
    else:
        sync = snapshot_sync
    bot_status=data.get("accounting_bot_reconciliation_status") or data.get("bot_reconciliation_status") or "UNKNOWN"
    wallet_status=data.get("accounting_full_wallet_reconciliation_status") or "UNKNOWN"
    lines=[f"BOT accounting: {label}",f"Last verified: {stamp}",
           f"Latest rebuild: {rebuild}" + (f" ({attempt_at})" if attempt_at else ""),
           f"Rebuild health: {health}",f"Blockchain sync: {sync}",f"Accounting snapshot: {snapshot_sync}",
           f"BOT reconciliation: {bot_status}",f"FULL WALLET reconciliation: {wallet_status}",
           f"Valuation: {data.get('valuation_status') or 'UNVERIFIED'}"]
    failure=data.get("accounting_latest_rebuild_failure_reason")
    if failure and rebuild not in {"COMPLETE","IN_PROGRESS"}:
        lines.append(f"Rebuild issue: {failure}")
    return lines


def render_view(dashboard,view="main",refresh=False,cache_only=False):
    if view=="sell_v2":
        return _sell_v2_text(dashboard),_submenu_keyboard(view)
    data=_get_data(dashboard,refresh=refresh,cache_only=cache_only)
    if data is None:return "REAL Trading data is not loaded yet. Open REAL Menu or tap Refresh.",_main_keyboard()
    if view in {"main", "portfolio", "portfolio_diagnostics"}:
        import telegram_home
        model = telegram_home.presentation_model(dashboard, data=data)
        if view == "main":
            return telegram_home.real_trading_text(model, title="🤖 SDA REAL TRADING"), _main_keyboard()
        if view == "portfolio":
            return telegram_home.portfolio_text(model), _submenu_keyboard(view)
        return telegram_home.portfolio_diagnostics_text(model), _submenu_keyboard(view)
    renderer={"main":_main_text,"portfolio":_portfolio_text,"buy":_buy_text,
        "sell":_sell_text,"stats":_stats_text,"pnl":_pnl_text,"pnl_daily":_pnl_daily_text,
        "pnl_weekly":_pnl_weekly_text,"pnl_monthly":_pnl_monthly_text}.get(view,_main_text)
    keyboard=_main_keyboard() if view=="main" else _submenu_keyboard(view)
    return renderer(data)+"\n\n"+"\n".join(accounting_status_lines(data)),keyboard
