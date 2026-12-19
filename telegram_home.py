"""Concise, read-only Telegram home screen and BUY Scanner.

Presentation only: reuses the REAL accounting view model and the PAPER V30
decision engine. Never prepares, signs or broadcasts a transaction.
"""
from datetime import datetime, timezone
from decimal import Decimal
import math

import real_bot_menu as rb
import real_bot_views
import real_trading_config as cfg
import real_wallet_reconciliation as wallet_reconciliation
import v30_dashboard_patch as v30_view
import v30_pump_hunter as shared_strategy
from tools.paper_quote_quality import MAX_AGE_SECONDS
from tools.timestamp_freshness import parse_utc_timestamp, age_seconds

SCANNER_LIMIT = 5
# Same freshness window the shared signal engine applies to entry data.
SCANNER_STALE_SECONDS = float(v30_view.v30.MAX_ENTRY_DATA_AGE_SEC)
STATUS_ICONS = {"READY": "🟢", "NO SIGNAL": "🟡", "BLOCKED": "🟡", "DATA STALE": "🟡",
                "DATA UNAVAILABLE": "⚪", "UNVERIFIED": "⚪", "UNKNOWN": "⚪"}


class ScannerRows(list):
    """Ranked shared-signal rows plus the scanner snapshot timestamp."""
    updated_at = None


def _safe_load(dashboard, path, default):
    try:
        return dashboard.load(path, default)
    except Exception:
        return default


def _n(value, default=0.0):
    try:
        return default if value is None else float(value)
    except (TypeError, ValueError):
        return default


def _status(decision):
    if decision.get("real_buy_ready") is True:
        return "BUY"
    return "WATCH" if str(decision.get("pump_phase") or "NO") == "WATCH" else "NO"


def _symbol(dashboard, address, meta):
    item = meta.get(str(address).lower()) if isinstance(meta, dict) else None
    if isinstance(item, dict) and item.get("symbol"):
        return str(item["symbol"])
    try:
        return str(dashboard.engine.lbl(address, meta)).split("/")[0]
    except Exception:
        return str(address)[:10]


def scanner_candidates(dashboard, signal_state=None):
    """Rank market candidates using shared scoring and REAL-owned history only."""
    md = v30_view._merged_market(dashboard, _safe_load(dashboard, "market_data.json", {"tokens": {}}))
    meta = _safe_load(dashboard, "token_metadata.json", {})
    signal_state = signal_state if isinstance(signal_state, dict) else _safe_load(dashboard, "real_buy_signal_state.json", {})
    if not isinstance(signal_state, dict) or signal_state.get("schema_version") != 1:
        signal_state = {"history": {}, "buy_ready": {}}
    ready_map = signal_state.get("buy_ready", {})
    ranked = ScannerRows()
    for address, token_data in (md.get("tokens", {}) or {}).items():
        analysis = v30_view._analysis(token_data)
        if not analysis or _n(analysis.get("price_in_sda")) <= 0:
            continue
        c, score, quality, impulse, phase = shared_strategy.score(
            address, analysis, persist=False, state=signal_state)
        real_signal = ready_map.get(str(address).lower()) if isinstance(ready_map, dict) else None
        ready = isinstance(real_signal, dict) and real_signal.get("ready") is True
        signal_qualifying = (isinstance(real_signal, dict)
                             and (real_signal.get("signal_qualifying") is True or ready))
        decision = {
            "pump_score": score, "pump_quality": quality, "pump_change": impulse,
            "pump_phase": phase, "m15": c.get("m15"), "m1h": c.get("m1"),
            "net_1h": c.get("flow"), "volume_1h": c.get("vol"),
            "trades_1h": c.get("trades"), "buy_ratio": c.get("buy_ratio"),
            "data_age_sec": c.get("data_age_sec"),
            "real_buy_ready": ready,
            "real_buy_reason": real_signal.get("reason") if isinstance(real_signal, dict) else "REAL signal not evaluated",
        }
        ranked.append({"address": str(address).lower(),
                       "symbol": _symbol(dashboard, address, meta),
                       "status": "BUY" if ready else ("WATCH" if phase == "WATCH" else "NO"),
                       "signal_qualifying": signal_qualifying,
                       "real_buy_ready": ready,
                       "real_buy_reason": real_signal.get("reason") if isinstance(real_signal, dict) else None,
                       "decision": decision})
    ranked.sort(key=lambda row: (
        1 if row["status"] == "BUY" else 0,
        _n(row["decision"].get("pump_score")),
        _n(row["decision"].get("pump_change")),
    ), reverse=True)
    ranked.updated_at = md.get("updated_at")
    return ranked

def _counts(rows):
    ready = sum(1 for row in rows if row["status"] == "BUY")
    watch = sum(1 for row in rows if row["status"] == "WATCH")
    return ready, watch


def _scanner_stale(rows, now=None):
    age = age_seconds(rows.updated_at, now=now)
    return age is None or age > SCANNER_STALE_SECONDS


def _sda(value):
    text = f"{value:.2f}"
    return (text[:-3] if text.endswith(".00") else text) + " SDA"


def _held_tokens(positions):
    return {str(k).lower() for k in positions} | {
        str(v.get("token")).lower() for v in positions.values() if isinstance(v, dict) and v.get("token")}


def real_capacity(dashboard, portfolio_data=None):
    """REAL-only admission from the same verified snapshot used by Telegram portfolio views."""
    if isinstance(portfolio_data, dict):
        worker = portfolio_data.get("worker") or {}
        accounting = portfolio_data.get("state") or {}
        if (portfolio_data.get("accounting_verified") is not True
                or portfolio_data.get("accounting_current") is not True):
            return None
    else:
        worker = rb._load_worker_status(dashboard) or {}
        try:
            accounting = _safe_load(dashboard, "real_accounting_state.json", {})
        except Exception:
            return None
    if not isinstance(accounting, dict) or accounting.get("bot_reconciliation_status") != "COMPLETE":
        return None
    validation = accounting.get("validation")
    if not isinstance(validation, dict) or validation.get("router_evidence_verified") is not True:
        return None
    if isinstance(portfolio_data, dict):
        accounting_current = portfolio_data.get("accounting_current") is True
    else:
        accounting_current = real_bot_views._accounting_is_current(dashboard, accounting)
    if (not accounting_current
            or worker.get("lastBlockchainSnapshotGeneratedAt") != accounting.get("generated_at")):
        return None
    consumed_sha = worker.get("lastBlockchainSnapshotSha256")
    expected_sha = real_bot_views.real_accounting_health.snapshot_digest(accounting)
    raw_block = (accounting.get("blockchain_range") or {}).get("latest_block")
    try:
        expected_block = int(raw_block, 0) if isinstance(raw_block, str) else int(raw_block)
        consumed_block = int(worker.get("lastBlockchainSnapshotBlock"))
    except (TypeError, ValueError, OverflowError):
        return None
    if consumed_sha != expected_sha or consumed_block != expected_block:
        return None
    sync_stamp = worker.get("lastSuccessfulWalletSync") or accounting.get("generated_at")
    try:
        stamp = datetime.fromisoformat(str(sync_stamp).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        age = (datetime.now(timezone.utc) - stamp.astimezone(timezone.utc)).total_seconds()
        if not 0 <= age <= wallet_reconciliation.MAX_SNAPSHOT_AGE_SECONDS:
            return None
    except (TypeError, ValueError):
        return None
    # Position evidence and BUY admission are deliberately separate.
    # A current, reconciled BOT snapshot can verify the held-position count
    # while degraded wallet-sync health must still fail closed for admission.
    worker_status = rb._status(worker)
    if "STATUS UNKNOWN" in worker_status:
        return None
    admission_verified = worker.get("syncStatus") == "FRESH"
    state = (portfolio_data.get("runtime_state") if isinstance(portfolio_data, dict)
             else rb._state(dashboard)) or {}
    try:
        metadata = _safe_load(dashboard, "token_metadata.json", {})
    except Exception:
        metadata = {}
    accounting_positions = {}
    deployed = Decimal("0")
    for item in accounting.get("open_positions") or []:
        if not isinstance(item, dict) or not item.get("token"):
            continue
        token = str(item["token"]).lower()
        try:
            cost = Decimal(str(item.get("cost_basis_sda")))
            quantity = Decimal(str(item.get("quantity")))
            if cost <= 0 or quantity <= 0:
                continue
        except Exception:
            continue
        accounting_positions[token] = item
        deployed += cost
    pending = {k: v for k, v in (state.get("pending_buys") or {}).items() if isinstance(v, dict)}
    deployed_open = deployed
    pending_cost = sum((Decimal(str(v.get("position_sda") or 0)) for v in pending.values()), Decimal("0"))
    deployed += pending_cost
    cap = Decimal(str(worker.get("real_capital_cap_sda") or cfg.TRADING_WALLET_CAPITAL_SDA))
    native = Decimal(str(accounting.get("native_balance_sda") or 0))
    available = max(Decimal("0"), min(cap - deployed, native))
    bot_positions = [p for p in (portfolio_data.get("positions") or [])
                     if isinstance(p, dict) and str(p.get("source") or "").upper() == "BOT"] if isinstance(portfolio_data, dict) else []
    positions_verified = (portfolio_data.get("real_positions_verified") is True
                          and len(bot_positions) == len(accounting_positions)) if isinstance(portfolio_data, dict) else True
    return {
        "positions": len(accounting_positions), "positions_verified": positions_verified,
        "reserved_positions": len(accounting_positions) + len(pending),
        "pending": len(pending), "pending_capital": float(pending_cost),
        "max_positions": int(worker.get("real_max_open_positions") or cfg.MAX_OPEN_POSITIONS),
        "cap": float(cap), "deployed_open": float(deployed_open),
        "deployed": float(deployed), "available": float(available),
        "next_buy": float(worker.get("real_buy_size_sda") or cfg.position_sda()),
        "held": set(accounting_positions) | _held_tokens(pending),
        "sync_status": worker.get("syncStatus"),
        "admission_verified": admission_verified,
    }

def real_gate(real, token=None):
    """(state, reason) for a REAL-owned BUY-ready signal."""
    if real is None or real.get("positions_verified", True) is not True:
        return "UNVERIFIED", "REAL position evidence unavailable"
    if real["pending"]:
        return "UNVERIFIED", "BUY intent in flight"
    if real["reserved_positions"] >= real["max_positions"]:
        return "BLOCKED", "Position limit"
    if not real.get("admission_verified", False):
        return "UNVERIFIED", "wallet admission evidence degraded"
    token = str(token or "").lower()
    if token and token in real["held"]:
        return "BLOCKED", "Already held"
    if (real["deployed"] + real["next_buy"] > real["cap"] + 1e-9
            or real["available"] + 1e-9 < real["next_buy"]):
        return "BLOCKED", "Capital limit"
    return "READY", None


def real_buy_status(rows, real, data_status):
    """(state, reason, best BUY-ready row) for the HOME summary."""
    if real is None or real.get("positions_verified", True) is not True:
        return "UNVERIFIED", "REAL position evidence unavailable", None
    ready = [row for row in rows if row["status"] == "BUY"]
    if real["pending"]:
        return "UNVERIFIED", "BUY intent pending", ready[0] if ready else None
    if real["reserved_positions"] >= real["max_positions"]:
        return "BLOCKED", "Position limit", ready[0] if ready else None
    if not real.get("admission_verified", False):
        return "UNVERIFIED", "REAL admission evidence unavailable", None
    if (real["deployed"] + real["next_buy"] > real["cap"] + 1e-9
            or real["available"] + 1e-9 < real["next_buy"]):
        return "BLOCKED", "Capital limit", ready[0] if ready else None
    if data_status == "UNAVAILABLE":
        return "DATA UNAVAILABLE", None, None
    if data_status in (True, "STALE"):
        return "DATA STALE", None, None
    qualifying = [row for row in rows if row.get("signal_qualifying") is True
                  or row.get("status") == "BUY"]
    if not qualifying:
        return "NO SIGNAL", None, None
    for row in qualifying:
        if row.get("real_buy_ready") is not True and row.get("status") != "BUY":
            gate_state, gate_reason = real_gate(real, row["address"])
            if gate_state != "READY":
                return gate_state, gate_reason, row
            return "BLOCKED", str(row.get("real_buy_reason") or "REAL admission gate"), row
    gates = [(row, real_gate(real, row["address"])) for row in qualifying]
    for row, (state, reason) in gates:
        if state == "READY":
            return state, reason, row
    row, (state, reason) = gates[0]
    return state, reason, row


def _real_lines(real, labelled=True):
    if real is None:
        return ["⚪ REAL capacity: UNVERIFIED"]
    if labelled:
        return [_line("💰 Available", _sda(real["available"])),
                _line("💵 Next BUY", _sda(real["next_buy"]))]
    return [f"Available: {_sda(real['available'])}",
            f"Next BUY: {_sda(real['next_buy'])}"]


def _metrics(decision):
    return f"15m {_n(decision.get('m15')):+.1f}% | Flow {_n(decision.get('net_1h')):+.0f} SDA"


def _scanner_inputs(dashboard, portfolio_data=None):
    signal_state = _safe_load(dashboard, "real_buy_signal_state.json", {})
    try:
        rows = scanner_candidates(dashboard, signal_state=signal_state)
    except Exception as exc:
        print(f"Telegram scanner snapshot unavailable: {type(exc).__name__}")
        rows = ScannerRows()
    signal_stamp = (parse_utc_timestamp(signal_state.get("updated_at"))
                    if isinstance(signal_state, dict) else None)
    signal_age = age_seconds(signal_stamp) if signal_stamp else None
    signal_valid = (isinstance(signal_state, dict) and signal_state.get("schema_version") == 1
                    and signal_age is not None and signal_age >= 0
                    and isinstance(signal_state.get("buy_ready"), dict))
    signal_health = (str(signal_state.get("market_data_status") or "").upper()
                     if isinstance(signal_state, dict) else "")
    signal_unavailable = not signal_valid or signal_health not in {"OK", "STALE"}
    signal_stale = signal_age is None or signal_age > 5 * 60 or signal_health == "STALE"
    ready_map = signal_state.get("buy_ready", {}) if isinstance(signal_state, dict) else {}
    for row in rows:
        real_signal = ready_map.get(str(row["address"]).lower()) if isinstance(ready_map, dict) else None
        row["real_buy_ready"] = bool(isinstance(real_signal, dict) and real_signal.get("ready") is True)
        row["signal_qualifying"] = bool(isinstance(real_signal, dict)
                                        and (real_signal.get("signal_qualifying") is True
                                             or row["real_buy_ready"]))
        row["real_buy_reason"] = (real_signal.get("reason") if isinstance(real_signal, dict)
                                  else "REAL signal not evaluated")
        row["status"] = "BUY" if row["real_buy_ready"] else ("WATCH" if str(row["decision"].get("pump_phase") or "NO") == "WATCH" else "NO")
        row["decision"]["real_buy_ready"] = row["real_buy_ready"]
        row["decision"]["real_buy_reason"] = row["real_buy_reason"]
    try:
        real = real_capacity(dashboard, portfolio_data=portfolio_data)
    except Exception as exc:
        print(f"REAL capacity error: {type(exc).__name__}: {exc}")
        real = None
    whale_state = _safe_load(dashboard, "whale_state.json", {})
    whale_stamp = ((whale_state or {}).get("last_successful_whale_at")
                   or (whale_state or {}).get("updated_at")) if isinstance(whale_state, dict) else None
    whale_rows = ScannerRows()
    whale_rows.updated_at = whale_stamp
    whale_health = (str(whale_state.get("whale_source_health") or "").upper()
                    if isinstance(whale_state, dict) else "")
    whale_unavailable = (not isinstance(whale_state, dict)
                         or whale_health in {"SOURCE_UNAVAILABLE", "UNAVAILABLE"})
    whale_stale = _scanner_stale(whale_rows)
    whale_stale = whale_stale or whale_health in {"STALE", "DEGRADED"}
    market_state = _safe_load(dashboard, "market_source_state.json", {})
    market_stamp = ((market_state or {}).get("last_successful_api_fetch_at")
                    or (market_state or {}).get("last_successful_market_at")
                    or (market_state or {}).get("updated_at")) if isinstance(market_state, dict) else None
    market_rows = ScannerRows()
    market_rows.updated_at = market_stamp
    worker = ((portfolio_data or {}).get("worker") if isinstance(portfolio_data, dict)
              else rb._load_worker_status(dashboard)) or {}
    worker_sources = worker.get("data_source_health")
    source_health = (worker.get("market_source_health")
                     or (worker_sources.get("market") if isinstance(worker_sources, dict) else None))
    market_health = (str(market_state.get("source_health") or "").upper()
                     if isinstance(market_state, dict) else "")
    worker_market_health = str(source_health or "").upper()
    unavailable_health = {"SOURCE_UNAVAILABLE", "UNAVAILABLE"}
    degraded_health = {"DEGRADED", "STALE"}
    market_unavailable = (not isinstance(market_state, dict)
                          or market_health in unavailable_health
                          or worker_market_health in unavailable_health)
    market_stale = (_scanner_stale(market_rows) or _scanner_stale(rows)
                    or market_health in degraded_health or worker_market_health in degraded_health)
    fresh_quotes = sum(
        1 for row in rows
        if isinstance(row.get("decision"), dict)
        and isinstance(row["decision"].get("data_age_sec"), (int, float))
        and not isinstance(row["decision"].get("data_age_sec"), bool)
        and math.isfinite(row["decision"]["data_age_sec"])
        and 0 <= row["decision"]["data_age_sec"] <= MAX_AGE_SECONDS
    )
    if signal_unavailable or whale_unavailable or market_unavailable:
        buy_data = "UNAVAILABLE"
    elif signal_stale or whale_stale or market_stale:
        buy_data = "STALE"
    else:
        # A successful fetch/scanner cycle is not proof of recent trading.
        # Per-token transaction/quote age remains enforced by the BUY gate;
        # zero fresh candidates means NO SIGNAL, not a stale API source.
        buy_data = "FRESH"
    market_source = ("UNVERIFIED" if market_unavailable else
                     "DEGRADED" if market_stale else "HEALTHY")
    buy_signal = "QUALIFYING" if any(row.get("signal_qualifying") is True
                                      or row.get("status") == "BUY" for row in rows) else "NO QUALIFYING SIGNAL"

    accounting = ((portfolio_data or {}).get("state") if isinstance(portfolio_data, dict)
                  else _safe_load(dashboard, "real_accounting_state.json", {})) or {}
    if isinstance(portfolio_data, dict):
        accounting_health = portfolio_data.get("accounting_sync_health") or {}
        bot_reconciliation = ((portfolio_data.get("state") or {}).get("bot_reconciliation_status")
                              or accounting_health.get("bot_reconciliation_status") or "UNVERIFIED")
        state_snapshot = portfolio_data.get("state") or {}
        full_wallet_reconciliation = (accounting_health.get("full_wallet_reconciliation_status")
                                      or state_snapshot.get("full_wallet_reconciliation_status")
                                      or ("COMPLETE" if state_snapshot.get("wallet_value_complete") is True
                                          else "INCOMPLETE" if "wallet_value_complete" in state_snapshot
                                          else "UNVERIFIED"))
        rebuild_health = portfolio_data.get("accounting_health_status") or "UNVERIFIED"
        indicative_valuation = portfolio_data.get("indicative_valuation_status") or "UNVERIFIED"
        bot_accounting = ("UNVERIFIED" if portfolio_data.get("accounting_verified") is not True
                          else "CURRENT" if portfolio_data.get("accounting_current") is True
                          and rebuild_health == "COMPLETE" else "DEGRADED")
        unpriced = portfolio_data.get("indicative_unpriced_assets") or []
    else:
        sync_health = _safe_load(dashboard, "real_accounting_sync_health.json", {})
        bot_reconciliation = (accounting.get("bot_reconciliation_status")
                              or sync_health.get("bot_reconciliation_status") or "UNVERIFIED")
        full_wallet_reconciliation = (sync_health.get("full_wallet_reconciliation_status")
                                      or accounting.get("full_wallet_reconciliation_status")
                                      or ("COMPLETE" if accounting.get("wallet_value_complete") is True else "INCOMPLETE"))
        rebuild_health = sync_health.get("status") or "UNVERIFIED"
        indicative_valuation = "UNVERIFIED"
        validation = accounting.get("validation") if isinstance(accounting, dict) else None
        if (not isinstance(accounting, dict)
                or accounting.get("bot_reconciliation_status") != "COMPLETE"
                or not isinstance(validation, dict)
                or validation.get("router_evidence_verified") is not True):
            bot_accounting = "INCOMPLETE"
        else:
            current, _reason = real_bot_views.real_accounting_health.sync_health(
                accounting, sync_health, datetime.now(timezone.utc),
                wallet_reconciliation.MAX_SNAPSHOT_AGE_SECONDS)
            bot_accounting = "CURRENT" if current else "STALE"
        wallet_valuation = accounting.get("wallet_valuation", {}) if isinstance(accounting, dict) else {}
        unpriced = wallet_valuation.get("unpriced_assets", []) if isinstance(wallet_valuation, dict) else []
    unpriced_names = sorted({
        str(item.get("token") or item.get("symbol") or item.get("contract") or "UNKNOWN")
        if isinstance(item, dict) else str(item)
        for item in unpriced if item
    })

    worker_count = worker.get("real_positions_total")
    worker_limit = worker.get("real_max_open_positions")
    if real is not None:
        positions_verified = real.get("positions_verified", True) is True
        positions = (f"{real['positions']}/{real['max_positions']} (verified)"
                     if positions_verified else "UNVERIFIED")
        if not positions_verified:
            admission = "UNVERIFIED"
            capacity_detail = "position count evidence incomplete"
        elif real["reserved_positions"] >= real["max_positions"]:
            admission = "POSITION LIMIT"
            capacity_detail = "verified position limit reached"
        elif not real.get("admission_verified", False):
            admission = "UNVERIFIED"
            capacity_detail = "position count verified; wallet admission evidence degraded"
        elif real["pending"]:
            admission = "UNVERIFIED (BUY INTENT PENDING)"
        elif (real["deployed"] + real["next_buy"] > real["cap"] + 1e-9
              or real["available"] + 1e-9 < real["next_buy"]):
            admission = "CAPITAL LIMIT"
        else:
            admission = "AVAILABLE"
        if real.get("admission_verified", False):
            capacity_detail = (
                f"deployed {_sda(real['deployed'])}/{_sda(real['cap'])}; "
                f"available {_sda(real['available'])}; next BUY {_sda(real['next_buy'])}; "
                f"pending {real['pending']}"
            )
    else:
        positions = "UNVERIFIED"
        admission = "UNVERIFIED"
        capacity_detail = "capacity evidence unavailable"

    sync_stamp_value = worker.get("lastSuccessfulWalletSync")
    try:
        sync_stamp = datetime.fromisoformat(str(sync_stamp_value).replace("Z", "+00:00"))
        if sync_stamp.tzinfo is None:
            wallet_sync = "UNVERIFIED"
        else:
            sync_age = (datetime.now(timezone.utc) - sync_stamp.astimezone(timezone.utc)).total_seconds()
            wallet_sync = ("FRESH" if worker.get("syncStatus") == "FRESH"
                           and 0 <= sync_age <= wallet_reconciliation.MAX_SNAPSHOT_AGE_SECONDS
                           else "STALE")
    except (TypeError, ValueError):
        wallet_sync = "UNVERIFIED"

    sell_flag = worker.get("real_sell_protection")
    sell_stamp_value = worker.get("last_real_sell_evaluation_at")
    try:
        sell_stamp = datetime.fromisoformat(str(sell_stamp_value).replace("Z", "+00:00"))
        if sell_stamp.tzinfo is None:
            sell_status = "UNVERIFIED"
        else:
            sell_age = (datetime.now(timezone.utc) - sell_stamp.astimezone(timezone.utc)).total_seconds()
            sell_counts_match = (not isinstance(worker.get("real_positions_total"), int)
                                 or worker.get("real_positions_evaluated") == worker.get("real_positions_total"))
            sell_status = ("ACTIVE" if sell_flag == "ACTIVE"
                           and 0 <= sell_age <= SCANNER_STALE_SECONDS and sell_counts_match
                           and worker.get("code_integrity") == "OK"
                           else "UNVERIFIED")
    except (TypeError, ValueError):
        sell_status = "UNVERIFIED"
    if sell_flag in {"DEGRADED", "FAILED"} or "CRITICAL FAILURE" in str(worker.get("worker_health") or ""):
        sell_status = "DEGRADED"

    return rows, real, {
        "market_source": market_source,
        "buy_data": buy_data,
        "buy_signal": buy_signal,
        "fresh_quotes": fresh_quotes,
        "quote_count": len(rows),
        "positions": positions,
        "admission": admission,
        "capacity_detail": capacity_detail,
        "wallet_sync": wallet_sync,
        "bot_accounting": bot_accounting,
        "bot_reconciliation": bot_reconciliation,
        "full_wallet_reconciliation": full_wallet_reconciliation,
        "rebuild_health": rebuild_health,
        "indicative_valuation": indicative_valuation,
        "unpriced_names": unpriced_names,
        "native_sda": ((portfolio_data or {}).get("indicative_native_sda")
                       if isinstance(portfolio_data, dict) else
                       accounting.get("native_balance_sda") if isinstance(accounting, dict) else None),
        "real_sell": ((portfolio_data or {}).get("real_sell_status")
                      if isinstance(portfolio_data, dict) else sell_status),
        "real_sell_evaluated": worker.get("real_positions_evaluated"),
        "accounting_snapshot_at": ((portfolio_data or {}).get("accounting_generated_at")
                                   if isinstance(portfolio_data, dict) else accounting.get("generated_at")),
        "accounting_health_updated_at": ((portfolio_data or {}).get("accounting_sync_health", {}).get("updated_at")
                                         if isinstance(portfolio_data, dict) else sync_health.get("updated_at")),
        "worker_updated_at": worker.get("updated_at"),
        "wallet_sync_at": worker.get("lastSuccessfulWalletSync"),
        "market_updated_at": market_stamp,
        "whale_updated_at": whale_stamp,
        "signal_updated_at": signal_state.get("updated_at") if isinstance(signal_state, dict) else None,
        "scanner_updated_at": rows.updated_at,
    }


def _scanner_diagnostic_lines(diagnostics):
    unpriced = ", ".join(diagnostics.get("unpriced_names") or []) or "none"
    return [
        f"Market source: {diagnostics.get('market_source', 'UNVERIFIED')}",
        f"Scanner data: {diagnostics.get('buy_data', 'UNVERIFIED')} "
        f"({diagnostics.get('fresh_quotes', 0)}/{diagnostics.get('quote_count', 0)} fresh token quotes)",
        f"BUY signal: {diagnostics.get('buy_signal', 'UNVERIFIED')}",
        f"Position evidence: {diagnostics.get('positions', 'UNVERIFIED')}",
        f"BUY admission: {diagnostics.get('admission', 'UNVERIFIED')} | "
        f"{diagnostics.get('capacity_detail', 'unavailable')}",
        f"Wallet sync: {diagnostics.get('wallet_sync', 'UNVERIFIED')}",
        f"Accounting: {diagnostics.get('bot_accounting', 'UNVERIFIED')} | "
        f"Indicative valuation: {diagnostics.get('indicative_valuation', 'UNVERIFIED')}",
        f"BOT reconciliation: {diagnostics.get('bot_reconciliation', 'UNVERIFIED')}",
        f"FULL WALLET reconciliation: {diagnostics.get('full_wallet_reconciliation', 'UNVERIFIED')}",
        f"Rebuild health: {diagnostics.get('rebuild_health', 'UNVERIFIED')}",
        f"Unpriced assets: {unpriced}",
        f"SELL protection: {diagnostics.get('real_sell', 'UNVERIFIED')} "
        f"({diagnostics.get('real_sell_evaluated') if diagnostics.get('real_sell_evaluated') is not None else '?'} evaluated)",
        f"Source times: accounting {diagnostics.get('accounting_snapshot_at') or 'N/A'}; "
        f"accounting health {diagnostics.get('accounting_health_updated_at') or 'N/A'}; "
        f"worker {diagnostics.get('worker_updated_at') or 'N/A'}; "
        f"wallet sync {diagnostics.get('wallet_sync_at') or 'N/A'}; "
        f"market {diagnostics.get('market_updated_at') or 'N/A'}; "
        f"whale {diagnostics.get('whale_updated_at') or 'N/A'}; "
        f"signal {diagnostics.get('signal_updated_at') or 'N/A'}; "
        f"scanner {diagnostics.get('scanner_updated_at') or 'N/A'}",
    ]


def _buy_label(state, reason):
    if state == "BLOCKED":
        if reason == "Position limit":
            return "BLOCKED — POSITION LIMIT"
        if reason == "Already held":
            return "BLOCKED — ALREADY HELD"
        return "BLOCKED — CAPITAL LIMIT"
    if state == "NO SIGNAL":
        return "NO QUALIFYING SIGNAL"
    if state == "DATA STALE":
        return "DATA STALE"
    if state in {"DATA UNAVAILABLE", "UNVERIFIED", "PENDING"}:
        return "UNVERIFIED"
    return state


def presentation_model(dashboard, data=None):
    """One read-only model shared by REAL HOME, REAL Trading, BUY Scanner and Portfolio."""
    if data is None:
        data = real_bot_views._get_data(dashboard)
    if not isinstance(data, dict) or data.get("source") == "unavailable":
        rows, real, diagnostics = _scanner_inputs(dashboard)
        state, reason, _best = real_buy_status(rows, real, diagnostics.get("buy_data"))
        return {"data": data, "rows": rows, "real": real, "diagnostics": diagnostics,
                "buy_state": state, "buy_reason": reason, "buy_status": _buy_label(state, reason),
                "positions_label": diagnostics.get("positions", "UNVERIFIED"),
                "accounting_status": "DEGRADED", "valuation_status": "UNVERIFIED"}
    rows, real, diagnostics = _scanner_inputs(dashboard, portfolio_data=data)
    state, reason, _best = real_buy_status(rows, real, diagnostics.get("buy_data"))
    buy_status = _buy_label(state, reason)
    positions = data.get("positions") or []
    bot_positions = [p for p in positions if str(p.get("source") or "").upper() == "BOT"]
    maximum = int(data.get("max_positions") or (real or {}).get("max_positions") or 10)
    count_verified = bool(data.get("real_positions_verified") is True and real is not None
                          and real.get("positions_verified", True) is True
                          and real.get("positions") == len(bot_positions))
    worker = data.get("worker") if isinstance(data.get("worker"), dict) else {}
    try:
        evaluated = int(worker.get("real_positions_evaluated"))
        evaluated_total = int(worker.get("real_positions_total"))
    except (TypeError, ValueError, OverflowError):
        evaluated = evaluated_total = 0
    sell_cycle_fresh = bool(
        real_bot_views.real_accounting_health.worker_ready(
            worker, datetime.now(timezone.utc), real_bot_views.SELL_HEALTH_MAX_AGE_SECONDS)
        and str(worker.get("real_sell_protection") or "").upper() == "ACTIVE"
        and evaluated_total > 0 and evaluated == evaluated_total
        and real_bot_views._worker_timestamp_fresh(
            worker.get("last_real_sell_evaluation_at"), real_bot_views.SELL_HEALTH_MAX_AGE_SECONDS))
    if sell_cycle_fresh:
        positions_label = f"{evaluated}/{maximum} evaluated"
    else:
        positions_label = f"{len(bot_positions)}/{maximum} (verified)" if count_verified else "UNVERIFIED"
    accounting_status = ("UNVERIFIED" if data.get("accounting_verified") is not True
                         else "VERIFIED" if data.get("accounting_current") is True
                         and data.get("accounting_health_status") == "COMPLETE" else "DEGRADED")
    live_wallet_available=bool(
        data.get("accounting_current") is not True
        and data.get("live_wallet_lower_bound") is True
        and data.get("live_wallet_value") is not None)
    if live_wallet_available:
        portfolio_value=data.get("live_wallet_value")
        portfolio_complete=data.get("live_wallet_complete") is True
        portfolio_lower_bound=data.get("live_wallet_lower_bound") is True
        portfolio_freshness="LIVE"
        portfolio_source="LIVE WALLET"
        portfolio_native_sda=data.get("live_wallet_native_sda")
        portfolio_wsda_sda=data.get("live_wallet_wsda")
    else:
        snapshot_verified=data.get("indicative_snapshot_verified") is True
        portfolio_value=data.get("indicative_full_wallet_value") if snapshot_verified else None
        portfolio_complete=data.get("indicative_full_wallet_complete") is True
        portfolio_lower_bound=data.get("indicative_full_wallet_lower_bound") is True
        portfolio_freshness=("CURRENT" if data.get("indicative_snapshot_current") is True else
                             "STALE" if snapshot_verified else "UNVERIFIED")
        portfolio_source="LAST VERIFIED SNAPSHOT" if snapshot_verified else "UNVERIFIED"
        portfolio_native_sda=data.get("indicative_native_sda") if snapshot_verified else None
        portfolio_wsda_sda=data.get("indicative_wsda_sda") if snapshot_verified else None
    valuation_status=("UNVERIFIED" if portfolio_value is None else
        "COMPLETE" if portfolio_complete else "PARTIAL")
    diagnostics["positions"] = positions_label
    return {"data": data, "rows": rows, "real": real, "diagnostics": diagnostics,
            "buy_state": state, "buy_reason": reason, "buy_status": buy_status,
            "positions_label": positions_label, "accounting_status": accounting_status,
            "valuation_status": valuation_status, "portfolio_value": portfolio_value,
            "portfolio_complete": portfolio_complete, "portfolio_lower_bound": portfolio_lower_bound,
            "portfolio_freshness": portfolio_freshness, "portfolio_source": portfolio_source,
            "portfolio_native_sda": portfolio_native_sda, "portfolio_wsda_sda": portfolio_wsda_sda,
            "live_wallet_available": live_wallet_available}


def _status_icon(value, healthy=("VERIFIED", "COMPLETE", "HEALTHY", "ACTIVE"),
                 degraded=("DEGRADED", "PARTIAL", "STALE", "BLOCKED", "NO QUALIFYING SIGNAL")):
    if value in healthy:
        return "🟢"
    if value in degraded:
        return "🟡"
    return "⚪"


def _capacity_display_lines(real):
    if not isinstance(real, dict):
        return ["REAL capital: UNVERIFIED", "Pending BUY reserve: UNVERIFIED",
                "Available capital: UNVERIFIED", "Next BUY: UNVERIFIED"]
    verified = real.get("admission_verified") is True
    if verified:
        deployed = _n(real.get("deployed_open", real.get("deployed")), None)
        pending = _n(real.get("pending_capital"), 0.0)
        cap = _n(real.get("cap"), None)
        available = _n(real.get("available"), None)
        capital = (f"{_sda(deployed)} / {_sda(cap)}" if deployed is not None and cap is not None
                   else "UNVERIFIED")
        pending_line = _sda(pending) if pending is not None else "UNVERIFIED"
        free = _sda(available) if available is not None else "UNVERIFIED"
    else:
        capital, pending_line, free = "UNVERIFIED", "UNVERIFIED", "UNVERIFIED"
    next_buy = _sda(_n(real.get("next_buy"), None)) if real.get("next_buy") is not None else "UNVERIFIED"
    return [f"REAL capital: {capital}", f"Pending BUY reserve: {pending_line}",
            f"Available capital: {free}", f"Next BUY: {next_buy}"]


def real_trading_text(model, title="🤖 SDA REAL TRADING"):
    data = model.get("data") if isinstance(model, dict) else None
    if not isinstance(data, dict) or data.get("source") == "unavailable":
        return "\n".join([title, "Portfolio: UNVERIFIED", "Available SDA: UNVERIFIED",
            "Positions: UNVERIFIED", "Accounting: ⚪ UNVERIFIED", "Valuation: ⚪ UNVERIFIED",
            "BUY: ⚪ UNVERIFIED", "SELL: ⚪ UNVERIFIED", "Market: ⚪ UNVERIFIED"])
    value = model.get("portfolio_value")
    if value is None:
        portfolio = "PARTIAL / UNVERIFIED"
    else:
        if model.get("portfolio_complete") is True:
            qualifier = ""
            lower_prefix = ""
        elif model.get("portfolio_lower_bound") is True:
            qualifier = " (partial)"
            lower_prefix = "≥"
        else:
            portfolio = "PARTIAL / UNVERIFIED"
            qualifier = None
            lower_prefix = ""
        freshness = ("LIVE · " if model.get("portfolio_freshness") == "LIVE" else
                     "STALE · " if model.get("portfolio_freshness") == "STALE" else "")
        if qualifier is not None:
            portfolio = f"{freshness}{lower_prefix}{value:.4f} SDA{qualifier}"
    native = model.get("portfolio_native_sda")
    native_freshness = ("LIVE · " if model.get("portfolio_freshness") == "LIVE" else
                        "STALE · " if model.get("portfolio_freshness") == "STALE" else "")
    native_text = f"{native_freshness}{native:.4f} SDA" if native is not None else "UNVERIFIED"
    raw_buy = str(model.get("buy_status") or "UNVERIFIED").upper()
    if raw_buy == "NO QUALIFYING SIGNAL":
        buy = "BLOCKED — NO SIGNAL"
    elif raw_buy == "DATA STALE":
        buy = "BLOCKED — DATA STALE"
    elif raw_buy == "READY" or raw_buy == "UNVERIFIED" or raw_buy.startswith("BLOCKED"):
        buy = raw_buy
    else:
        buy = "UNVERIFIED"
    sell_status = str(data.get("real_sell_status") or "UNVERIFIED").upper()
    sell = ("ACTIVE" if sell_status == "ACTIVE" else
            "DEGRADED" if sell_status in {"DEGRADED", "FAILED"} else "UNVERIFIED")
    market = model["diagnostics"].get("market_source", "DEGRADED")
    buy_icon = "🟢" if buy == "READY" else "🟡" if buy.startswith("BLOCKED") else "⚪"
    return "\n".join([
        title, f"Portfolio: {portfolio}", f"Available SDA: {native_text}",
        f"Positions: {str(model.get('positions_label') or 'UNVERIFIED').removesuffix(' (verified)').removesuffix(' evaluated')}",
        f"Accounting: {_status_icon(model['accounting_status'])} {model['accounting_status']}",
        f"Valuation: {_status_icon(model['valuation_status'])} {model['valuation_status']}",
        f"BUY: {buy_icon} {buy}",
        f"SELL: {_status_icon(sell)} {sell}",
        f"Market: {_status_icon(market)} {market}",
    ])


def _portfolio_value_labels(full_value, bot_value):
    precision = 4
    if full_value is not None and bot_value is not None and full_value != bot_value:
        while precision < 12 and f"{full_value:.{precision}f}" == f"{bot_value:.{precision}f}":
            precision += 2
    return (
        f"{full_value:.{precision}f}" if full_value is not None else "UNVERIFIED",
        f"{bot_value:.{precision}f}" if bot_value is not None else "UNVERIFIED",
    )


def portfolio_text(model):
    data = model.get("data") if isinstance(model, dict) else None
    if not isinstance(data, dict) or data.get("source") == "unavailable":
        return "📊 REAL PORTFOLIO\n\nFull wallet: UNVERIFIED\nBOT portfolio: UNVERIFIED\nNative SDA: UNVERIFIED\nWSDA: UNVERIFIED\nValuation: UNVERIFIED\nAccounting: UNVERIFIED"
    snapshot_verified = data.get("indicative_snapshot_verified") is True
    snapshot_current = data.get("indicative_snapshot_current") is True
    stale = snapshot_verified and not snapshot_current
    freshness = ("LIVE · " if model.get("portfolio_freshness") == "LIVE" else
                 "STALE · " if model.get("portfolio_freshness") == "STALE" else "")
    bot_freshness = "STALE · " if stale else ""
    full_value = model.get("portfolio_value")
    bot_value = data.get("indicative_bot_portfolio_value") if snapshot_verified else None
    full_label, bot_label = _portfolio_value_labels(full_value, bot_value)
    def amount(label, complete=False, lower_bound=False, prefix=""):
        if label == "UNVERIFIED":
            return label
        lower = "≥" if not complete and lower_bound else ""
        qualifier = "" if complete else " (partial)"
        return f"{prefix}{lower}{label} SDA{qualifier}"
    lines = ["📊 REAL PORTFOLIO", "",
        f"Full wallet: {amount(full_label, model.get('portfolio_complete') is True, model.get('portfolio_lower_bound') is True, freshness)}",
        f"BOT portfolio: {amount(bot_label, data.get('indicative_bot_portfolio_complete') is True, data.get('indicative_bot_portfolio_lower_bound') is True, bot_freshness)}",
        f"Native SDA: {freshness}{model.get('portfolio_native_sda'):.4f} SDA" if model.get("portfolio_native_sda") is not None else "Native SDA: UNVERIFIED",
        f"WSDA: {freshness}{model.get('portfolio_wsda_sda'):.4f} SDA" if model.get("portfolio_wsda_sda") is not None else "WSDA: UNVERIFIED",
        "", f"BOT positions ({model['positions_label']})"]
    bot_positions = [position for position in (data.get("positions") or [])
                     if str(position.get("source") or "").upper() == "BOT"]
    for position in bot_positions:
        symbol = str(position.get("symbol") or "UNKNOWN")[:12]
        value = position.get("indicative_value_sda") if snapshot_verified else None
        sell_value=(position.get("value_sda") if snapshot_current else
                    position.get("last_verified_value_sda"))
        pnl_value=(position.get("pnl_sda") if snapshot_current else
                   position.get("last_verified_pnl_sda"))
        pnl_prefix="STALE · " if position.get("last_verified_pnl_sda") is not None and not snapshot_current else ""
        if value is not None and sell_value is not None:
            pnl_text=f" | PnL {pnl_prefix}{pnl_value:+.2f} SDA" if pnl_value is not None else " | PnL UNVERIFIED"
            lines.append(f"{symbol}: ≈{value:.2f} SDA | SELL quote {sell_value:.2f} SDA{pnl_text}")
        elif value is not None:
            prefix = "STALE · " if stale else ""
            lines.append(f"{symbol}: {prefix}≈{value:.2f} SDA | indicative mark only; SELL quote unavailable")
        elif sell_value is not None:
            pnl_text=f" | PnL {pnl_prefix}{pnl_value:+.2f} SDA" if pnl_value is not None else " | PnL UNVERIFIED"
            lines.append(f"{symbol}: SELL quote {sell_value:.2f} SDA{pnl_text}")
        else:
            lines.append(f"{symbol}: UNPRICED")
    if not bot_positions:
        lines.append("No verified BOT positions")
    lines += [""] + _capacity_display_lines(model.get("real"))
    lines += [f"REAL admission: {model.get('buy_status', 'UNVERIFIED')}",
              f"Valuation: {model['valuation_status']}",
              f"Accounting: {model['accounting_status']}"]
    return "\n".join(lines)

def portfolio_diagnostics_text(model):
    diagnostics = model.get("diagnostics") or {}
    data = model.get("data") or {}
    unpriced = diagnostics.get("unpriced_names") or []
    snapshot_current=data.get("indicative_snapshot_current") is True
    snapshot_verified=data.get("indicative_snapshot_verified") is True
    freshness="STALE · " if snapshot_verified and not snapshot_current else ""
    def executable_line(label,value,complete,lower):
        if value is None:
            return f"{label}: UNVERIFIED"
        prefix="≥" if not complete and lower else ""
        qualifier="" if complete else " (partial)"
        return f"{label}: {freshness}{prefix}{value:.4f} SDA{qualifier}"
    lines = ["🔎 PORTFOLIO VALUATION DIAGNOSTICS", "",
        f"Valuation: {model.get('valuation_status', 'UNVERIFIED')}",
        f"Accounting: {model.get('accounting_status', 'DEGRADED')}",
        f"Indicative method: {data.get('indicative_value_method') or 'UNVERIFIED'}",
        f"BOT token holdings (excl. native/WSDA): "
        f"{'UNVERIFIED' if data.get('indicative_bot_token_value') is None else f\"{data.get('indicative_bot_token_value'):.4f} SDA\"}",
        f"Manual holdings: "
        f"{'UNVERIFIED' if data.get('indicative_manual_holdings_value') is None else f\"{'≥' if data.get('indicative_manual_holdings_complete') is not True else ''}{data.get('indicative_manual_holdings_value'):.4f} SDA{' (partial)' if data.get('indicative_manual_holdings_complete') is not True else ''}\"}",
        f"External holdings: "
        f"{'UNVERIFIED' if data.get('indicative_external_holdings_value') is None else f\"{'≥' if data.get('indicative_external_holdings_complete') is not True else ''}{data.get('indicative_external_holdings_value'):.4f} SDA{' (partial)' if data.get('indicative_external_holdings_complete') is not True else ''}\"}",
        f"Dust: "
        f"{'UNVERIFIED' if data.get('indicative_dust_holdings_value') is None else f\"{'≥' if data.get('indicative_dust_holdings_complete') is not True else ''}{data.get('indicative_dust_holdings_value'):.4f} SDA{' (partial)' if data.get('indicative_dust_holdings_complete') is not True else ''}\"}",
        f"Unclassified holdings: "
        f"{'UNVERIFIED' if data.get('indicative_unclassified_holdings_value') is None else f\"{data.get('indicative_unclassified_holdings_value'):.4f} SDA\"}",
        executable_line("FULL WALLET executable SELL",data.get("wallet_executable_sell_value_sda"),
            data.get("wallet_executable_sell_value_complete") is True,
            data.get("wallet_executable_sell_value_lower_bound") is True),
        executable_line("BOT executable SELL",data.get("bot_executable_sell_value_sda"),
            data.get("bot_executable_sell_value_complete") is True,
            data.get("bot_executable_sell_value_lower_bound") is True),
        f"Executable SELL quote gaps: BOT {len(data.get('executable_sell_bot_unpriced_assets') or [])} / "
        f"FULL WALLET {len(data.get('executable_sell_full_wallet_unpriced_assets') or [])}",
        f"BOT reconciliation: {diagnostics.get('bot_reconciliation', 'UNVERIFIED')}",
        f"FULL WALLET reconciliation: {diagnostics.get('full_wallet_reconciliation', 'UNVERIFIED')}",
        f"Rebuild health: {diagnostics.get('rebuild_health', 'UNVERIFIED')}",
        f"Snapshot verified: {'YES' if snapshot_verified else 'NO'}",
        f"Snapshot current: {'YES' if snapshot_current else 'NO'}",
        f"Snapshot generated: {data.get('accounting_generated_at') or 'UNAVAILABLE'}",
        f"Last verified: {data.get('accounting_last_verified_generated_at') or 'UNAVAILABLE'}",
        f"Accounting health: {diagnostics.get('accounting_health_updated_at') or 'UNAVAILABLE'}",
        f"Worker status: {diagnostics.get('worker_updated_at') or 'UNAVAILABLE'}",
        f"Wallet sync: {diagnostics.get('wallet_sync_at') or 'UNAVAILABLE'}",
        f"Market snapshot: {diagnostics.get('market_updated_at') or 'UNAVAILABLE'}",
        f"Whale snapshot: {diagnostics.get('whale_updated_at') or 'UNAVAILABLE'}",
        f"BUY signal snapshot: {diagnostics.get('signal_updated_at') or 'UNAVAILABLE'}",
        f"Scanner snapshot: {diagnostics.get('scanner_updated_at') or 'UNAVAILABLE'}",
        f"SELL protection: {diagnostics.get('real_sell', 'UNVERIFIED')}",
        "", f"Unpriced / unverified assets: {len(unpriced)}"]
    if model.get("live_wallet_available") and data.get("live_wallet_value") is not None:
        lines.insert(5,f"Live wallet lower bound: ≥{data['live_wallet_value']:.4f} SDA "
                         f"({len(data.get('live_wallet_unpriced_tokens') or [])} unpriced)")
    if snapshot_verified and not snapshot_current and data.get("indicative_full_wallet_value") is not None:
        lines.insert(5,f"Last verified wallet: STALE · ≥{data['indicative_full_wallet_value']:.4f} SDA")
    realized=data.get("realized_pnl")
    if realized is not None:
        prefix="STALE · " if data.get("realized_pnl_stale") or data.get("pnl_stale") else ""
        lines.insert(8,f"Realized PnL: {prefix}{realized:+.2f} SDA")
    open_pnl=data.get("open_pnl")
    lines.insert(9,f"Unrealized PnL: {open_pnl:+.2f} SDA" if open_pnl is not None
                 else "Unrealized PnL: UNVERIFIED")
    lines.extend(f"• {str(name)[:24]}" for name in unpriced[:SCANNER_LIMIT * 6])
    if not unpriced:
        lines.append("None")
    return "\n".join(lines)


def _home_scanner_lines(dashboard):
    model = presentation_model(dashboard)
    return ["", "🔥 REAL BUY SCANNER", buy_scanner_text_from_model(model)]




def _line(label, value, width=14):
    return f"{label:<{width}}{value}"



def home_text(dashboard):
    """Concise REAL overview from the canonical read-only Telegram model."""
    return real_trading_text(presentation_model(dashboard), title="🤖 SDA REAL TRADING")


def home_keyboard():
    return {"inline_keyboard": [
        [{"text": "🤖 REAL Trading", "callback_data": "REAL_BOT"}],
        [{"text": "🔥 BUY Scanner", "callback_data": "BUY_SCANNER"},
         {"text": "📈 PnL statistika", "callback_data": "REAL_BOT_PNL"}],
        [{"text": "🧪 PAPER", "callback_data": "PAPER"},
         {"text": "🧠 AI Optimizer", "callback_data": "OPTIMIZER"}],
        [{"text": "🔄 Refresh", "callback_data": "HOME_COMPACT_REFRESH"}],
        [{"text": "📊 Full dashboard", "callback_data": "MAIN"}],
    ]}


def buy_scanner_text_from_model(model, detail=False):
    diagnostics = model.get("diagnostics") or {}
    rows = model.get("rows") or []
    real = model.get("real")
    lines = ["🔍 REAL BUY SCANNER • DETAIL" if detail else "🔥 REAL BUY SCANNER", ""]
    market = diagnostics.get("market_source", "DEGRADED")
    lines.append(f"Market: {_status_icon(market)} {market}")
    if diagnostics.get("buy_data") == "FRESH":
        ready, watch = _counts(rows)
        lines.append(f"BUY-ready: {ready} | WATCH: {watch}")
    else:
        lines.append(f"Signals: {_buy_label('DATA STALE' if diagnostics.get('buy_data') == 'STALE' else 'UNVERIFIED', None)}")
    buy = model.get("buy_status", "UNVERIFIED")
    buy_icon = ("🟢" if buy == "READY" else
                "🟡" if buy.startswith("BLOCKED") or buy in {"NO QUALIFYING SIGNAL", "DATA STALE"} else "⚪")
    lines.append(f"REAL BUY: {buy_icon} {buy}")
    if real is not None and real.get("positions_verified", True) is True:
        lines.append(f"REAL positions: {real['positions']}/{real['max_positions']}")
    else:
        lines.append("REAL positions: UNVERIFIED")
    lines.extend(_capacity_display_lines(real))
    watch_rows = [row for row in rows if row.get("status") == "WATCH"]
    lines += ["", "Top WATCH candidates"]
    if diagnostics.get("buy_data") != "FRESH":
        lines.append("⚪ Hidden until scanner data is verified and fresh")
    elif not watch_rows:
        lines.append("No WATCH candidates")
    else:
        for index, row in enumerate(watch_rows[:SCANNER_LIMIT], 1):
            decision = row.get("decision") or {}
            lines.append(f"{index}. {row['symbol']} — {_n(decision.get('pump_score')):.0f}/100")
            if detail:
                lines.append(f"   {row.get('real_buy_reason') or 'WATCH'}")
    if detail:
        ready_rows = [row for row in rows if row.get("status") == "BUY"]
        if ready_rows:
            lines += ["", "BUY-ready detail"]
            for row in ready_rows[:SCANNER_LIMIT]:
                gate, reason = real_gate(real, row["address"])
                lines.append(f"{row['symbol']}: {gate}" +
                             (f" — {reason.upper()}" if reason else ""))
        lines += ["", "Diagnostics"] + _scanner_diagnostic_lines(diagnostics)
        lines.append(f"Accounting health: {diagnostics.get('accounting_health_updated_at') or 'UNAVAILABLE'}")
        lines.append(f"Worker status: {diagnostics.get('worker_updated_at') or 'UNAVAILABLE'}")
        lines.append(f"Wallet sync: {diagnostics.get('wallet_sync_at') or 'UNAVAILABLE'}")
        lines.append(f"Whale snapshot: {diagnostics.get('whale_updated_at') or 'UNAVAILABLE'}")
        lines.append(f"Scanner snapshot: {diagnostics.get('scanner_updated_at') or 'UNAVAILABLE'}")
    return "\n".join(lines)


def buy_scanner_text(dashboard, detail=False):
    return buy_scanner_text_from_model(presentation_model(dashboard), detail=detail)


def buy_scanner_keyboard(detail=False):
    first = ([{"text": "🔥 BUY Scanner", "callback_data": "BUY_SCANNER"}] if detail
             else [{"text": "🔍 Detail", "callback_data": "BUY_SCANNER_DETAIL"}])
    return {"inline_keyboard": [
        first + [{"text": "🔄 Refresh", "callback_data": "BUY_SCANNER"}],
        [{"text": "⬅️ Back", "callback_data": "MAIN"}],
    ]}


def install(dashboard):
    """Replace the verbose legacy home with the concise home; keep the legacy renderer for debugging."""
    if getattr(dashboard, "_sda_home_installed", False):
        return dashboard
    dashboard.legacy_main_dashboard = getattr(dashboard, "main_dashboard", None)
    dashboard.main_dashboard = lambda: home_text(dashboard)
    dashboard.menu_keyboard = home_keyboard
    dashboard._sda_home_installed = True
    return dashboard
